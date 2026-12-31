"""How many sessions carried each value of a filter's value list this week.

A trace without a session counts as one. The count is an extra: a failure, or
too little time left in the request, leaves the values without counts. An answer
is kept for ten minutes, and so is the fact that a field took the whole time
allowed, so its other pages do not try again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import structlog
from django.core.cache import cache

from tracer.services.read_deadlines.read_deadline import ReadDeadlineExceeded
from tracer.services.trajectdb import filter_value_reads as reads
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import NIL_UUID

logger = structlog.get_logger(__name__)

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
MAX_COUNTED_VALUES = 500
CACHE_SECONDS = 600
# Counts are skipped when the request has less than this left.
MIN_REMAINING_MS = 1500
COUNT_TIMEOUT_MS = 5000
# A prompt has many versions and a session can use several, so their pairs of
# version and session are counted here.
_MAX_PAIRS = 100_000
_UNIT = f"if(session_id IS NULL OR session_id IN ('', '{NIL_UUID}'), trace_id, session_id)"


def _key(kind: str, *parts: Any) -> str:
    raw = json.dumps(parts)
    return f"filter-values:{kind}:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _counts(
    analytics: TrajectDbQueryService | None,
    metric_name: str,
    values: list[str],
    scope: str,
    params: dict[str, Any],
    timeout_ms: int,
    organization: Any = None,
) -> dict[str, int]:
    system = reads.SYSTEM_FIELDS[metric_name]
    service = analytics or TrajectDbQueryService()
    where = " AND ".join([scope, *system.where])
    if system.named is None:
        # The distinct pairs are counted, not uniqExact of the unit: that
        # expression would read every span whole.
        rows = service.execute(
            "SELECT val, count() AS n FROM ("  # noqa: S608 - fixed SQL
            f"SELECT val, {_UNIT} AS unit FROM ("
            f"SELECT {system.sql} AS val, trace_id, session_id FROM spans "
            f"WHERE {where} AND {system.sql} IN {{values:Array(String)}} "
            "GROUP BY val, trace_id, session_id) GROUP BY val, unit) GROUP BY val",
            {**params, "values": values},
            timeout_ms=timeout_ms,
        ).rows
        return {str(value): int(count) for value, count in rows}
    rows = service.execute(
        f"SELECT {system.sql} AS raw, trace_id, session_id FROM spans "  # noqa: S608
        f"WHERE {where} AND {system.sql} IS NOT NULL "
        "GROUP BY raw, trace_id, session_id LIMIT {most:UInt32}",
        {**params, "most": _MAX_PAIRS + 1},
        timeout_ms=timeout_ms,
    ).rows
    if len(rows) > _MAX_PAIRS:
        raise ReadDeadlineExceeded("too many sessions to count")
    names = system.named(
        analytics, sorted({str(row[0]) for row in rows}), organization
    )
    wanted = set(values)
    units: dict[str, set[str]] = {}
    for raw, trace_id, session_id in rows:
        name = names.get(str(raw))
        if name in wanted:
            unit = trace_id if session_id in (None, "", NIL_UUID) else session_id
            units.setdefault(name, set()).add(unit)
    return {name: len(found) for name, found in units.items()}


def count_system_filter_values(
    analytics: TrajectDbQueryService | None,
    *,
    project_ids: Iterable[Any],
    metric_name: str,
    values: Iterable[Any],
    lookback_days: int = 7,
    now: datetime | None = None,
    deadline: Any = None,
    organization: Any = None,
) -> dict[str, int]:
    """``{value: sessions that carried it in the window}``; empty for a field that
    is not counted, for no values, and when counting fails."""
    projects = list(dict.fromkeys(str(value) for value in project_ids or () if value))
    wanted = list(
        dict.fromkeys(str(value) for value in values or () if value not in (None, ""))
    )[:MAX_COUNTED_VALUES]
    if metric_name not in COUNTED_SYSTEM_METRICS or not projects or not wanted:
        return {}
    start, end = reads._window(lookback_days=lookback_days, now=now)
    hour = end.isoformat()[:13]
    org_id = reads._organization_id(organization)
    key = _key("counts", sorted(projects), metric_name, sorted(wanted), hour, org_id)
    hit = cache.get(key)
    if isinstance(hit, dict):
        return hit
    skip = _key("counts-skip", sorted(projects), metric_name, hour, org_id)
    if cache.get(skip):
        return {}
    timeout_ms = COUNT_TIMEOUT_MS
    if deadline is not None:
        try:
            remaining = deadline.remaining_ms(reads.FILTER_VALUE_READ_TIMEOUT_MS)
        except Exception:  # noqa: BLE001 - the request is out of time: no counts
            return {}
        if remaining < MIN_REMAINING_MS:
            return {}
        timeout_ms = min(timeout_ms, remaining - MIN_REMAINING_MS // 2)
    scope, params = reads._span_scope(projects, start, end)
    try:
        counts = _counts(
            analytics, metric_name, wanted, scope, params, timeout_ms, organization
        )
    except Exception as exc:  # noqa: BLE001 - counts are extra; the values stand
        if timeout_ms == COUNT_TIMEOUT_MS and isinstance(exc, ReadDeadlineExceeded):
            cache.set(skip, True, CACHE_SECONDS)
        logger.warning(
            "filter_value_counts_unavailable",
            metric_name=metric_name,
            error_type=type(exc).__name__,
        )
        return {}
    cache.set(key, counts, CACHE_SECONDS)
    return counts


def with_value_counts(options: list[dict], counts: dict[str, int]) -> list[dict]:
    """``options`` with the count of each value that has one. A value from before
    the counted week gets no count rather than 0."""
    if not counts:
        return options
    counted = []
    for option in options:
        value = option.get("value")
        count = None if value is None else counts.get(str(value))
        counted.append({**option, "count": count} if count else option)
    return counted
