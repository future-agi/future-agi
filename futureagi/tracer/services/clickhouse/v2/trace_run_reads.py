"""Bounded read of one project's root spans, for scoring traces already sent.

A "traces I already have" run reads the ROOT spans (no parent) of ONE Observe
project, optionally inside a time window and an attribute-equality filter, and
needs from each its identity, start time, latency, token usage, input/output
text, status and attributes. One query answers the whole read; it returns at
most ``limit`` rows (callers pass their cap + 1 to detect an overflow).

Rules match ``trace_root_reads``: a span's latest version wins, a tombstone is
never resurrected, and a root is a span whose latest parent id is empty. The
read shares one wall deadline and fails closed (``TraceDetailReadUnavailable``).
It does not rebuild compacted trajectory content, so while the trajectory
store is readable in a project that can hold compacted rows it is refused
before any statement runs (``trajectory_content_unsupported``). Reads never
write.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tracer.services.clickhouse.read_budget import (
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    _QUERY_TIMEOUT_MS,
    _READ_SETTINGS,
    TraceDetailReadUnavailable,
    _Analytics,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TRACE_DETAIL_DEADLINE_MS as _DETAIL_DEADLINE_MS,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
    trajectory_read_state,
)

MAX_ATTRIBUTE_FILTERS = 10


@dataclass(frozen=True)
class AttributeEquals:
    key: str
    value: str


def build_root_spans_query(
    *,
    project_id: str,
    start: datetime | None,
    end: datetime | None,
    filters: tuple[AttributeEquals, ...],
    limit: int,
) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {
        "trace_run_project_id": project_id,
        "trace_run_limit": limit,
    }
    prewhere = ["project_id = %(trace_run_project_id)s"]
    if start is not None:
        prewhere.append("start_time >= %(trace_run_start)s")
        params["trace_run_start"] = start
    if end is not None:
        prewhere.append("start_time < %(trace_run_end)s")
        params["trace_run_end"] = end
    conditions = ["latest_is_deleted = 0", "latest_parent_span_id = ''"]
    for index, flt in enumerate(filters):
        key, value = f"trace_run_fk{index}", f"trace_run_fv{index}"
        params[key], params[value] = flt.key, flt.value
        conditions.append(
            f"((mapContains(latest_attrs_string, %({key})s) "
            f"AND latest_attrs_string[%({key})s] = %({value})s) "
            f"OR (mapContains(latest_attrs_number, %({key})s) "
            f"AND toString(latest_attrs_number[%({key})s]) = %({value})s))"
        )
    return (
        f"""
        SELECT
            grouped_trace_id AS trace_id,
            grouped_id AS id,
            grouped_start_time AS start_time,
            latest_name AS name,
            latest_status AS status,
            latest_status_message AS status_message,
            latest_latency_ms AS latency_ms,
            latest_prompt_tokens AS prompt_tokens,
            latest_completion_tokens AS completion_tokens,
            latest_total_tokens AS total_tokens,
            latest_input AS input,
            latest_output AS output,
            latest_attributes_extra AS span_attributes,
            latest_attrs_string AS attrs_string,
            latest_attrs_number AS attrs_number,
            latest_attrs_bool AS attrs_bool
        FROM (
            SELECT
                trace_id AS grouped_trace_id,
                id AS grouped_id,
                start_time AS grouped_start_time,
                argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
                argMax(name, _version) AS latest_name,
                argMax(status, _version) AS latest_status,
                argMax(status_message, _version) AS latest_status_message,
                argMax(latency_ms, _version) AS latest_latency_ms,
                argMax(prompt_tokens, _version) AS latest_prompt_tokens,
                argMax(completion_tokens, _version) AS latest_completion_tokens,
                argMax(total_tokens, _version) AS latest_total_tokens,
                argMax(input, _version) AS latest_input,
                argMax(output, _version) AS latest_output,
                argMax(tuple(attributes_extra), _version).1
                    AS latest_attributes_extra,
                argMax(attrs_string, _version) AS latest_attrs_string,
                argMax(attrs_number, _version) AS latest_attrs_number,
                argMax(attrs_bool, _version) AS latest_attrs_bool,
                argMax(is_deleted, _version) AS latest_is_deleted
            FROM spans
            PREWHERE {" AND ".join(prewhere)}
            GROUP BY trace_id, id, start_time
        ) AS latest_root_spans
        WHERE {" AND ".join(conditions)}
        ORDER BY grouped_start_time ASC, grouped_id ASC
        LIMIT %(trace_run_limit)s
        """,
        params,
    )


def read_project_root_spans(
    *,
    analytics: _Analytics,
    project_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
    filters: tuple[AttributeEquals, ...] = (),
    limit: int,
    deadline_ms: int = _DETAIL_DEADLINE_MS,
) -> list[dict[str, Any]]:
    """The live root spans of one project, oldest first, at most ``limit``."""
    if not project_id:
        return []
    if len(filters) > MAX_ATTRIBUTE_FILTERS:
        raise ValueError("too many span filters")
    limit = max(1, int(limit))
    from tracer.services.clickhouse.v2 import trajectory_sql

    try:
        read_state = trajectory_read_state(analytics)
    except TrajectoryHydrationUnavailable as exc:
        raise TraceDetailReadUnavailable("trajectory_read_state_unavailable") from exc
    try:
        # A root's stored input, output and attributes are a preview (and
        # sentinel keys) on a compacted side, and this read does not hydrate:
        # refuse while readable in a project scope that can hold compacted
        # rows. NOT_READY keeps the statement unchanged.
        if trajectory_sql.require_logical_reads_for(str(project_id), read_state):
            raise TrajectoryHydrationUnavailable("logical_root_spans_unsupported")
    except TrajectoryHydrationUnavailable as exc:
        raise TraceDetailReadUnavailable("trajectory_content_unsupported") from exc
    query, params = build_root_spans_query(
        project_id=str(project_id),
        start=start,
        end=end,
        filters=tuple(filters),
        limit=limit,
    )
    try:
        result = analytics.execute_ch_query(
            query,
            params,
            timeout_ms=min(_QUERY_TIMEOUT_MS, deadline_ms),
            settings={**_READ_SETTINGS, "max_result_rows": limit},
        )
    except Exception as exc:
        if is_read_budget_error(exc):
            raise TraceDetailReadUnavailable("read_budget_exceeded") from None
        if is_clickhouse_query_error(exc):
            raise TraceDetailReadUnavailable("clickhouse_query_failed") from None
        raise
    return [dict(row) for row in (result.data or [])]


__all__ = [
    "MAX_ATTRIBUTE_FILTERS",
    "AttributeEquals",
    "build_root_spans_query",
    "read_project_root_spans",
]
