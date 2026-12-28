"""Change events of one project in a window, from every lane with a collector."""

import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from itertools import pairwise
from uuid import UUID

from tracer.models.project import Project
from tracer.models.why import RELEASE, SENT_KINDS, ChangeMarker
from tracer.services.clickhouse.read_budget import (
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.why import explain, gate, lanes, marked_detail
from tracer.services.why.collectors import agent, model, prompt, tool, traffic
from tracer.services.why.collectors import eval as eval_lane

COLLECTORS: dict[str, Callable[..., tuple[str, list[dict]]]] = {
    "prompt": prompt.collect,
    "model": model.collect,
    "agent": agent.collect,
    "eval": eval_lane.collect,
    "tool": tool.collect,
    "traffic": traffic.collect,
}
# Lanes that answer from Postgres: the agent and traffic lanes read only
# Postgres, and the eval lane reads its versions there and ClickHouse only
# for the definition hash. They answer when ClickHouse cannot, so they do not
# decide whether a budget error of the other lanes propagates, and their own
# budget error only marks them unavailable.
POSTGRES_LANES = frozenset({"agent", "eval", "traffic"})
# Wall-time cap for one read, enforced by ClickHouse.
READ_CAP_MS = 20_000
# The cap a read inside ``read_cap`` gets instead; READ_CAP_MS elsewhere.
_CAP_MS: ContextVar[int] = ContextVar("why_read_cap_ms", default=READ_CAP_MS)
HOUR = timedelta(hours=1)
# A long window read in parts reads this far either side of a part's own
# changes: a change shows by the days around it. A model has stopped once a
# day went by without it, and a tool read by the day has stepped once three
# days held.
AROUND = timedelta(days=3)
# A lane's later parts start only this long into the whole read, so that a
# slow store never takes it past its stage's time.
PARTS_WITHIN_S = 45.0
# A release that names a prompt version or a model the spans show landing
# within this of it is that change, sent once more from CI: one change.
SAME_CHANGE = timedelta(days=1)
# The lanes a release can name, by its metadata's ``component``.
NAMED_LANES = ("prompt", "model")
# A release left on its own that shares its label with another lane's change
# says which of the two it is.
RELEASE_WORD = "release"
# Where a change marked by hand ("Mark a change") was read.
MARKED = "from marked changes"


class NotConnected(Exception):
    """The direct-write cluster is not there to read, so nothing was read."""


@contextmanager
def read_cap(cap_ms: int) -> Iterator[None]:
    """Reads made by ``connected_rows`` inside this block get ``cap_ms``.

    For one statement that reads every span of a long window at once, such
    as the on-demand same-days comparison; the lanes keep READ_CAP_MS. The
    reader's call shape stays ``(sql, params)``, so any reader passed in its
    place still fits."""
    token = _CAP_MS.set(cap_ms)
    try:
        yield
    finally:
        _CAP_MS.reset(token)


def read_cap_ms() -> int:
    """The cap ``connected_rows`` gives a read here and now."""
    return _CAP_MS.get()


def connected_rows(sql: str, params: dict) -> list[dict]:
    """Rows of one bounded read on the direct-write (CH25) cluster, where the
    v2 ``spans`` table these statements read lives. Raises ``NotConnected``
    when the statement was not run.
    """
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    service = V2AnalyticsQueryService()
    client = service.ch_client
    if not (client.is_enabled and client.is_configured and client.is_available):
        raise NotConnected
    # A server profile locked read-only refuses the statement's own caps.
    if not service.supports_per_query_read_settings:
        raise NotConnected
    rows: list[dict] = service.execute_ch_query(
        sql, params, server_execution_cap_ms=read_cap_ms()
    ).data
    return rows


def clickhouse_rows(sql: str, params: dict) -> list[dict]:
    """``connected_rows``, with no rows when the cluster is not there: there
    is nothing to check, so every lane stays not connected.
    """
    try:
        return connected_rows(sql, params)
    except NotConnected:
        return []


def whole_hours(start, end):
    """The window widened to whole UTC hours, so every lane reads the same
    hours."""
    start = lanes.utc(start).replace(minute=0, second=0, microsecond=0)
    end = lanes.utc(end - timedelta(microseconds=1))
    return start, end.replace(minute=0, second=0, microsecond=0) + HOUR


def marked_changes(project, start, end, kinds=None):
    """Explicit, in-window context only. A manual marker has no observed
    exposure, so it cannot enter the matched-group comparison as a rollout."""
    if not isinstance(project, Project):
        return []
    selected = [
        kind
        for kind in SENT_KINDS
        if kind != RELEASE
        and (not kinds or ("agent" if kind == "other" else kind) in kinds)
    ]
    if not selected:
        return []
    markers = (
        ChangeMarker.no_workspace_objects.filter(
            project_id=project.pk,
            organization_id=project.organization_id,
            kind__in=selected,
            at__gte=start,
            at__lt=end,
            deleted=False,
        )
        .order_by("-at", "id")
        .values("id", "kind", "at", "name", "metadata")[: lanes.MAX_NEW_KEYS]
    )
    found = []
    for marker in markers:
        event = lanes.event(
            "agent" if marker["kind"] == "other" else marker["kind"],
            f"marked-{marker['id']}",
            marker["at"],
            marker["name"],
            MARKED,
            ref="",
            ramp=None,
        )
        # A gateway rule or a knowledge-base document, as its marker says.
        event["diff"] = marked_detail.detail(marker["kind"], marker["metadata"])
        found.append(event)
    return found


def _words(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def _own_name(change: dict) -> str:
    """The name a release gives a change: its label, or for a model that took
    another's place, which is labelled with both, the new one."""
    diff = change.get("diff")
    if isinstance(diff, dict) and diff.get("replaces"):
        return _words(diff.get("model"))
    return _words(change.get("label"))


def names(release: dict, change: dict, meta: dict | None = None) -> bool:
    """Whether a release names ``change``: the same name, or metadata whose
    ``component`` is the change's lane and whose ``current`` is its name,
    ends with its version ("Prompt v2.4" names "support prompt v2.4") or is
    its model without the provider ("gpt-5.1-mini" names
    "openai/gpt-5.1-mini")."""
    label = _own_name(change)
    if not label:
        return False
    if _words(release.get("label")) == label:
        return True
    meta = meta if isinstance(meta, dict) else {}
    current = _words(meta.get("current"))
    if not current or _words(meta.get("component")) != change.get("kind"):
        return False
    if current == label:
        return True
    if change.get("kind") == "model":
        return label.split("/")[-1] == current.split("/")[-1]
    return label.split()[-1] == current.split()[-1]


def _apart(one: dict, other: dict) -> timedelta:
    gap: timedelta = abs(lanes.utc(one["at"]) - lanes.utc(other["at"]))
    return gap


def fold_releases(
    found: list[dict],
    metadata: Callable[[list[str]], dict[str, dict]] | None = None,
) -> list[dict]:
    """``found`` with each release that names a prompt version or a model
    landing within ``SAME_CHANGE`` of it folded into that change: the
    release's own event is left out, and the change keeps it under
    ``explain.FOLDED`` (``{kind, id, label, at}``). ``metadata`` maps release
    refs to their metadata; it is asked only for releases with such a change
    that close. A release left on its own whose label another lane's change
    has too reads "<label> (release)". Only events read from the release
    markers are releases: a manual note the agent lane shows is neither
    folded nor relabelled. A prompt version folded with its release is named
    as the release names it ("Prompt v2.4", not "support-agent system prompt
    v2.4"), as the chart's marker and Compare name that one change; the
    version's own name is kept as ``prompt_label``. The order is kept."""
    releases = [
        event
        for event in found
        if event["kind"] == "agent" and event.get("origin") == agent.FROM_MARKERS
    ]
    released = {release["id"] for release in releases}
    # A model that stopped is not what a release names: that is the new one.
    changes = [
        event
        for event in found
        if event["kind"] in NAMED_LANES and not model.is_stop(event)
    ]
    near = {
        release["id"]: [
            change for change in changes if _apart(release, change) <= SAME_CHANGE
        ]
        for release in releases
    }
    refs = [
        str(release["ref"])
        for release in releases
        if near[release["id"]] and release.get("ref")
    ]
    meta = metadata(refs) if metadata is not None and refs else {}
    into: dict[str, dict] = {}
    for release in releases:
        gaps = [
            (_apart(release, change), change["id"])
            for change in near[release["id"]]
            if change["id"] not in into
            and names(release, change, meta.get(str(release.get("ref"))))
        ]
        if gaps:
            into[min(gaps)[1]] = release
    gone = {release["id"] for release in into.values()}
    taken = {_own_name(event) for event in found if event["kind"] != "agent"}
    kept = []
    for event in found:
        if event["id"] in gone:
            continue
        release_in = into.get(event["id"])
        if release_in is not None:
            folded = {key: release_in[key] for key in ("kind", "id", "label", "at")}
            event = {**event, explain.FOLDED: folded}
            shipped = " ".join(str(release_in.get("label") or "").split())
            if event["kind"] == "prompt" and shipped and shipped != event["label"]:
                # The version's own name, kept as its collector named it.
                own = event.get("prompt_label") or event["label"]
                event = {**event, "label": shipped, "prompt_label": own}
        elif event["id"] in released and _words(event["label"]) in taken:
            event = {**event, "label": f"{event['label']} ({RELEASE_WORD})"}
        kept.append(event)
    return kept


def _marker_metadata(project) -> Callable[[list[str]], dict[str, dict]]:
    """Reads the project's release markers' metadata by their ids."""

    def read(refs: list[str]) -> dict[str, dict]:
        ids = []
        for ref in refs:
            try:
                ids.append(UUID(ref))
            except ValueError:
                continue
        if not ids or not isinstance(project, Project):
            return {}
        rows = ChangeMarker.no_workspace_objects.filter(
            project_id=project.pk, kind=RELEASE, id__in=ids
        ).values("id", "metadata")
        return {
            str(row["id"]): row["metadata"]
            for row in rows
            if isinstance(row["metadata"], dict)
        }

    return read


def recorded(project, start, end) -> dict:
    """``{sources, events}`` of the changes Postgres holds over ``[start,
    end)``, read without the spans: release markers, changes marked by hand
    and new kinds of requests. An explanation reads them over the part of its
    window before the changes it checks, so a lane with a change there reads
    its last change ("Nothing near Dec 16 · last change Dec 11") rather than
    "No change", and the change stays on the explanation's charts."""
    start, end = whole_hours(start, end)
    claimed: dict[str, str] = {}
    unavailable: set[str] = set()
    found: list[dict] = []
    if not isinstance(project, Project) or start >= end:
        return {"sources": lanes.source_states(claimed), "events": found}
    from accounts.models.organization import Organization

    if not gate.enabled_for(Organization(pk=project.organization_id)):
        return {"sources": lanes.source_states(claimed), "events": found}
    for lane, collector in (("agent", agent.collect), ("traffic", traffic.collect)):
        try:
            # No reader: the agent lane then reads its markers alone.
            origin, lane_events = collector(project, start, end, None)
        except Exception as exc:
            if not is_clickhouse_api_read_unavailable_error(exc):
                raise
            # More markers or new topics than one answer carries.
            unavailable.add(lane)
            continue
        if origin:
            claimed[lane] = origin
        found.extend(lane_events)
    for marker in marked_changes(project, start, end):
        found.append(marker)
        claimed.setdefault(marker["kind"], marker["origin"])
    found.sort(key=lambda event: event["at"])
    sources = lanes.source_states(claimed, unavailable=unavailable)
    return {"sources": sources, "events": found}


def _parts(start, end, longest) -> list[tuple]:
    """The reads that cover a window: ``(since, until, first, last)`` each, a
    read of ``[since, until)`` that answers for the changes in ``[first,
    last)``. One, unless the window is longer than ``longest``: then equal
    parts of it, each read AROUND past its own changes on either side."""
    if longest is None or end - start <= longest:
        return [(start, end, start, end)]
    count = math.ceil((end - start) / longest)
    edges = [
        (start + (end - start) * i / count).replace(minute=0, second=0, microsecond=0)
        for i in range(count)
    ]
    return [
        (max(start, first - AROUND), min(end, last + AROUND), first, last)
        for first, last in pairwise([*edges, end])
    ]


def collect(
    project, start, end, kinds=None, run=None, *, settings_since=None, longest=None
) -> dict:
    """Events, source states and the parts of a lane that were not checked.
    A lane whose read runs out of budget is reported unavailable and the
    others still answer; when at least one ClickHouse lane ran and none of
    them answered, the budget error propagates. A Postgres lane's budget
    error never does. A lane read only in part is unavailable too, and keeps
    the changes it could read (``lanes.PartlyRead``). A lane switched off
    read nothing, so it neither answers nor fails. A lane that answered
    without one of its parts, whose read ran out of budget, names that part
    in ``unchecked`` (the model lane's ``speech``).

    A window longer than ``longest`` is read in parts (``_parts``), each lane
    whole or not at all: one that can't read every part is unavailable."""
    run = run or clickhouse_rows
    start, end = whole_hours(start, end)
    claimed, unavailable, events = {}, set(), []
    partial: set[str] = set()
    error, ran, answered = None, False, False
    parts, began = _parts(start, end, longest), time.monotonic()

    def read(lane, collector) -> tuple[str, list[dict]]:
        given: dict = {}
        if lane == "eval" and settings_since is not None:
            given["settings_since"] = settings_since
        elif lane == "model":
            given["partial"] = partial
        if len(parts) == 1:
            whole: tuple[str, list[dict]] = collector(project, start, end, run, **given)
            return whole
        origin, found = "", []
        for since, until, first, last in parts:
            if since > start and time.monotonic() - began > PARTS_WITHIN_S:
                raise ReadDeadlineExceeded(f"no time for all of the {lane} lane")
            named, changes = collector(project, since, until, run, **given)
            origin = origin or named
            found += [e for e in changes if first <= lanes.utc(e["at"]) < last]
        return origin, found

    for lane, collector in COLLECTORS.items():
        if kinds and lane not in kinds:
            continue
        clickhouse = lane not in POSTGRES_LANES
        ran = ran or clickhouse
        try:
            origin, lane_events = read(lane, collector)
        except lanes.SwitchedOff:
            continue
        except Exception as exc:
            if not is_clickhouse_api_read_unavailable_error(exc):
                raise
            unavailable.add(lane)
            if isinstance(exc, lanes.PartlyRead):
                events.extend(exc.events)
            if clickhouse:
                error = exc
            continue
        if clickhouse:
            answered = True
        if origin:
            claimed[lane] = origin
        events.extend(lane_events)
    if ran and not answered and error is not None:
        raise error
    # Manual notes share the explainer gate even when the selected collector is off.
    if isinstance(project, Project) and project.organization_id:
        from accounts.models.organization import Organization

        enabled = gate.enabled_for(Organization(pk=project.organization_id))
    else:
        enabled = False
    for marker in marked_changes(project, start, end, kinds) if enabled else []:
        events.append(marker)
        claimed.setdefault(marker["kind"], marker["origin"])
    events.sort(key=lambda event: event["at"])
    # A release that names a prompt version or a model seen on the spans is
    # one change, not two; its lane stays connected.
    events = fold_releases(events, _marker_metadata(project))
    return {
        "sources": lanes.source_states(claimed, kinds, unavailable),
        "events": events,
        "unchecked": sorted(partial),
    }
