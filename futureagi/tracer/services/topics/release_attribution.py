"""Release attribution (CONTRACT C7, §2.2.9, F395): the one server rule every
chart that draws release markers uses.

``markers_in`` lists a project's releases in a window: release change markers,
plus the agent lane's version events (``service.version`` releases found in
the spans) that are not already a marker. ``attribute`` says, per release,
whether a topic is clearly worse on it:

- ``rate_gap`` (every lens but ``short``): the topic's measure on the units
  that carry the release is at least 8 points worse than on its other units.
- ``over_index`` (lens ``short``): the topic's share of the units on the
  release is at least 2x its share of the other units, and the topic grew
  against the previous window of the same length (``growth``).

Which units carry a release: when any fact in the window has
``attrs.service_version`` equal to the release's name, the units with that
version (against those with another version); else, for a prompt release,
when any fact has ``attrs.prompt_version`` equal to the version it names
(``version``: its metadata's ``version``, or "v2.4" from "Prompt v2.4"), the
units on that prompt version (against those on another one); otherwise the
units that started at or after the release (against those before it).

Named deviations from the literal §2.2.9 text (the owner may override them):

(a) The direction follows ``measures.higher_is_better``: a lower-is-better
    rate is attributed when it is at least 8 points higher on the release.
(b) A measure that is not a rate is tested on ``resolution_rate``, as the
    prototype always used the project's primary measure.
(c) At least 30 units on each side, for ``rate_gap`` with a reading of the
    measure (a vote, an eval's result); ``over_index`` also needs at least 10
    of the topic's units on the release side.
(d) Only the newest 10 releases in the window are evaluated; older ones come
    back with ``attributed`` False and ``rule`` None.

Reads go through ``store`` and ``measures`` only, and are cached: the release
list for 60 s, an attribution for 10 min keyed by the release ids, so adding
or removing a release computes it again. Attribution is live-only; bridge
callers use ``markers_in`` and draw no attribution.
"""

from __future__ import annotations

import functools
import hashlib
import math
import time as clock
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta

import structlog
from django.core.cache import cache
from django.core.exceptions import FieldError
from django.db.models import Count, Q

from tracer.models.topics import TopicConfig
from tracer.models.why import MARKER_NAME_MAX, RELEASE, ChangeMarker
from tracer.services.clickhouse.read_budget import (
    ReadDeadlineExceeded,
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.topics import freshness, growth, measures, night, store
from tracer.services.why import events as why_events

logger = structlog.get_logger(__name__)

RATE_GAP = "rate_gap"
OVER_INDEX = "over_index"

RATE_GAP_POINTS = 0.08
OVER_INDEX_RATIO = 2.0
MIN_UNITS = 30
MIN_TOPIC_UNITS_ON_RELEASE = 10
MAX_MARKERS = 50
# How many releases one (hour-widened) read keeps before the exact window is
# applied, so the extra hours at either end rarely crowd out one inside it.
MAX_READ = 200
ATTRIBUTE_NEWEST = 10
MAX_TOPICS_MANY = 10
# A version event of the same name this close to a marker is that marker.
SAME_RELEASE_WINDOW = timedelta(hours=2)
FALLS_SHORT_LENS = "short"
DEFAULT_RATE_MEASURE = "resolution_rate"
VERSION_KEY = "service_version"
# A prompt release is found on the units by the prompt version it names.
PROMPT_KEY = "prompt_version"
PROMPT_COMPONENT = "prompt"
PROMPT_PREFIX = "Prompt "
AGENT_KIND = "agent"
RATE_UNIT = "pct"
# The rate whose attribute has to be found first (``_votes``), and what is
# found where nobody voted.
VOTES_RATE = "thumbs_down_rate"
NO_VOTES = ""
# The path from an assignment to its fact's fields.
FACT = "fact__"
MARKERS_TTL_S = 60
ATTRIBUTION_TTL_S = 600
# A topic's attribution another caller is reading is waited for this long
# (``_once``); the mark that it is under way is held for ONCE_LOCK_S at most,
# and lapses in seconds when its reader's process is killed
# (``analytics._held``).
ONCE_WAIT_S = 30.0
ONCE_POLL_S = 0.05
ONCE_LOCK_S = 60
HOUR = timedelta(hours=1)
# Float slack, so a gap of exactly 8 points counts.
EPSILON = 1e-9


# ─── Window helpers ──────────────────────────────────────────────────────────
def _aware(value) -> datetime:
    """A window bound as an aware UTC datetime (a date is its UTC midnight)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    raise TypeError("A window bound must be a date or a datetime.")


def _bounds(window) -> tuple[datetime, datetime]:
    start, end = window
    return _aware(start), _aware(end)


def _hour_floor(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def _hour_ceil(value: datetime) -> datetime:
    floor = _hour_floor(value)
    return floor if floor == value else floor + HOUR


def _stamp(value: datetime) -> str:
    return value.strftime("%Y%m%d%H")


# ─── markers_in ──────────────────────────────────────────────────────────────
def markers_in(project, window) -> list[dict]:
    """The project's releases in ``[start, end)``, oldest first:
    ``[{"id", "name", "at", "kind", "version"}]`` with ``kind``
    ``"release"`` (a change marker) or ``"agent"`` (a version event of the
    agent lane that is not a marker), and ``version`` the prompt version a
    prompt release names ("" when it names none), at most the newest 50.
    Never raises because of the events read.
    """
    start, end = _bounds(window)
    if end <= start:
        return []
    wide_start, wide_end = _hour_floor(start), _hour_ceil(end)
    key = f"topics:relmarkers:v2:{project.pk}:{_stamp(wide_start)}:{_stamp(wide_end)}"
    read = cache.get(key)
    if read is None:
        read = _read_markers(project, wide_start, wide_end)
        cache.set(key, read, MARKERS_TTL_S)
    else:
        freshness.note_within(MARKERS_TTL_S)
    inside = [item for item in read if start <= item["at"] < end]
    inside.sort(key=lambda item: (item["at"], item["id"]))
    return inside[-MAX_MARKERS:]


def _read_markers(project, start: datetime, end: datetime) -> list[dict]:
    rows = list(
        ChangeMarker.no_workspace_objects.filter(
            project_id=project.pk, kind=RELEASE, at__gte=start, at__lt=end
        )
        .order_by("-at", "-id")
        .values("id", "name", "at", "metadata")[:MAX_READ]
    )
    markers = [
        {
            "id": str(row["id"]),
            "name": row["name"],
            "at": _aware(row["at"]),
            "kind": RELEASE,
            "version": prompt_version(row["name"], row["metadata"]),
        }
        for row in rows
    ]
    found = markers + _version_events(project, start, end, markers)
    found.sort(key=lambda item: (item["at"], item["id"]))
    return found


def prompt_version(name: str, metadata=None) -> str:
    """The prompt version a release names: its metadata's ``version`` when
    its ``component`` is a prompt, else the version a name such as
    "Prompt v2.4" ends with ("v2.4"); "" when it names none."""
    meta = metadata if isinstance(metadata, dict) else {}
    version = str(meta.get("version") or "").strip()
    if version and str(meta.get("component") or "").strip() == PROMPT_COMPONENT:
        return version[:MARKER_NAME_MAX]
    text = str(name or "")
    if text.startswith(PROMPT_PREFIX):
        rest = text[len(PROMPT_PREFIX) :].strip()
        if rest[:1] == "v" and rest[1:2].isdigit():
            return rest
    return ""


def _version_events(
    project, start: datetime, end: datetime, markers: list[dict]
) -> list[dict]:
    """The agent lane's version events in ``[start, end)`` that are not one
    of ``markers``: not one by reference, and not a release of the same name
    within 2 hours of one. [] when the read fails, whatever the reason."""
    try:
        found = why_events.collect(project, start, end, kinds={AGENT_KIND})
    except ReadDeadlineExceeded:
        return []
    except Exception as exc:  # noqa: BLE001 -- a version read must never break a Topics chart
        if not is_clickhouse_api_read_unavailable_error(exc):
            logger.warning(
                "topics_release_events_failed",
                project_id=str(project.pk),
                exc_info=True,
            )
        return []
    marker_ids = {item["id"] for item in markers}
    seen: set[str] = set()
    out: list[dict] = []
    for event in (found or {}).get("events") or []:
        if not isinstance(event, dict) or event.get("kind") != AGENT_KIND:
            continue
        at = event.get("at")
        if not isinstance(at, datetime):
            continue
        at = _aware(at)
        if not start <= at < end:
            continue
        if str(event.get("ref") or "") in marker_ids:
            continue
        name = str(event.get("label") or "").strip()[:MARKER_NAME_MAX]
        if not name:
            continue
        if any(
            item["name"] == name and abs(item["at"] - at) <= SAME_RELEASE_WINDOW
            for item in markers
        ):
            continue
        event_id = str(event.get("id") or f"{AGENT_KIND}:{name}:{at:%Y%m%dT%H%M}")
        if event_id in seen:
            continue
        seen.add(event_id)
        out.append(
            {
                "id": event_id,
                "name": name,
                "at": at,
                "kind": AGENT_KIND,
                "version": prompt_version(name),
            }
        )
    return out


# ─── attribute ───────────────────────────────────────────────────────────────
def attribute(
    project,
    lens: str,
    topic_id: str,
    *,
    window,
    measure_id: str,
    behind: bool = False,
) -> list[dict]:
    """``markers_in(project, window)``, each with ``"attributed"`` and
    ``"rule"`` (``"rate_gap"``, ``"over_index"`` or None) for the topic.
    ``behind`` is for a page answered with its last build, from before the
    nightly run moved sessions (``night``): with the answer from before, while
    there is one. The build that follows has the next."""
    found = markers_in(project, window)
    if not found:
        return []
    start, end = _bounds(window)
    votes = _votes(project, lens, measure_id, (start, end))
    if votes == NO_VOTES:
        return _unattributed(found)
    asked = (project, lens, str(topic_id), measure_id, start, end, found)
    if behind:
        before = _attribution_key(*asked, _moved(project, shown=True), votes=votes)
        kept = _kept(before, project, behind=True)
        if kept is not None:
            return kept
    key = _attribution_key(*asked, votes=votes)

    def read() -> list[dict]:
        if _eval_changed(project, measure_id, start, end):
            return _unattributed(found)
        population = _Population(project, lens, (start, end))
        return _evaluate(population, str(topic_id), found, measure_id, votes)

    return _once(key, read, project)


def _votes(project, lens: str, measure_id: str, window) -> str | None:
    """The attribute the rule reads a thumbs-down rate from, as the chart's
    own line does (``analytics.resolved_measure``): the page's
    (``measures.one_votes_measure``) or, where the page's window holds no
    vote, the one these days hold. NO_VOTES when no session of theirs voted;
    None for any other measure, and where the rule reads none
    (``over_index``). Pages of other windows share these days, so an
    attribution is kept under it (``_attribution_key``)."""
    from tracer.services.topics import analytics

    if lens == FALLS_SHORT_LENS or measure_id != VOTES_RATE:
        return None
    return analytics.resolved_measure(project, VOTES_RATE, window) or NO_VOTES


def _once(key: str, read: Callable[[], list[dict]], project=None) -> list[dict]:
    """The attribution kept under ``key``, else ``read()``, kept for
    ATTRIBUTION_TTL_S at most (``_keep``). One read at a time: a topic page
    starts it beside its filters' read
    (``topic_detail.read_markers_ahead``) and asks for it again with its own
    parts, which then wait for that answer."""
    from tracer.services.topics import analytics

    deadline = clock.monotonic() + ONCE_WAIT_S
    mark = f"{key}:running"
    while True:
        cached = _kept(key, project)
        if cached is not None:
            return cached
        token, mine = analytics._take(mark, analytics.LOCK_LIFE_S)
        if mine is not False:
            break
        if clock.monotonic() >= deadline:
            # Too long: read it here, leaving the mark to its reader.
            return read()
        clock.sleep(ONCE_POLL_S)
    with analytics._held(mark, token, ONCE_LOCK_S) if mine else nullcontext():
        with freshness.building() as made_of:
            items = read()
        _keep(key, items, made_of)
    return items


def _kept(key: str, project=None, *, behind: bool = False) -> list[dict] | None:
    """A topic's attribution kept under ``key``, noted as read when it was
    in the page built from it (``freshness``). One the project's nightly run
    holds is kept until that ends, and does not age. One it kept on is found
    after it only for a page from before its end (``behind``,
    ``night.left_over``)."""
    found = cache.get(key)
    if not isinstance(found, dict):
        return None
    items: list[dict] = found["items"]
    read_at = found.get("at")
    stands = night.standing(project)
    if not found.get("degraded") and night.keep_on(key, stands, read_at):
        return items
    if not behind and night.left_over(key, read_at, ATTRIBUTION_TTL_S):
        return None
    freshness.note_kept(found, ATTRIBUTION_TTL_S)
    return items


def _keep(key: str, items: list[dict], made_of: freshness.Build) -> None:
    """Keeps a topic's attribution for ATTRIBUTION_TTL_S, or less when some
    of it (the release list, which units carry one) was kept already."""
    cache.set(key, made_of.entry(items=items), made_of.life(ATTRIBUTION_TTL_S))


EVAL_PREFIX = "eval:"


def _eval_changed(project, measure_id: str, start: datetime, end: datetime) -> bool:
    """Whether an eval measure's own eval changed its definition inside the
    window (the why eval lane). Its units on either side of a release are
    then scored by two rulers, so the rule would blame the release for the
    eval's own step (Tone v4 marked on Prompt v2.4's sessions): such a
    window names no release. Any other measure, or a read that fails, says
    no."""
    text = str(measure_id or "")
    if not text.startswith(EVAL_PREFIX):
        return False
    eval_id = text[len(EVAL_PREFIX) :].lower()
    try:
        found = why_events.collect(project, start, end, kinds={"eval"})
    except Exception:  # noqa: BLE001 - attribution then reads as before
        logger.info("topics_release_eval_change_unread", project_id=str(project.id))
        return False
    return any(
        isinstance(event, dict)
        and str((event.get("diff") or {}).get("config_id") or "").lower() == eval_id
        for event in (found or {}).get("events") or []
    )


def _unattributed(found: list[dict]) -> list[dict]:
    """The releases, none attributed."""
    return [{**marker, "attributed": False, "rule": None} for marker in found]


def warm_bases(project, lens: str, *, window) -> None:
    """Which units carry each release ``attribute`` evaluates over
    ``window`` (the newest ATTRIBUTE_NEWEST), worked out and kept ahead of
    the topics' attribution, which then reads them from their copies."""
    found = markers_in(project, window)
    if not found:
        return
    _Population(project, lens, _bounds(window)).find_bases(found)


def _at_once(calls: dict) -> dict:
    """``{name: fn()}`` for independent reads, at once (``analytics.prefetch``:
    each in its own thread and connection, one after another inside a
    transaction). A read whose thread failed is read again here, so its
    error is raised as before. Read ahead for a page that is over, those not
    started are left out, not read here (``analytics.ReadNotNeeded``)."""
    from tracer.services.topics import analytics

    analytics.still_needed()
    out: dict = {}
    if len(calls) > 1:

        def keep(name, fn):
            return lambda: out.__setitem__(name, fn())

        analytics.prefetch([keep(name, fn) for name, fn in calls.items()])
    for name, fn in calls.items():
        if name not in out:
            out[name] = fn()
    return out


def attribute_many(
    project, lens: str, topic_ids, *, window, measure_id: str
) -> dict[str, list[dict]]:
    """``{topic_id: attribute(...)}`` for at most the first 10 topics. The
    release list, the population and which basis each release uses are read
    once for all of them, then the topics at once."""
    ids: list[str] = []
    for topic_id in topic_ids or []:
        text = str(topic_id) if topic_id else ""
        if text and text not in ids:
            ids.append(text)
    ids = ids[:MAX_TOPICS_MANY]
    found = markers_in(project, window)
    if not found:
        return {topic_id: [] for topic_id in ids}
    start, end = _bounds(window)
    votes = _votes(project, lens, measure_id, (start, end))
    if votes == NO_VOTES:
        return {topic_id: _unattributed(found) for topic_id in ids}
    out: dict[str, list[dict]] = {}
    unread: dict[str, str] = {}
    moved = _moved(project)
    for topic_id in ids:
        key = _attribution_key(
            project, lens, topic_id, measure_id, start, end, found, moved, votes=votes
        )
        cached = _kept(key, project)
        if cached is None:
            unread[topic_id] = key
        else:
            out[topic_id] = cached
    if not unread:
        return out
    population = None
    if not _eval_changed(project, measure_id, start, end):
        population = _Population(project, lens, (start, end))
        # Before the topics, which would each work them out at once.
        population.find_bases(found)

    def read(topic_id: str) -> list[dict]:
        with freshness.building() as made_of:
            if population is None:
                items = _unattributed(found)
            else:
                items = _evaluate(population, topic_id, found, measure_id, votes)
        _keep(unread[topic_id], items, made_of)
        return items

    out.update(
        _at_once({topic_id: functools.partial(read, topic_id) for topic_id in unread})
    )
    return out


def first_attributed(items) -> dict | None:
    """The first attributed release as ``{"id", "name", "at"}``, else None:
    the only release a card may name."""
    for item in items or []:
        if item.get("attributed"):
            return {"id": item["id"], "name": item["name"], "at": item["at"]}
    return None


def _moved(project, *, shown: bool = False) -> str:
    """What a job that moved sessions between topics said last
    (``analytics.note_moved``): with them moves the release a topic follows.
    ``shown``: what was said last before the nightly run ended."""
    from tracer.services.topics import analytics

    return analytics.moved_stamp([project], shown=shown) or ""


def _attribution_key(
    project, lens, topic_id, measure_id, start, end, found, moved=None, votes=None
) -> str:
    """Where a topic's attribution is kept; ``moved`` is ``_moved`` when the
    caller has read it, ``votes`` the attribute a thumbs-down rate is read
    from (``_votes``), which the measure's id does not say."""
    ids = ",".join(sorted(str(item["id"]) for item in found))
    parts = "|".join(
        [
            str(lens),
            topic_id,
            str(measure_id) if votes is None else f"{measure_id}={votes}",
            _stamp(_hour_floor(start)),
            _stamp(_hour_ceil(end)),
            ids,
            _moved(project) if moved is None else moved,
        ]
    )
    digest = hashlib.blake2s(parts.encode()).hexdigest()[:32]
    return f"topics:relattr:v3:{project.pk}:{digest}"


def _unit(project) -> str:
    try:
        unit = (
            TopicConfig.no_workspace_objects.filter(project=project)
            .values_list("unit", flat=True)
            .first()
        )
    except FieldError:
        unit = None
    return unit or "sessions"


class _Population:
    """The window's facts for one project and lens, with what is shared
    between topics: the facts, and which basis each release uses."""

    def __init__(self, project, lens: str, window: tuple[datetime, datetime]):
        self.project = project
        self.lens = lens
        self.window = window
        self.unit = _unit(project)
        self.facts = store.facts(project, unit=self.unit, window=window)
        # By release id: the (attribute, value) its units carry, or None when
        # the release is read by time.
        self.basis: dict[str, tuple[str, str] | None] = {}

    def topic_facts(self, topic_id: str):
        members = store.assignments(
            self.project,
            self.lens,
            window=self.window,
            topic_ids=[topic_id],
            include_other=False,
        ).values("fact_id")
        return self.facts.filter(id__in=members)

    def topic_units(self, topic_id: str):
        """``topic_facts``' units as their assignments joined to the facts
        (a fact has one live assignment a lens): their fields are under
        ``fact__``. A read of all of them looks each fact up from its
        assignment, where ``topic_facts`` makes the database match the
        window's facts to a list of the topic's."""
        members = store.assignments(
            self.project,
            self.lens,
            window=self.window,
            topic_ids=[topic_id],
            include_other=False,
        ).filter(fact__unit=self.unit)
        return store.with_fact_scope(members, self.project, self.window)

    @property
    def before(self) -> tuple[datetime, datetime]:
        """The previous window of the same length."""
        start, end = self.window
        return start - (end - start), start

    def previous_count(self, topic_id: str) -> int:
        count: int = store.assignments(
            self.project,
            self.lens,
            window=self.before,
            topic_ids=[topic_id],
            include_other=False,
        ).count()
        return count

    def previous_units(self) -> int:
        """Every unit of the previous window, in a topic or not."""
        count: int = store.facts(
            self.project, unit=self.unit, window=self.before
        ).count()
        return count

    def sides(self, marker: dict, prefix: str = "") -> tuple[Q, Q]:
        """(units on the release, units off it): by service version when any
        fact in the window carries the release's name as its version, else by
        prompt version when any carries the prompt version the release names,
        else by time. ``prefix`` is where the facts are reached from ("" on
        facts, FACT on ``topic_units``)."""
        if marker["id"] not in self.basis:
            self.basis[marker["id"]] = self._basis(marker)
        basis = self.basis[marker["id"]]
        if basis is not None:
            key, value = basis
            on = Q(**{f"{prefix}attrs__{key}": value})
            off = Q(**{f"{prefix}attrs__has_key": key}) & ~on
            return on, off
        at = marker["at"]
        return (
            Q(**{f"{prefix}started_at__gte": at}),
            Q(**{f"{prefix}started_at__lt": at}),
        )

    def find_bases(self, found: list[dict]) -> None:
        """Works out which units carry each release that is evaluated (the
        newest ATTRIBUTE_NEWEST), at once."""
        _at_once(
            {
                index: functools.partial(self.sides, marker)
                for index, marker in enumerate(found[-ATTRIBUTE_NEWEST:])
            }
        )

    def _basis(self, marker: dict) -> tuple[str, str] | None:
        """Which units carry the release, kept as long as the release list
        (MARKERS_TTL_S): every topic a page or its cards attribute reads the
        same, and finding no unit with the version reads every fact in the
        window."""
        start, end = self.window
        parts = "|".join(
            [
                str(marker["id"]),
                str(marker["name"]),
                str(marker.get("version") or ""),
                _aware(start).isoformat(),
                _aware(end).isoformat(),
            ]
        )
        digest = hashlib.blake2s(parts.encode()).hexdigest()[:32]
        key = f"topics:relbasis:v1:{self.project.pk}:{digest}"
        try:
            kept = cache.get(key)
        except Exception:  # noqa: BLE001 - a cache outage only costs a read
            kept = None
        if isinstance(kept, dict) and "basis" in kept:
            freshness.note_within(MARKERS_TTL_S)
            basis = kept["basis"]
            return (basis[0], basis[1]) if basis else None
        found = self._read_basis(marker)
        try:
            cache.set(key, {"basis": list(found) if found else None}, MARKERS_TTL_S)
        except Exception:  # noqa: BLE001 - a cache outage only costs a read
            logger.warning("topics_release_basis_unwritable", exc_info=True)
        return found

    def _read_basis(self, marker: dict) -> tuple[str, str] | None:
        name = marker["name"]
        version = str(marker.get("version") or "")
        on_service = Q(**{f"attrs__{VERSION_KEY}": name})
        if not version:
            if self.facts.filter(on_service).exists():
                return VERSION_KEY, name
            return None
        # A prompt release: no unit's service version is its name, as a rule,
        # and looking for a first one then reads every fact, alone (2.4 s on
        # two weeks of 3.6M). Both are counted in one pass, which Postgres
        # shares between its workers.
        found = self.facts.order_by().aggregate(
            service=Count("id", filter=on_service),
            prompt=Count("id", filter=Q(**{f"attrs__{PROMPT_KEY}": version})),
        )
        if found["service"]:
            return VERSION_KEY, name
        return (PROMPT_KEY, version) if found["prompt"] else None


def _evaluate(
    population: _Population,
    topic_id: str,
    found: list[dict],
    measure_id: str,
    votes: str | None = None,
) -> list[dict]:
    newest = {item["id"] for item in found[-ATTRIBUTE_NEWEST:]}
    topic = population.topic_facts(topic_id)
    falls_short = population.lens == FALLS_SHORT_LENS
    # Whether the topic grew is its own, whatever the release: read once.
    grew = _grew(population, topic, topic_id) if falls_short and newest else False

    def rule_of(marker: dict) -> str | None:
        if falls_short:
            on, off = population.sides(marker)
            return _over_index(population.facts, topic, on, off, grew)
        return _rate_gap(population, topic_id, marker, measure_id, votes)

    # Each release's units and sides are read on their own: at once.
    rules = _at_once(
        {
            index: (lambda marker=marker: rule_of(marker))
            for index, marker in enumerate(found)
            if marker["id"] in newest
        }
    )
    items = []
    for index, marker in enumerate(found):
        rule = rules.get(index)
        items.append({**marker, "attributed": rule is not None, "rule": rule})
    return items


def _rate_measure(project, lens: str, measure_id: str) -> str:
    try:
        # The catalog's unit: a numeric attribute is a score, not a rate.
        unit = measures.describe(project, measure_id=measure_id, lens=lens)["unit"]
        is_rate = unit == RATE_UNIT
    except (KeyError, ValueError, TypeError):
        is_rate = False
    return measure_id if is_rate else DEFAULT_RATE_MEASURE


def _sides(units, on: Q, off: Q, measure: str) -> dict[int, tuple[int, float | None]]:
    """``{1: (units, measure) on the release, 0: (units, measure) off it}``
    in one read of the topic's units (``_Population.topic_units``):
    ``measures.reading`` of each side (a side without a reading of the
    measure is left out), ``units`` being those that have one. Each side is counted by its condition, not grouped by it: grouped,
    Postgres sorted every unit of the topic first, and reading the facts by
    ``id IN (...)`` spilled their attributes to disk (6 s on 944,000 units,
    3.4 to 4.1 s this way)."""
    annotations = {}
    for side, condition in ((1, on), (0, off)):
        for name, aggregate in measures.aggregates(measure, FACT).items():
            counted = aggregate.copy()
            counted.filter = condition
            annotations[f"{name}_{side}"] = counted
    row = units.order_by().aggregate(**annotations)
    out = {}
    for side in (1, 0):
        read = {
            name[: -len("_0")]: value
            for name, value in row.items()
            if name.endswith(f"_{side}")
        }
        count = measures.readings(measure, read)
        if count:
            out[side] = (count, measures.from_aggregates(measure, read))
    return out


def _rate_gap(
    population: _Population,
    topic_id: str,
    marker: dict,
    measure_id: str,
    votes: str | None = None,
) -> str | None:
    from tracer.services.topics import analytics

    measure = _rate_measure(population.project, population.lens, measure_id)
    # The thumbs-down rate reads the attribute found for the topic's
    # attribution (``_votes``), or by itself the one the topic's own facts
    # hold: both sides the same.
    read = votes or measures.resolve_thumbs(
        measures.parse_id(measure), population.topic_facts(topic_id)
    )
    if read is None:
        return None
    on, off = population.sides(marker, FACT)
    units = population.topic_units(topic_id)
    held = analytics.holding(units, population.project, read, population.window)
    sides = _sides(held, on, off, read)
    n_on, value_on = sides.get(1, (0, None))
    n_off, value_off = sides.get(0, (0, None))
    if value_on is None or value_off is None:
        return None
    if measures.higher_is_better(measure):
        worse = value_off - value_on
    else:
        worse = value_on - value_off
    if worse < RATE_GAP_POINTS - EPSILON:
        return None
    return RATE_GAP if n_on >= MIN_UNITS and n_off >= MIN_UNITS else None


def _grew(population: _Population, topic, topic_id: str) -> bool:
    """Whether the topic grew against the previous window of the same length,
    by the rule every page says it by (``growth``)."""
    previous = population.previous_count(topic_id)
    if previous < growth.MIN_BEFORE:
        return False
    units, units_before = population.facts.count(), population.previous_units()
    found: str = growth.kind(topic.count(), previous, units, units_before)
    return found == growth.GROWN


def _over_index(facts, topic, on: Q, off: Q, grew: bool) -> str | None:
    if not grew:
        return None
    all_on, all_off = facts.filter(on).count(), facts.filter(off).count()
    if all_on < MIN_UNITS or all_off < MIN_UNITS:
        return None
    topic_on = topic.filter(on).count()
    if topic_on < MIN_TOPIC_UNITS_ON_RELEASE:
        return None
    topic_off = topic.filter(off).count()
    if topic_off == 0:
        ratio = math.inf
    else:
        ratio = (topic_on / all_on) / (topic_off / all_off)
    return OVER_INDEX if ratio >= OVER_INDEX_RATIO - EPSILON else None
