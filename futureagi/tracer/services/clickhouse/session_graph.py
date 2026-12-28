"""Direct-ClickHouse session graph dispatch with one request-owned read budget."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from time import monotonic
from typing import Any, cast

import structlog
from django.conf import settings
from django.core.cache import cache

from tracer.services.clickhouse.bounded_graph_reads import (
    GRAPH_CANDIDATE_LIMIT,
    GRAPH_DECORATION_CANDIDATE_DEADLINE_MS,
    BoundedGraphReadError,
    GraphCandidateSample,
    read_graph_candidates,
)
from tracer.services.clickhouse.exact_graph_reads import (
    ExactGraphReadError,
    _effective_graph_interval,
    read_exact_session_system_graph,
    session_graph_reads_lean_roots,
    session_graph_root_estimate_sql,
    session_system_graph_needs_member_usage,
)
from tracer.services.clickhouse.graph_dispatch import (
    _GRAPH_SEED_ESTIMATE_QUERY_MS,
    _GRAPH_SEED_PROBE_ERRORS,
    OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    _pending_graph_payload,
    _refuse_large_topic,
    _require_rollup_result_shape,
    _snapshot_has_current_version,
    _snapshot_keeps_coarse_interval,
    _without_exact_bucket_interval,
    _without_graph_payload_version,
    degraded_graph_response,
    fetch_annotation_graph_ch,
    fetch_eval_graph_ch,
    format_system_metric_graph,
    graph_payload_is_publishable,
)
from tracer.services.clickhouse.graph_metric_statistic import (
    publishes_latency,
    snapshot_names_its_statistic,
    stamps_metric_statistic,
)
from tracer.services.clickhouse.graph_read_cost import reduce_spans_estimate
from tracer.services.clickhouse.query_builders.base import (
    BaseQueryBuilder,
    _utc_isoformat,
)
from tracer.services.clickhouse.query_builders.session_time_series import (
    SessionRollupTimeSeriesQueryBuilder,
    rollup_scan_window,
)
from tracer.services.clickhouse.query_service import QueryExecutor, QueryResult
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    WallCappedAnalytics,
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.exact_aggregation_cache import (
    raw_observe_identity_key,
    read_or_schedule_exact_snapshot,
    refresh_failure_seconds,
)

logger = structlog.get_logger(__name__)

SESSION_GRAPH_WALL_DEADLINE_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
SESSION_GRAPH_QUERY_TIMEOUT_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
SESSION_GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS = (
    settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
)
SESSION_GRAPH_RESULT_BYTES = settings.DASHBOARD_ROLLUP_MAX_RESULT_BYTES
SESSION_GRAPH_HYDRATION_BATCH_SIZE = 512
SESSION_GRAPH_MAX_HYDRATION_QUERIES = (
    GRAPH_CANDIDATE_LIMIT + SESSION_GRAPH_HYDRATION_BATCH_SIZE - 1
) // SESSION_GRAPH_HYDRATION_BATCH_SIZE
SESSION_SYSTEM_METRICS = frozenset(
    {
        "latency",
        "tokens",
        "cost",
        "traffic",
        "prompt_tokens",
        "completion_tokens",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "error_rate",
        "session_count",
        "avg_duration",
        "avg_traces_per_session",
        "total_cost",
        "total_traces_count",
    }
)
# Sessions catalog properties that graph as an existing per-session metric.
_SESSION_CATALOG_METRIC_IDS = {"duration": "avg_duration"}


def session_graph_metric_id(metric_id: str) -> str:
    return _SESSION_CATALOG_METRIC_IDS.get(metric_id, metric_id)


_SESSION_IDENTITY_ONLY_METRICS = frozenset(
    {"traffic", "session_count", "avg_traces_per_session"}
)
# Only metrics that read the same however many times a span is delivered may
# be answered from ``spans_per_session``: an outer count() over sessions
# (traffic, session_count), whether a session holds any error (error_rate),
# and the session's first and last timestamps (avg_duration). The rollup's
# cost and token sum states add every physically inserted copy of a span and
# can never be retracted, so they must never be published; those metrics take
# the exact snapshot below, which sums the billable usage of every live member
# span's latest version, as the Sessions list does.
_SESSION_ROLLUP_METRICS = frozenset(
    {
        "traffic",
        "session_count",
        "error_rate",
        "avg_duration",
    }
)
# The inline attempt (estimate plus read) may use at most half of what is left
# of the request's wall, and never more than this. The browser's first graph
# request gives up after 30 s (AGGREGATION_REQUEST_TIMEOUT_MS, counted from
# before the view starts) and then stops polling, so a misjudged scope must
# leave the fallback time to answer. Basis: 2 M live roots - the default
# threshold - take ~4 s on one thread at the largest tenant's measured rate.
SESSION_GRAPH_INLINE_WALL_MS = 15_000
SESSION_GRAPH_EXCLUSION_WALL_MS = 3_000
SESSION_GRAPH_EXCLUSION_MAX_ROWS_TO_READ = 2_000_000
_SESSION_GRAPH_NAMESPACE = "observe-session-system-graph"

_SESSION_GRAPH_READ_CAPS = {
    "max_threads": settings.DASHBOARD_TRACE_READ_MAX_THREADS,
    "max_block_size": settings.OBSERVABILITY_LIST_MAX_BLOCK_SIZE,
    "max_bytes_to_read": settings.OBSERVABILITY_LIST_MAX_BYTES,
    "max_memory_usage": settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES,
    "max_result_rows": 10_001,
    "max_result_bytes": SESSION_GRAPH_RESULT_BYTES,
}


def _bounded_read_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Merge one graph phase's settings without permitting it to exceed caps."""

    bounded = dict(_SESSION_GRAPH_READ_CAPS)
    for key, value in (settings or {}).items():
        if key == "max_rows_to_read":
            # Large but valid historical windows must be allowed to finish;
            # bytes, memory, result size, query count and the shared wall clock
            # remain authoritative bounds.
            continue
        if key in _SESSION_GRAPH_READ_CAPS:
            bounded[key] = min(int(value), int(_SESSION_GRAPH_READ_CAPS[key]))
        else:
            bounded[key] = value
    bounded.update(
        {
            "read_overflow_mode": "throw",
            "result_overflow_mode": "throw",
            "timeout_overflow_mode": "throw",
        }
    )
    return bounded


def _has_only_positive_window_filters(filters: list[dict[str, Any]]) -> bool:
    """Return whether the session rollup can answer the whole filter shape."""

    return all(
        BaseQueryBuilder.is_datetime_filter(item)
        and not BaseQueryBuilder.is_datetime_complement_filter(item)
        for item in filters
    )


def _tombstoned_session_ids(
    analytics: Any,
    project_id: str,
    scan_start: datetime,
    scan_end: datetime,
    limit: int,
) -> tuple[list[str], int]:
    """Return sessions with a tombstoned span and no live span in the window.

    Runs two bounded statements: candidate discovery over tombstoned spans,
    then a liveness check over those candidates using the tombstone writer's
    canonical ``_LIVE_IDENTITY``. Skips the second statement when no candidates
    exist.
    """

    from tracer.services.attachments import session_deletion
    from tracer.services.clickhouse.v2 import collector_tombstones

    read_settings = {"max_threads": settings.DASHBOARD_TRACE_READ_MAX_THREADS}
    row_cap = (
        {"server_rows_to_read_cap": SESSION_GRAPH_EXCLUSION_MAX_ROWS_TO_READ}
        if getattr(analytics, "supports_server_rows_to_read_cap", False)
        else {}
    )
    candidate_limit = session_deletion.EXCLUDED_SESSIONS_LIMIT
    candidate_query = """
        SELECT DISTINCT trace_session_id AS session_id
        FROM spans
        PREWHERE project_id = toUUID(%(project_id)s) AND is_deleted = 1
          AND start_time >= %(rollup_scan_start)s AND start_time < %(rollup_scan_end)s
        WHERE trace_session_id IS NOT NULL
        ORDER BY session_id
        LIMIT %(candidate_limit)s
    """
    candidate_result = analytics.execute_ch_query(
        candidate_query,
        {
            "project_id": str(project_id),
            "rollup_scan_start": scan_start,
            "rollup_scan_end": scan_end,
            "candidate_limit": candidate_limit,
        },
        settings=read_settings,
        **row_cap,
    )
    candidates = [
        str(row["session_id"])
        for row in (candidate_result.data or [])
        if row.get("session_id")
    ]
    if not candidates:
        return [], 1

    liveness_query = f"""
        SELECT session_id
        FROM (
            SELECT argMax(tuple(trace_session_id), _version).1 AS session_id,
                   argMax(is_deleted, _version) AS latest_is_deleted
            FROM spans
            PREWHERE project_id = toUUID(%(project_id)s)
              AND start_time >= %(rollup_scan_start)s
              AND start_time < %(rollup_scan_end)s
            WHERE trace_session_id IN %(candidate_ids)s
            GROUP BY {collector_tombstones._LIVE_IDENTITY}
        )
        WHERE session_id IS NOT NULL
        GROUP BY session_id
        HAVING max(latest_is_deleted = 0) = 0
        ORDER BY session_id
        LIMIT %(limit)s
    """
    liveness_result = analytics.execute_ch_query(
        liveness_query,
        {
            "project_id": str(project_id),
            "rollup_scan_start": scan_start,
            "rollup_scan_end": scan_end,
            "candidate_ids": tuple(candidates),
            "limit": int(limit),
        },
        settings=read_settings,
        **row_cap,
    )
    dead = [
        str(row["session_id"])
        for row in (liveness_result.data or [])
        if row.get("session_id")
    ]
    return dead, 2


def _rollup_excluded_session_ids(
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    *,
    deadline: ReadDeadline | None = None,
    metric_id: str | None = None,
) -> tuple[list[str], int]:
    """Deleted session ids the rollup graph must leave out, plus queries run.

    ``spans_per_session`` is insert-only and never subtracts a tombstoned
    span, so a deleted session stays in it. Window-scoped tombstoned sessions
    are placed first, followed by overlay (CH-only) and Postgres deleted
    markers, de-duplicated and capped at ``EXCLUDED_SESSIONS_LIMIT``. Each
    lookup fails open on its own and never fails the graph.
    """

    from tracer.services.attachments import session_deletion

    excluded: list[str] = []
    exclusion_query_count = 0
    scan_window = rollup_scan_window(filters)
    if scan_window is not None:
        scan_start, scan_end = scan_window
        exclusion_analytics: Any = analytics
        run_tombstone_read = True
        if deadline is not None:
            sub_ms = min(SESSION_GRAPH_EXCLUSION_WALL_MS, deadline.remaining_ms() // 2)
            floor_ms = settings.EXACT_GRAPH_MIN_REMAINING_MS
            if sub_ms < floor_ms:
                run_tombstone_read = False
            else:
                exclusion_analytics = WallCappedAnalytics(
                    analytics,
                    ReadDeadline.start(sub_ms),
                    floor_ms=floor_ms,
                )
        if run_tombstone_read:
            try:
                tombstoned, exclusion_query_count = _tombstoned_session_ids(
                    exclusion_analytics,
                    project_id,
                    scan_start,
                    scan_end,
                    session_deletion.EXCLUDED_SESSIONS_LIMIT,
                )
                excluded.extend(tombstoned)
            except Exception as exc:  # noqa: BLE001 - optional exclusion; fail open
                window_hours = round((scan_end - scan_start).total_seconds() / 3600, 2)
                logger.warning(
                    "session_rollup_tombstone_exclusion_unavailable",
                    project_id=str(project_id),
                    metric_id=metric_id,
                    error_type=type(exc).__name__,
                    window_hours=window_hours,
                )

    for recent_deleted in (
        session_deletion.recent_deleted_overlay_session_ids,
        session_deletion.recent_deleted_pg_session_ids,
    ):
        try:
            excluded.extend(recent_deleted(project_id))
        except Exception as exc:  # noqa: BLE001 - optional exclusion; fail open
            logger.warning(
                "session_rollup_deleted_sessions_unavailable",
                project_id=str(project_id),
                error_type=type(exc).__name__,
            )
    # One statement binds at most this many ids; tombstone ids take priority.
    deduped = list(dict.fromkeys(str(sid) for sid in excluded if sid))
    return deduped[: session_deletion.EXCLUDED_SESSIONS_LIMIT], exclusion_query_count


def _fetch_rollup_system_metric_graph(
    *,
    analytics: QueryExecutor,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    metric_id: str,
    started: float,
    excluded_session_ids: list[str] | None = None,
    exclusion_query_count: int = 0,
) -> dict[str, Any]:
    """Execute one retained-rollup statement inside the interactive deadline."""

    builder = SessionRollupTimeSeriesQueryBuilder(
        project_id=project_id,
        filters=filters,
        interval=interval,
        metric_id=metric_id,
        excluded_session_ids=excluded_session_ids,
    )
    query, params = builder.build()
    if (
        builder.start_date is not None
        and builder.end_date is not None
        and builder.start_date >= builder.end_date
    ):
        rows: list[Any] = []
        columns: list[str] = []
        query_count = exclusion_query_count
    else:
        result = analytics.execute_ch_query(
            query,
            params,
            timeout_ms=SESSION_GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
            # ``spans_per_session`` is sorted by (project_id, trace_session_id,
            # hour_first_seen); with the project fixed by the PREWHERE the
            # per-session GROUP BY runs on a sort-key prefix, so ClickHouse can
            # retire each session as the key advances instead of holding a hash
            # table for every session in the window.
            settings={"max_threads": 4, "optimize_aggregation_in_order": 1},
        )
        rows = list(result.data or [])
        columns = list(result.columns or [])
        _require_rollup_result_shape(
            rows,
            columns,
            expected_columns=builder.result_columns,
        )
        query_count = exclusion_query_count + 1
    response = format_system_metric_graph(
        builder.format_result(rows, columns, gaps=True),
        metric_id,
    )
    response.update(
        {
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
            "query_count": query_count,
            "query_elapsed_ms": round((monotonic() - started) * 1000, 3),
            "query_rows_returned": len(rows),
            "query_provenance": "materialized_rollup",
            "query_exact": False,
        }
    )
    return response


class _DeadlineBoundAnalytics:
    """Clamp every nested graph query to one monotonic request deadline."""

    def __init__(self, delegate: QueryExecutor, deadline: ReadDeadline) -> None:
        self._delegate = delegate
        self._deadline = deadline
        self.supports_per_query_read_settings = bool(
            getattr(delegate, "supports_per_query_read_settings", True)
        )
        from tracer.services.clickhouse.application_read_policy import (
            supports_bounded_speculative_reads,
        )

        self.supports_bounded_speculative_reads = supports_bounded_speculative_reads(
            delegate
        )

    def execute_ch_query(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        timeout_ms: int = SESSION_GRAPH_QUERY_TIMEOUT_MS,
        settings: dict[str, Any] | None = None,
    ) -> QueryResult:
        requested_timeout_ms = min(
            int(timeout_ms),
            SESSION_GRAPH_QUERY_TIMEOUT_MS,
        )
        return self._delegate.execute_ch_query(
            query,
            params or {},
            timeout_ms=self._deadline.remaining_ms(requested_timeout_ms),
            settings=_bounded_read_settings(settings),
        )


def _canonical_session_ids(
    *,
    analytics: QueryExecutor,
    session_ids: tuple[str, ...],
) -> tuple[dict[str, str], int, int]:
    """Resolve a finite set of old/new session IDs without a global remap join."""

    if not session_ids:
        return {}, 0, 0
    # Resolve the complete consolidation group for every requested old or new
    # ID. This is the finite equivalent of survivor_map_subquery: every old and
    # its shared new ID map to the lexicographically-smallest old ID.
    limit = len(session_ids) * 8 + 1
    query = """
    WITH relevant_new_ids AS (
        SELECT DISTINCT new_id
        FROM trace_session_id_remap FINAL
        WHERE toString(old_id) IN %(session_ids)s
           OR toString(new_id) IN %(session_ids)s
    )
    SELECT toString(old_id) AS old_id, toString(new_id) AS new_id
    FROM trace_session_id_remap FINAL
    WHERE new_id IN (SELECT new_id FROM relevant_new_ids)
    ORDER BY new_id, old_id
    LIMIT %(remap_limit)s
    """
    result = analytics.execute_ch_query(
        query,
        {"session_ids": session_ids, "remap_limit": limit},
        timeout_ms=SESSION_GRAPH_QUERY_TIMEOUT_MS,
        settings={"max_result_rows": limit},
    )
    rows = list(result.data or [])
    if len(rows) >= limit:
        raise BoundedGraphReadError("sample_limit")
    groups: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        old_id = str(row.get("old_id") or "")
        new_id = str(row.get("new_id") or "")
        if old_id and new_id:
            groups[new_id].add(old_id)
    resolved = {session_id: session_id for session_id in session_ids}
    for new_id, old_ids in groups.items():
        survivor = min(old_ids)
        resolved[new_id] = survivor
        resolved.update(dict.fromkeys(old_ids, survivor))
    return resolved, len(rows), _result_payload_bytes(rows)


def _result_payload_bytes(rows: list[dict[str, Any]]) -> int:
    return len(
        json.dumps(rows, default=str, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )


def _hydrate_session_trace_candidates(
    *,
    analytics: QueryExecutor,
    project_id: str,
    filters: list[dict[str, Any]],
    rows: tuple[dict[str, Any], ...],
) -> tuple[tuple[dict[str, Any], ...], int, int, int]:
    """Hydrate metrics for only the finite, proven canonical trace roots.

    Graph candidate discovery intentionally classifies trace identities without
    presentation columns. Session reducers need the canonical roots' metrics,
    so replay those exact ``(project, trace, root, start_time)`` identities in
    bounded batches. Missing, duplicated, or session-drifted rows fail closed;
    a classifier result is never silently replaced with a different root.
    """

    if not rows:
        return rows, 0, 0, 0
    if len(rows) > GRAPH_CANDIDATE_LIMIT:
        raise BoundedGraphReadError("sample_limit")

    builder = TraceListQueryBuilderV2(
        project_id=project_id,
        filters=filters,
        bounded_identity_only=True,
    )
    try:
        expected_by_identity = {
            builder.bounded_filter_page_hydration_identity(row): row for row in rows
        }
    except (KeyError, TypeError, ValueError):
        raise BoundedGraphReadError("query_failed") from None
    if len(expected_by_identity) != len(rows):
        raise BoundedGraphReadError("query_failed")

    hydrated_by_identity: dict[tuple[str, str, str, Any], dict[str, Any]] = {}
    query_count = 0
    rows_returned = 0
    result_payload_bytes = 0
    ordered_identities = tuple(expected_by_identity)
    for offset in range(0, len(rows), SESSION_GRAPH_HYDRATION_BATCH_SIZE):
        batch_identities = ordered_identities[
            offset : offset + SESSION_GRAPH_HYDRATION_BATCH_SIZE
        ]
        batch_rows = [expected_by_identity[identity] for identity in batch_identities]
        try:
            query, params = builder.build_filter_page_hydration_query(batch_rows)
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=SESSION_GRAPH_QUERY_TIMEOUT_MS,
                settings={"max_result_rows": len(batch_rows)},
            )
        except BoundedGraphReadError:
            raise
        except Exception as exc:
            if is_read_budget_error(exc) or is_clickhouse_query_error(exc):
                error_code = (
                    "read_budget_exceeded"
                    if is_read_budget_error(exc)
                    else "query_failed"
                )
                raise BoundedGraphReadError(error_code, retryable=True) from None
            raise

        hydrated_rows = list(result.data or [])
        batch_identity_set = set(batch_identities)
        for hydrated_row in hydrated_rows:
            try:
                identity = builder.bounded_filter_page_hydration_identity(hydrated_row)
            except (KeyError, TypeError, ValueError):
                raise BoundedGraphReadError("query_failed") from None
            if identity not in batch_identity_set or identity in hydrated_by_identity:
                raise BoundedGraphReadError("query_failed")
            hydrated_by_identity[identity] = hydrated_row
        if not batch_identity_set.issubset(hydrated_by_identity):
            raise BoundedGraphReadError("query_failed")
        query_count += 1
        if query_count > SESSION_GRAPH_MAX_HYDRATION_QUERIES:
            raise BoundedGraphReadError("sample_limit")
        rows_returned += len(hydrated_rows)
        result_payload_bytes += _result_payload_bytes(hydrated_rows)
        if result_payload_bytes > SESSION_GRAPH_RESULT_BYTES:
            raise BoundedGraphReadError("sample_limit")

    if set(hydrated_by_identity) != set(expected_by_identity):
        raise BoundedGraphReadError("query_failed")
    for identity, candidate_row in expected_by_identity.items():
        candidate_session_id = str(candidate_row.get("trace_session_id") or "")
        hydrated_session_id = str(
            hydrated_by_identity[identity].get("trace_session_id") or ""
        )
        if not candidate_session_id or hydrated_session_id != candidate_session_id:
            raise BoundedGraphReadError("query_failed")

    return (
        tuple(hydrated_by_identity[identity] for identity in ordered_identities),
        query_count,
        rows_returned,
        result_payload_bytes,
    )


def _number(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _session_metric_value(metric_id: str, state: dict[str, Any]) -> float:
    if metric_id == "latency":
        return state["latency_sum"] / max(state["latency_count"], 1)
    if metric_id in {"tokens", "total_tokens"}:
        return state["total_tokens"]
    if metric_id in {"prompt_tokens", "input_tokens"}:
        return state["prompt_tokens"]
    if metric_id in {"completion_tokens", "output_tokens"}:
        return state["completion_tokens"]
    if metric_id == "cost":
        return state["cost_sum"]
    if metric_id == "total_cost":
        return state["cost_sum"]
    if metric_id == "traffic" or metric_id == "session_count":
        return 1.0
    if metric_id == "error_rate":
        return 100.0 if state["has_error"] else 0.0
    if metric_id == "avg_duration":
        return state["duration_seconds"]
    if metric_id == "avg_traces_per_session":
        return float(state["trace_count"])
    raise ValueError("Unsupported session system metric")


def _aggregate_session_candidates(
    *,
    sample: GraphCandidateSample,
    rows: tuple[dict[str, Any], ...],
    session_id_map: dict[str, str],
    interval: str,
    metric_id: str,
    started: float,
    extra_query_count: int,
    extra_rows_returned: int,
    extra_result_payload_bytes: int,
) -> dict[str, Any]:
    def response_metadata() -> dict[str, Any]:
        metadata = sample.metadata()
        metadata.update(
            {
                "query_count": sample.query_count + extra_query_count,
                "query_elapsed_ms": round((monotonic() - started) * 1000, 3),
                "query_rows_returned": sample.rows_returned + extra_rows_returned,
                "query_result_bytes": (
                    sample.result_payload_bytes + extra_result_payload_bytes
                ),
            }
        )
        return metadata

    if sample.window_start >= sample.window_end:
        return {
            "metric_name": metric_id,
            "data": [],
            **response_metadata(),
        }
    sessions: dict[str, dict[str, Any]] = {}
    for row in rows:
        raw_session_id = str(row.get("trace_session_id") or "")
        trace_id = str(row.get("trace_id") or "")
        start_time = row.get("start_time")
        if not raw_session_id or not trace_id or not isinstance(start_time, datetime):
            raise BoundedGraphReadError("query_failed")
        session_id = session_id_map.get(raw_session_id, raw_session_id)
        end_time = row.get("end_time")
        if not isinstance(end_time, datetime) or end_time < start_time:
            end_time = start_time
        state = sessions.setdefault(
            session_id,
            {
                "start_time": start_time,
                "end_time": end_time,
                "trace_ids": set(),
                "latency_sum": 0.0,
                "latency_count": 0,
                "cost_sum": 0.0,
                "total_tokens": 0.0,
                "prompt_tokens": 0.0,
                "completion_tokens": 0.0,
                "has_error": False,
            },
        )
        state["start_time"] = min(state["start_time"], start_time)
        state["end_time"] = max(state["end_time"], end_time)
        state["trace_ids"].add(trace_id)
        if row.get("latency_ms") is not None:
            state["latency_sum"] += _number(row.get("latency_ms"))
            state["latency_count"] += 1
        state["cost_sum"] += _number(row.get("cost"))
        state["total_tokens"] += _number(row.get("total_tokens"))
        state["prompt_tokens"] += _number(row.get("prompt_tokens"))
        state["completion_tokens"] += _number(row.get("completion_tokens"))
        state["has_error"] = state["has_error"] or str(
            row.get("status") or ""
        ).upper() in {"ERROR", "ERRORED", "FAILED"}

    buckets: dict[datetime, list[float]] = defaultdict(list)
    traffic: dict[datetime, int] = defaultdict(int)
    for state in sessions.values():
        state["trace_count"] = len(state["trace_ids"])
        state["duration_seconds"] = max(
            (state["end_time"] - state["start_time"]).total_seconds(), 0.0
        )
        bucket = BaseQueryBuilder._normalize_timestamp(state["start_time"], interval)
        buckets[bucket].append(_session_metric_value(metric_id, state))
        traffic[bucket] += 1

    points = []
    for index, timestamp in enumerate(
        BaseQueryBuilder._generate_timestamp_range(
            sample.window_start,
            sample.window_end,
            interval,
        )
    ):
        if index >= 10_000:
            raise BoundedGraphReadError("sample_limit")
        values = buckets.get(timestamp, [])
        value: float | None
        if metric_id in {
            "tokens",
            "total_tokens",
            "prompt_tokens",
            "input_tokens",
            "completion_tokens",
            "output_tokens",
            "total_cost",
            "traffic",
            "session_count",
        }:
            value = sum(values)
        else:
            # The average of no session is no value.
            value = sum(values) / len(values) if values else None
        points.append(
            {
                "timestamp": _utc_isoformat(timestamp),
                "value": None if value is None else round(value, 9),
                "primary_traffic": traffic.get(timestamp, 0),
            }
        )

    return {
        "metric_name": metric_id,
        "data": points,
        **response_metadata(),
    }


def _fetch_system_metric_graph(
    *,
    analytics: QueryExecutor,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    metric_id: str,
    started: float,
    deadline_ms: int = SESSION_GRAPH_WALL_DEADLINE_MS,
) -> dict[str, Any]:
    """Aggregate latest trace rows from an exact or fully executed sample."""

    if any(
        (item.get("column_id") or item.get("columnId"))
        in {
            "duration",
            "total_cost",
            "total_tokens",
            "traces_count",
            "total_traces_count",
        }
        for item in filters
    ):
        # These are post-session-aggregation HAVING predicates. Applying them
        # to trace rows would change membership, so fail closed until there is
        # a bounded session-level selector for those shapes.
        raise BoundedGraphReadError("unsupported_filter_shape")
    session_filters = _session_scoped_filters(filters)
    sample: GraphCandidateSample | None = None
    try:
        sample = read_graph_candidates(
            analytics=analytics,
            project_id=project_id,
            filters=session_filters,
            observe_type="trace",
            deadline_ms=min(
                int(deadline_ms),
                GRAPH_DECORATION_CANDIDATE_DEADLINE_MS,
            ),
        )
        # A session graph folds every selected trace into per-session aggregates.
        # A distributed sample changes membership and values, so it is renderable
        # only when all declared strata executed and the response retains the
        # selector's explicit sampled metadata. Failed/partial reads still fail
        # closed and never reach the reducer.
        if not sample.query_complete and not (
            sample.query_status == "sampled"
            and sample.query_error_code == "sample_limit"
            and sample.sampling_strategy
            and sample.sampling_strata > 0
            and sample.sampling_strata_completed == sample.sampling_strata
        ):
            raise BoundedGraphReadError(sample.query_error_code or "sample_limit")
        rows = tuple(sample.rows)
        hydration_query_count = 0
        hydration_rows_returned = 0
        hydration_result_payload_bytes = 0
        if metric_id not in _SESSION_IDENTITY_ONLY_METRICS:
            (
                rows,
                hydration_query_count,
                hydration_rows_returned,
                hydration_result_payload_bytes,
            ) = _hydrate_session_trace_candidates(
                analytics=analytics,
                project_id=project_id,
                filters=session_filters,
                rows=rows,
            )
        raw_session_ids = tuple(
            dict.fromkeys(
                str(row.get("trace_session_id"))
                for row in rows
                if row.get("trace_session_id")
            )
        )
        if rows and len(raw_session_ids) == 0:
            raise BoundedGraphReadError("query_failed")
        session_id_map, remap_rows_returned, remap_result_payload_bytes = (
            _canonical_session_ids(
                analytics=analytics,
                session_ids=raw_session_ids,
            )
        )
        return _aggregate_session_candidates(
            sample=sample,
            rows=rows,
            session_id_map=session_id_map,
            interval=interval,
            metric_id=metric_id,
            started=started,
            extra_query_count=(hydration_query_count + (1 if raw_session_ids else 0)),
            extra_rows_returned=hydration_rows_returned + remap_rows_returned,
            extra_result_payload_bytes=(
                hydration_result_payload_bytes + remap_result_payload_bytes
            ),
        )
    except BoundedGraphReadError as exc:
        return degraded_graph_response(
            metric_id,
            exc,
            sample=sample,
            provenance="bounded_candidates",
        )
    except Exception as exc:
        if not is_read_budget_error(exc):
            raise
        return degraded_graph_response(
            metric_id,
            exc,
            sample=sample,
            provenance="bounded_candidates",
        )


def _session_graph_root_estimate(
    *, analytics: Any, project_id: str, filters: list[dict[str, Any]]
) -> int | None:
    """Estimated live-root candidates of the window, or ``None`` if unknown.

    One ``EXPLAIN ESTIMATE`` (part metadata only) with a small server cap,
    read by the shared ``spans`` estimate reducer. A statement that fails, is
    stopped, or answers in an unexpected shape is ``None``: never guess inline.
    An empty answer with the estimate's columns is zero rows; an empty window
    sends nothing and is zero.
    """

    built = session_graph_root_estimate_sql(project_id=project_id, filters=filters)
    if built is None:
        return 0
    query, params = built
    try:
        result = analytics.execute_ch_query(
            query,
            params,
            timeout_ms=_GRAPH_SEED_ESTIMATE_QUERY_MS,
            # Index analysis parallelises over parts; the estimate reads no
            # column data (the raw graph's seed estimate uses the same budget).
            settings={
                "max_threads": cast(Any, settings).DASHBOARD_TRACE_READ_MAX_THREADS
            },
            server_execution_cap_ms=_GRAPH_SEED_ESTIMATE_QUERY_MS,
        )
    except _GRAPH_SEED_PROBE_ERRORS as exc:
        # Fail open to the worker, loudly, as the raw graph's seed probe does:
        # a broken estimate statement must not silently turn inline off.
        logger.warning(
            "session_graph_inline_estimate_unavailable",
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return None
    rows = getattr(result, "data", None)
    if rows is None:
        # The shared reducer reads a missing result set as zero rows (the raw
        # graph's gate wants that); here it is an unknown answer, never inline.
        return None
    return reduce_spans_estimate(rows, getattr(result, "columns", None))


def session_latency_may_inline(
    *, analytics: Any, project_id: str, filters: list[dict[str, Any]]
) -> bool:
    """Whether a Sessions latency chart for ``filters`` may be computed inline.

    Inline is on (``SESSION_GRAPH_INLINE_MAX_ESTIMATED_ROWS`` > 0), the lane
    can carry per-query settings (neither the caps nor the thread pin would
    reach the server otherwise), and the statement is the lean one - the only
    shape the root estimate costs. Pure: no statement, no cache read.

    A total_cost/total_tokens filter adds the member usage pass, which reads
    every live member span and runs one at a time per project and window on
    the worker. Such a chart is never inline: it declines here and takes the
    background path, so the member pass never runs on the request path.
    """

    if int(settings.SESSION_GRAPH_INLINE_MAX_ESTIMATED_ROWS) <= 0:
        return False
    if not bool(getattr(analytics, "supports_per_query_read_settings", True)):
        return False
    if session_system_graph_needs_member_usage(metric_id="latency", filters=filters):
        return False
    return session_graph_reads_lean_roots(project_id=project_id, filters=filters)


def _inline_failure_key(identity: dict[str, Any]) -> str | None:
    """The backoff marker of one requested scope (its raw, unfrozen filters)."""

    return raw_observe_identity_key(_SESSION_GRAPH_NAMESPACE, identity, "inline-failed")


def _inline_failed_recently(identity: dict[str, Any]) -> bool:
    key = _inline_failure_key(identity)
    try:
        return key is not None and cache.get(key) is not None
    except Exception:
        # No marker store means no memory, not a failed request: the attempt
        # below is still bounded by its own share of the wall.
        logger.warning("session_graph_inline_backoff_unavailable", exc_info=True)
        return False


def _remember_inline_failure(identity: dict[str, Any]) -> None:
    """Send the scope straight to the worker for the failed-refresh backoff,
    instead of every poll and reload paying the estimate and the inline wall
    again."""

    key = _inline_failure_key(identity)
    if key is None:
        return
    try:
        cache.set(key, 1, timeout=refresh_failure_seconds())
    except Exception:
        logger.warning("session_graph_inline_backoff_unavailable", exc_info=True)


def _inline_session_latency_graph(
    *,
    analytics: QueryExecutor,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    metric_id: str,
    wall_deadline_ms: int,
    identity: dict[str, Any],
) -> dict[str, Any] | None:
    """Compute an affordable Sessions latency chart inline, or return ``None``.

    Every Sessions latency chart is an exact snapshot, and the exact worker
    has one slot per region: a small tenant's 0.3-1.6 s chart queued behind
    the largest tenant's 30-day read. So on a cache miss, before the job is
    scheduled, one metadata estimate costs the lean statement's root read. At
    or below ``SESSION_GRAPH_INLINE_MAX_ESTIMATED_ROWS`` the SAME statement
    runs here with the interactive settings (one thread), and the chart is
    returned complete and not cached, as an inline trace graph is. The caller
    has already checked ``session_latency_may_inline`` and the cache.

    ``None`` - the caller takes the unchanged background path - when the
    scope's inline read failed within the backoff, the wall is too short to
    share, the estimate is unknown or too large, or the inline read is
    stopped. The whole attempt gets at most half of what is left of the wall
    (``SESSION_GRAPH_INLINE_WALL_MS`` at most) and every statement asks the
    server to stop there, so the fallback still answers inside the browser's
    request timeout; a failed read marks the scope so the next requests skip
    straight to the worker (``session_graph_inline_read_failed`` is the
    alarm).
    """

    if _inline_failed_recently(identity):
        logger.info("session_graph_inline_skipped_after_failure")
        return None
    floor_ms = int(cast(Any, settings).EXACT_GRAPH_MIN_REMAINING_MS)
    inline_wall_ms = min(int(wall_deadline_ms) // 2, SESSION_GRAPH_INLINE_WALL_MS)
    if inline_wall_ms < floor_ms:
        return None
    deadline = ReadDeadline.start(inline_wall_ms)
    capped = WallCappedAnalytics(analytics, deadline, floor_ms=floor_ms)
    max_estimated_rows = int(settings.SESSION_GRAPH_INLINE_MAX_ESTIMATED_ROWS)
    # ``session_latency_may_inline`` already declined every chart with the
    # member usage pass; refuse it here too, so no caller can run it inline.
    if session_system_graph_needs_member_usage(metric_id=metric_id, filters=filters):
        logger.info("session_graph_inline_declined_member_usage")
        return None
    estimated_rows = _session_graph_root_estimate(
        analytics=capped, project_id=project_id, filters=filters
    )
    if estimated_rows is None or estimated_rows > max_estimated_rows:
        logger.info(
            "session_graph_inline_declined",
            estimated_rows=estimated_rows,
            max_estimated_rows=max_estimated_rows,
        )
        return None
    try:
        return read_exact_session_system_graph(
            analytics=capped,
            project_id=project_id,
            filters=filters,
            interval=interval,
            metric_id=metric_id,
            wall_ms=deadline.remaining_ms(floor_ms=floor_ms),
        )
    except ExactGraphReadError as exc:
        error_type = type(exc).__name__
    except Exception as exc:
        if not (is_read_budget_error(exc) or is_clickhouse_query_error(exc)):
            raise
        error_type = type(exc).__name__
    _remember_inline_failure(identity)
    logger.info(
        "session_graph_inline_read_failed",
        estimated_rows=estimated_rows,
        error_type=error_type,
    )
    return None


def _session_scoped_filters(
    filters: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Require graph candidates to belong to a non-null trace session."""

    return [
        *filters,
        {
            "column_id": "trace_session_id",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "is_not_null",
                "filter_value": None,
            },
        },
    ]


def _requested_session_system_metric(call: dict[str, Any]) -> str | None:
    config = call.get("req_data_config") or {}
    if str(config.get("type") or "") != "SYSTEM_METRIC":
        return None
    return session_graph_metric_id(str(config.get("id") or "session_count"))


def _windowed_interval(filters: list[dict[str, Any]], interval: str) -> str:
    window = BaseQueryBuilder.analyze_bounded_datetime_filters(filters, strict=True)
    return _effective_graph_interval(interval, window.start, window.end)


@stamps_metric_statistic("session", _requested_session_system_metric)
def fetch_session_graph_ch(
    *,
    analytics: QueryExecutor,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    req_data_config: dict[str, Any],
    wall_deadline_ms: int = SESSION_GRAPH_WALL_DEADLINE_MS,
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Dispatch rollups, bounded average-trace samples, or exact snapshots.

    Only the delivery-invariant metrics in ``_SESSION_ROLLUP_METRICS`` read the
    rollup; cost, token and latency graphs are exact snapshots even with no
    filter.
    """

    if wall_deadline_ms <= 0:
        raise ValueError("session graph wall deadline must be positive")
    metric_type = str(req_data_config.get("type") or "")
    metric_id = str(req_data_config.get("id") or "session_count")
    filters = list(filters or [])

    if metric_type == "SYSTEM_METRIC":
        metric_id = session_graph_metric_id(metric_id)
        if metric_id not in SESSION_SYSTEM_METRICS:
            raise ValueError("Unsupported session system metric")
        # Latency never reads the rollup: ``spans_per_session`` holds only
        # per-session t-digest states (no latency sum), so an unfiltered
        # latency graph takes the exact statement below with its empty filter
        # set and publishes the same mean as any filtered one - inline when
        # its root estimate is affordable, else as a background snapshot.
        # Cost and token graphs never read it either (see
        # ``_SESSION_ROLLUP_METRICS``): they take the exact snapshot below.
        if (
            metric_id in _SESSION_ROLLUP_METRICS
            and not publishes_latency("session", metric_id)
            and _has_only_positive_window_filters(filters)
        ):
            if not bool(getattr(analytics, "supports_per_query_read_settings", True)):
                return degraded_graph_response(
                    metric_id,
                    BoundedGraphReadError("query_failed", retryable=True),
                    provenance="server_read_policy_unavailable",
                )
            started = monotonic()
            deadline = ReadDeadline.start(
                min(
                    int(wall_deadline_ms),
                    SESSION_GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
                )
            )
            excluded_session_ids, exclusion_query_count = _rollup_excluded_session_ids(
                analytics,
                str(project_id),
                filters,
                deadline=deadline,
                metric_id=metric_id,
            )
            return _fetch_rollup_system_metric_graph(
                analytics=_DeadlineBoundAnalytics(analytics, deadline),
                project_id=str(project_id),
                filters=filters,
                interval=_windowed_interval(filters, interval),
                metric_id=metric_id,
                started=started,
                excluded_session_ids=excluded_session_ids,
                exclusion_query_count=exclusion_query_count,
            )
        if metric_id == "avg_traces_per_session" and _has_only_positive_window_filters(
            filters
        ):
            started = monotonic()
            deadline_ms = min(int(wall_deadline_ms), SESSION_GRAPH_WALL_DEADLINE_MS)
            response = _fetch_system_metric_graph(
                analytics=_DeadlineBoundAnalytics(
                    analytics,
                    ReadDeadline.start(deadline_ms),
                ),
                project_id=str(project_id),
                filters=filters,
                interval=_windowed_interval(filters, interval),
                metric_id=metric_id,
                started=started,
                deadline_ms=deadline_ms,
            )
            response.update(
                {
                    "query_exact": False,
                    "query_provenance": "bounded_candidates",
                }
            )
            return response
        identity = {
            "project_id": str(project_id),
            "filters": filters,
            "interval": interval,
            "metric_id": metric_id,
            "payload_version": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
        }
        if organization_id is not None:
            identity["organization_id"] = str(organization_id)
        if workspace_id is not None:
            identity["workspace_id"] = str(workspace_id)
        pending_payload = _pending_graph_payload(metric_id)
        # A refresh is scheduled, and a snapshot read or refreshed, only for a
        # request that carries both its organization and its workspace.
        can_schedule = bool(organization_id and workspace_id)
        if not can_schedule:
            _refuse_large_topic(str(project_id), filters)

        def accept_snapshot(payload: Any) -> bool:
            # A latency snapshot not marked as the mean is a miss, as is one an
            # older worker computed, and a month/year snapshot must carry the
            # coarse-interval stamp.
            return (
                snapshot_names_its_statistic(
                    _SESSION_GRAPH_NAMESPACE, metric_id, payload
                )
                and _snapshot_keeps_coarse_interval(
                    _SESSION_GRAPH_NAMESPACE, identity, payload
                )
                and _snapshot_has_current_version(_SESSION_GRAPH_NAMESPACE, payload)
            )

        def _strip_markers(payload: Any) -> dict[str, Any]:
            cleaned = _without_graph_payload_version(
                _without_exact_bucket_interval(payload)
            )
            if isinstance(cleaned, dict):
                return cleaned
            return {}

        if publishes_latency("session", metric_id) and session_latency_may_inline(
            analytics=analytics, project_id=str(project_id), filters=filters
        ):
            # An affordable scope is answered now instead of queueing on the
            # one exact slot - but only on a true miss, as the trace path does:
            # a cached hit is served, a running refresh is polled, and an
            # explicit refresh of a hit goes to the worker.
            cached = (
                read_or_schedule_exact_snapshot(
                    _SESSION_GRAPH_NAMESPACE,
                    dict(identity),
                    refresh=False,
                    pending_payload=pending_payload,
                    schedule_on_miss=False,
                    accept_snapshot=accept_snapshot,
                    # An explicit refresh re-calls with refresh=True below; a
                    # probe claim would make that call find its own claim.
                    revalidate_open_window=not refresh,
                )
                if can_schedule
                else None
            )
            hit = (
                isinstance(cached, dict)
                and cached.get("query_status") == "complete"
                and graph_payload_is_publishable(cached, allow_sampled=False)
            )
            if isinstance(cached, dict) and cached.get("query_refreshing") is True:
                return _strip_markers(cached)
            if hit and not refresh and isinstance(cached, dict):
                return _strip_markers(cached)
            if not hit:
                inline = _inline_session_latency_graph(
                    analytics=analytics,
                    project_id=str(project_id),
                    filters=filters,
                    interval=interval,
                    metric_id=metric_id,
                    wall_deadline_ms=wall_deadline_ms,
                    identity=identity,
                )
                if inline is not None:
                    return inline
        if not can_schedule:
            # There is no background lane for a request without a workspace,
            # and the statement is not run inline; retrying cannot change the
            # missing workspace.
            raise BoundedGraphReadError("workspace_required", retryable=False)
        return _strip_markers(
            read_or_schedule_exact_snapshot(
                _SESSION_GRAPH_NAMESPACE,
                identity,
                refresh=bool(refresh),
                pending_payload=pending_payload,
                accept_snapshot=accept_snapshot,
                # A revisit of an open window serves the hit and refreshes it.
                revalidate_open_window=True,
            )
        )

    # Eval and annotation graphs, like filtered system graphs, are exact
    # aggregation snapshots. Their request path only schedules/polls work and
    # performs no ClickHouse read.
    bounded_analytics = _DeadlineBoundAnalytics(
        analytics,
        ReadDeadline.start(min(int(wall_deadline_ms), SESSION_GRAPH_WALL_DEADLINE_MS)),
    )
    session_filters = _session_scoped_filters(filters)
    if metric_type == "EVAL":
        return fetch_eval_graph_ch(
            analytics=bounded_analytics,
            project_id=project_id,
            filters=session_filters,
            interval=interval,
            req_data_config=req_data_config,
            observe_type="trace",
            refresh=refresh,
            aggregation_context="session",
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
    if metric_type == "ANNOTATION":
        return fetch_annotation_graph_ch(
            analytics=bounded_analytics,
            project_id=project_id,
            filters=session_filters,
            interval=interval,
            req_data_config=req_data_config,
            observe_type="trace",
            refresh=refresh,
            aggregation_context="session",
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
    raise ValueError("Unsupported session graph metric type")


__all__ = [
    "SESSION_GRAPH_QUERY_TIMEOUT_MS",
    "SESSION_GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS",
    "SESSION_GRAPH_WALL_DEADLINE_MS",
    "SESSION_SYSTEM_METRICS",
    "fetch_session_graph_ch",
    "session_graph_metric_id",
]
