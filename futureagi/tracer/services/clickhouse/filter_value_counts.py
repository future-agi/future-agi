"""How many sessions carried each value of a System field this week, for a
filter's value list.

The value picker lists a field's values; beside each it shows the sessions
that carried it over the same 7-day window the values are read from (a
trace with no session counts as one). One bounded statement counts the
values a page lists, capped at the server execution limit and read at each
span's latest version as the value read reads them, and the answer is kept
for ten minutes. When a field hits the full server execution cap, a
field-level skip marker suppresses repeated count attempts for other pages
of that field during the same cache window. A count is extra: any failure,
or too little time left in the request, leaves the values without counts.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import structlog
from clickhouse_driver.errors import ErrorCodes
from django.core.cache import cache

from tracer.services.clickhouse import filter_value_reads as reads
from tracer.services.clickhouse.read_budget import (
    clickhouse_error_code,
    clickhouse_read_error_cause,
)

logger = structlog.get_logger(__name__)

# The System fields whose value lists carry counts: span columns read
# directly (ids, sessions, users and tags are left out).
COUNTED_SYSTEM_METRICS = frozenset(
    {
        "model",
        "status",
        "provider",
        "observation_type",
        "span_kind",
        "service_name",
        "name",
        "trace_name",
        "span_name",
        "prompt_name",
        "prompt_version",
        "prompt_label",
    }
)
# Names read from root spans only, as the value read lists them.
_ROOT_ONLY = frozenset({"name", "trace_name"})
MAX_COUNTED_VALUES = 500
CACHE_SECONDS = 600
# Counts are skipped when the request has less than this left.
MIN_REMAINING_MS = 1500
# The values wait for their counts, so a count may not hold a list back longer.
COUNT_TIMEOUT_MS = 1000
NIL_UUID = "00000000-0000-0000-0000-000000000000"


def _cache_key(project_ids, metric_name, values, window_end: datetime) -> str:
    raw = json.dumps(
        [sorted(project_ids), metric_name, sorted(values), window_end.isoformat()[:13]]
    )
    return "filter-values:counts:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _skip_key(project_ids, metric_name: str, window_end: datetime) -> str:
    raw = json.dumps([sorted(project_ids), metric_name, window_end.isoformat()[:13]])
    return "filter-values:counts-skip:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _hit_count_cap(exc: Exception) -> bool:
    cause = clickhouse_read_error_cause(exc)
    return (
        cause is not exc and clickhouse_error_code(cause) == ErrorCodes.TIMEOUT_EXCEEDED
    )


def _query(metric_name: str) -> str:
    source_column = reads._SYSTEM_VALUE_SOURCE_COLUMNS[metric_name]
    value_expression, join = reads._system_value_expression(metric_name)
    root_clause = (
        "AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '')"
        if metric_name in _ROOT_ONLY
        else ""
    )
    return f"""
        WITH latest_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                start_time,
                argMax(is_deleted, _version) AS latest_is_deleted,
                argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id,
                argMax(tuple({source_column}), _version).1 AS raw_value,
                argMax(tuple(trace_session_id), _version).1 AS session_value
            FROM spans
            PREWHERE project_id IN %(project_ids)s
              AND start_time >= %(window_start)s
              AND start_time < %(window_end)s
            GROUP BY project_id, trace_id, id, start_time
        )
        SELECT val, uniqExact(unit_key) AS n
        FROM (
            SELECT
                toString({value_expression}) AS val,
                if(
                    ifNull(toString(latest_spans.session_value), '')
                        IN ('', %(nil)s),
                    toString(latest_spans.trace_id),
                    toString(latest_spans.session_value)
                ) AS unit_key
            FROM latest_spans
            {join}
            WHERE latest_is_deleted = 0
              {root_clause}
        )
        WHERE val IN %(values)s
        GROUP BY val
    """


def count_system_filter_values(
    analytics,
    *,
    project_ids: Iterable[str],
    metric_name: str,
    values: Iterable[Any],
    lookback_days: int = 7,
    now: datetime | None = None,
    deadline=None,
) -> dict[str, int]:
    """{value: sessions that carried it in the window} for ``values`` of
    the System field ``metric_name`` in ``project_ids``; {} for a field
    that isn't counted, for no values, or when counting fails."""
    scope = tuple(dict.fromkeys(str(pid) for pid in project_ids or () if pid))
    wanted = tuple(
        dict.fromkeys(str(value) for value in values or () if value not in (None, ""))
    )[:MAX_COUNTED_VALUES]
    if metric_name not in COUNTED_SYSTEM_METRICS or not scope or not wanted:
        return {}
    window_start, window_end = reads._window(lookback_days=lookback_days, now=now)
    key = _cache_key(scope, metric_name, wanted, window_end)
    hit = cache.get(key)
    if isinstance(hit, dict):
        return hit
    skip_key = _skip_key(scope, metric_name, window_end)
    if cache.get(skip_key):
        return {}
    timeout_ms = COUNT_TIMEOUT_MS
    if deadline is not None:
        try:
            remaining = deadline.remaining_ms(reads.FILTER_VALUE_READ_TIMEOUT_MS)
        except Exception:  # noqa: BLE001 - an expired request: no counts
            return {}
        if remaining < MIN_REMAINING_MS:
            return {}
        timeout_ms = min(timeout_ms, remaining - MIN_REMAINING_MS // 2)
    params = {
        "project_ids": scope,
        "window_start": window_start,
        "window_end": window_end,
        "values": wanted,
        "nil": NIL_UUID,
    }
    try:
        result = analytics.execute_ch_query(
            _query(metric_name),
            params,
            timeout_ms=timeout_ms,
            server_execution_cap_ms=timeout_ms,
            settings={
                **reads.FILTER_VALUE_READ_SETTINGS,
                "max_result_rows": len(wanted) + 1,
            },
        )
    except Exception as exc:  # noqa: BLE001 - counts are extra; values stand
        if timeout_ms == COUNT_TIMEOUT_MS and _hit_count_cap(exc):
            cache.set(skip_key, True, CACHE_SECONDS)
        logger.warning(
            "filter_value_counts_unavailable",
            metric_name=metric_name,
            error_type=type(exc).__name__,
        )
        return {}
    rows = [row for row in (result.data or []) if isinstance(row, dict)]
    if any(not isinstance(row.get("n"), int) for row in rows):
        # Not an answer to this statement: no counts rather than wrong ones.
        return {}
    counts = {
        str(row["val"]): int(row["n"]) for row in rows if row.get("val") is not None
    }
    cache.set(key, counts, CACHE_SECONDS)
    return counts


def with_value_counts(options: list[dict], counts: dict[str, int]) -> list[dict]:
    """``options`` ({value, label, …}) with each counted value's count.

    Values absent from ``counts`` (such as retained values older than the
    7-day count window) omit ``count`` instead of reporting ``0``.
    """
    if not counts:
        return options
    enriched: list[dict] = []
    for option in options:
        value = option.get("value")
        key = None if value is None else str(value)
        count = counts.get(key) if key is not None else None
        if count is not None and count > 0:
            enriched.append({**option, "count": count})
        else:
            enriched.append(option)
    return enriched
