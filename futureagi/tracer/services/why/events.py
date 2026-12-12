"""Change events of one project in a window, from every lane with a collector."""

from collections.abc import Callable
from datetime import timedelta

from tracer.models.project import Project
from tracer.models.why import RELEASE, SENT_KINDS, ChangeMarker
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.why import gate, lanes
from tracer.services.why.collectors import agent, model, prompt, tool
from tracer.services.why.collectors import eval as eval_lane

COLLECTORS: dict[str, Callable[..., tuple[str, list[dict]]]] = {
    "prompt": prompt.collect,
    "model": model.collect,
    "agent": agent.collect,
    "eval": eval_lane.collect,
    "tool": tool.collect,
}
# Lanes that answer from Postgres: the agent lane reads only Postgres, and the
# eval lane reads its versions there and ClickHouse only for the definition
# hash. They answer when ClickHouse cannot, so they do not decide whether a
# budget error of the other lanes propagates, and their own budget error only
# marks them unavailable.
POSTGRES_LANES = frozenset({"agent", "eval"})
# Wall-time cap for one read, enforced by ClickHouse.
READ_CAP_MS = 20_000
HOUR = timedelta(hours=1)


class NotConnected(Exception):
    """The direct-write cluster is not there to read, so nothing was read."""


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
        sql, params, server_execution_cap_ms=READ_CAP_MS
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
        .values("id", "kind", "at", "name")[: lanes.MAX_NEW_KEYS]
    )
    return [
        lanes.event(
            "agent" if marker["kind"] == "other" else marker["kind"],
            f"marked-{marker['id']}",
            marker["at"],
            marker["name"],
            "from marked changes",
            ref="",
            ramp=None,
        )
        for marker in markers
    ]


def collect(project, start, end, kinds=None, run=None, *, settings_since=None) -> dict:
    """Events and source states. A lane whose read runs out of budget is
    reported unavailable and the others still answer; when at least one
    ClickHouse lane ran and none of them answered, the budget error
    propagates. A Postgres lane's budget error never does. A lane switched
    off read nothing, so it neither answers nor fails."""
    run = run or clickhouse_rows
    start, end = whole_hours(start, end)
    claimed, unavailable, events = {}, set(), []
    error, ran, answered = None, False, False
    for lane, collector in COLLECTORS.items():
        if kinds and lane not in kinds:
            continue
        clickhouse = lane not in POSTGRES_LANES
        ran = ran or clickhouse
        try:
            if lane == "eval" and settings_since is not None:
                origin, lane_events = collector(
                    project, start, end, run, settings_since=settings_since
                )
            else:
                origin, lane_events = collector(project, start, end, run)
        except lanes.SwitchedOff:
            continue
        except Exception as exc:
            if not is_clickhouse_api_read_unavailable_error(exc):
                raise
            unavailable.add(lane)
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
    return {
        "sources": lanes.source_states(claimed, kinds, unavailable),
        "events": events,
    }
