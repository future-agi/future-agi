"""Change events of one project in a window, from every lane with a collector."""

from datetime import timedelta

from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.why import lanes
from tracer.services.why.collectors import model, prompt

COLLECTORS = {"prompt": prompt.collect, "model": model.collect}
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


def collect(project, start, end, kinds=None, run=None) -> dict:
    """Events and source states. A lane whose read runs out of budget is
    reported unavailable and the others still answer; when every lane that
    ran did, the budget error propagates."""
    run = run or clickhouse_rows
    start, end = whole_hours(start, end)
    claimed, unavailable, events = {}, set(), []
    error, answered = None, False
    for lane, collector in COLLECTORS.items():
        if kinds and lane not in kinds:
            continue
        try:
            origin, lane_events = collector(project, start, end, run)
        except Exception as exc:
            if not is_clickhouse_api_read_unavailable_error(exc):
                raise
            unavailable.add(lane)
            error = exc
            continue
        answered = True
        if origin:
            claimed[lane] = origin
        events.extend(lane_events)
    if error is not None and not answered:
        raise error
    events.sort(key=lambda event: event["at"])
    return {
        "sources": lanes.source_states(claimed, kinds, unavailable),
        "events": events,
    }
