"""ClickHouse span reads for the cluster RCA agent.

Covers both single-trace reads (trace summarizer bundle, ``read(trace)``,
``read(span)``) and cluster-wide span/trace/session reads (list, search,
aggregate, timeline). CH ``spans`` is the source of truth for tracing
telemetry; the PG table is the legacy mirror.

Reads are project-scoped, dedup the ReplacingMergeTree via ``LIMIT 1 BY id``,
and filter ``is_deleted = 0`` — mirroring the prod span_list builder.
Returns are column-keyed dicts (the natural DB-row shape); the agent reshapes
them into LLM-facing payloads with aliases.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal, overload

import structlog

from tracer.services.clickhouse.application_read_policy import application_read_context
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.clickhouse.v2.span_reader import CHSpan

logger = structlog.get_logger(__name__)


# Columns cluster_rca needs off a span. Aliased to the agent's vocabulary.
# Includes the trace-level fields denormalized onto every span row
# (trace_name / trace_session_id) so the agent can derive trace context
# without a separate PG Trace read.
_SPAN_COLS = (
    "toString(id) AS span_id",
    "trace_id",
    "parent_span_id",
    "name",
    "observation_type",
    "operation_name",
    "status",
    "status_message",
    "latency_ms",
    "toString(start_time) AS start_time",
    "toString(end_time) AS end_time",
    "input",
    "output",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "tags",
    "trace_name",
    "toString(trace_session_id) AS trace_session_id",
)


def _rows_to_dicts(rows: list, cols: tuple) -> list[dict[str, Any]]:
    keys = [c.split(" AS ")[-1].strip() for c in cols]
    return [dict(zip(keys, row, strict=False)) for row in rows]


# Agent dict keys, derived from _SPAN_COLS so the raw-SQL and CHSpan aliasing
# paths can't drift (test_cluster_rca_spans pins the equality).
_AGENT_SPAN_KEYS = tuple(c.split(" AS ")[-1].strip() for c in _SPAN_COLS)


def _chspan_to_agent_dict(s: CHSpan) -> dict[str, Any]:
    """Map a CHSpan to the agent's column-aliased dict (same keys as
    ``_rows_to_dicts(_SPAN_COLS)``). ``span_id`` is ``CHSpan.id``; times are
    stringified to match the prior ``toString(...)`` shape.
    """
    return {
        "span_id": str(s.id),
        "trace_id": str(s.trace_id),
        "parent_span_id": s.parent_span_id,
        "name": s.name,
        "observation_type": s.observation_type,
        "operation_name": s.operation_name,
        "status": s.status,
        "status_message": s.status_message,
        "latency_ms": s.latency_ms,
        "start_time": str(s.start_time) if s.start_time else None,
        "end_time": str(s.end_time) if s.end_time else None,
        "input": s.input,
        "output": s.output,
        "model": s.model,
        "provider": s.provider,
        "prompt_tokens": s.prompt_tokens,
        "completion_tokens": s.completion_tokens,
        "total_tokens": s.total_tokens,
        "cost": s.cost,
        "tags": s.tags,
        "trace_name": s.trace_name,
        "trace_session_id": s.trace_session_id,
    }


def _ids_list(trace_ids: Iterable[str]) -> list[str]:
    return [str(t) for t in trace_ids if t]


# Pooled clickhouse-driver client (the analytics layer's singleton); the agent's
# raw-SQL reads share it instead of opening a fresh HTTP client per query.
_analytics = AnalyticsQueryService()

# Server-side ClickHouse max_execution_time cap (ms) for cluster_rca reads.
# Passed as server_execution_cap_ms (while timeout_ms stays for legacy executor
# compatibility) so ClickHouse bounds statement execution directly, not only
# the client socket wall and memory ceiling.
_READ_EXECUTION_CAP_MS = 10000
_READ_TIMEOUT_MS = _READ_EXECUTION_CAP_MS
# Real server-side ClickHouse max_execution_time cap (ms) for search count
# aggregates, so a slow count degrades cleanly instead of discarding the page.
_SEARCH_COUNT_EXECUTION_CAP_MS = _READ_EXECUTION_CAP_MS

# Shared case-insensitive substring predicate for search(spans/traces/sessions).
# Order cheap non-Nullable columns before larger input/output payloads so
# ClickHouse short-circuits before decompressing input/output where possible.
_SPAN_TEXT_MATCH_PRED = (
    "(positionCaseInsensitive(name, %(q)s) > 0 "
    "OR positionCaseInsensitive(status_message, %(q)s) > 0 "
    "OR positionCaseInsensitive(input, %(q)s) > 0 "
    "OR positionCaseInsensitive(output, %(q)s) > 0)"
)


@overload
def _execute_read(
    query: str,
    params: dict,
    *,
    server_execution_cap_ms: int | None = _READ_EXECUTION_CAP_MS,
    none_on_error: Literal[False] = False,
) -> list: ...


@overload
def _execute_read(
    query: str,
    params: dict,
    *,
    server_execution_cap_ms: int | None = _READ_EXECUTION_CAP_MS,
    none_on_error: Literal[True],
) -> list | None: ...


def _execute_read(
    query: str,
    params: dict,
    *,
    server_execution_cap_ms: int | None = _READ_EXECUTION_CAP_MS,
    none_on_error: bool = False,
) -> list | None:
    # Route through AnalyticsQueryService (pooled clickhouse-driver). It returns
    # column-keyed dicts; re-tuple in driver column order so the positional
    # consumers in this file keep working unchanged. clickhouse-driver binds a
    # list directly for ``IN %(x)s``, so no tuple normalization is needed.
    try:
        result = _analytics.execute_ch_query(
            query,
            params,
            timeout_ms=_READ_TIMEOUT_MS,
            server_execution_cap_ms=server_execution_cap_ms,
        )
        cols = result.columns or []
        return [tuple(row[c] for c in cols) for row in result.data]
    except Exception as e:
        logger.warning("cluster_rca_ch_span_read_failed", error=str(e))
        return None if none_on_error else []


def spans_for_trace(project_id: str, trace_id: str) -> list[dict[str, Any]]:
    """All spans of one trace, ordered by start_time (full columns).

    Powers the trace summarizer's top-down bundle and read(trace)'s span
    skeleton. Empty list when CH is unavailable.
    """
    if not trace_id:
        return []
    # Delegate to the canonical CHSpanReader (v2, FINAL-deduped, project-scoped)
    # instead of a parallel raw-SQL read; alias CHSpan → the agent dict shape.
    try:
        with application_read_context(execution_cap_ms=_READ_EXECUTION_CAP_MS):
            reader = get_reader()
            try:
                spans = reader.list_by_trace(str(trace_id), project_id=str(project_id))
            finally:
                reader.close()
    except Exception as e:
        logger.warning("cluster_rca_ch_span_read_failed", error=str(e))
        return []
    return [_chspan_to_agent_dict(s) for s in spans]


def read_span(project_id: str, span_id: str) -> dict[str, Any] | None:
    """One span by id, or None if absent / CH unavailable. Delegates to the
    canonical CHSpanReader (v2, version-deduped, project-scoped)."""
    if not span_id:
        return None
    try:
        with application_read_context(execution_cap_ms=_READ_EXECUTION_CAP_MS):
            reader = get_reader()
            try:
                span = reader.get(str(span_id), project_id=str(project_id))
            finally:
                reader.close()
    except Exception as e:
        logger.warning("cluster_rca_ch_span_read_failed", error=str(e))
        return None
    return _chspan_to_agent_dict(span) if span else None


def _hydrate_rca_rows(
    project_id: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Hydrate any items_v1 rows in place and strip trajectory pointer columns."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        ENCODING_ITEMS_V1,
        TRAJECTORY_SPAN_COLUMNS,
        hydrate_span_dicts,
    )

    if any(r.get("payload_encoding") == ENCODING_ITEMS_V1 for r in rows):

        def _query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            res = _execute_read(sql, params)
            return [
                {"scope_id": r[0], "item_hash": r[1], "content": r[2]}
                for r in res
                if len(r) >= 3
            ]

        hydrate_span_dicts(
            rows,
            _query,
            project_id_fallback=str(project_id),
            attr_key="_unused_rca_attr",
        )
    for r in rows:
        for col in TRAJECTORY_SPAN_COLUMNS:
            r.pop(col, None)
    return rows


def list_spans_in_traces(
    project_id: str,
    trace_ids: Iterable[str],
    *,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Paginated span list across a trace set. Returns (page, total_distinct)."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TRAJECTORY_SPAN_COLUMNS,
        is_trajectory_store_read_enabled,
    )

    ids = _ids_list(trace_ids)
    if not ids:
        return [], 0
    include_traj = is_trajectory_store_read_enabled()
    query_cols = _SPAN_COLS + TRAJECTORY_SPAN_COLUMNS if include_traj else _SPAN_COLS
    cols = ", ".join(query_cols)
    base = (
        "FROM spans WHERE project_id = %(pid)s AND is_deleted = 0 "
        "AND trace_id IN %(tids)s"
    )
    params = {"pid": str(project_id), "tids": ids, "limit": limit, "offset": offset}
    page = _rows_to_dicts(
        _execute_read(
            f"SELECT {cols} {base} ORDER BY trace_id, spans.start_time "
            "LIMIT 1 BY id LIMIT %(limit)s OFFSET %(offset)s",
            params,
        ),
        query_cols,
    )
    if include_traj:
        _hydrate_rca_rows(project_id, page)
    total_rows = _execute_read(f"SELECT uniqExact(id) {base}", params)
    return page, (int(total_rows[0][0]) if total_rows else 0)


def search_spans_in_traces(
    project_id: str,
    trace_ids: Iterable[str],
    query_text: str,
    *,
    limit: int = 20,
) -> tuple[list[dict[str, Any]] | None, tuple[int, int] | None]:
    """Case-insensitive substring search over span input/output/name/
    status_message within a trace set.

    Returns ``(page, (total_spans, matched_traces))``. Returns ``(None, None)``
    when the page read itself fails (distinguishable from a real empty page
    ``([], (0, 0))``). When only the capped count aggregate fails (returning
    ``[]``), returns ``(page, None)`` so callers keep the page with null counts
    instead of zero.
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TRAJECTORY_SPAN_COLUMNS,
        is_trajectory_store_read_enabled,
    )

    ids = _ids_list(trace_ids)
    if not ids or not query_text:
        return [], (0, 0)
    include_traj = is_trajectory_store_read_enabled()
    query_cols = _SPAN_COLS + TRAJECTORY_SPAN_COLUMNS if include_traj else _SPAN_COLS
    cols = ", ".join(query_cols)
    base = (
        "FROM spans "
        "PREWHERE project_id = %(pid)s AND is_deleted = 0 "
        "AND trace_id IN %(tids)s "
        f"WHERE {_SPAN_TEXT_MATCH_PRED}"
    )
    count_params: dict[str, Any] = {
        "pid": str(project_id),
        "tids": ids,
        "q": query_text,
    }
    raw_rows = _execute_read(
        f"SELECT {cols} {base} ORDER BY trace_id, spans.start_time "
        "LIMIT 1 BY id LIMIT %(limit)s",
        {**count_params, "limit": limit},
        none_on_error=True,
    )
    if raw_rows is None:
        return None, None
    if not raw_rows:
        return [], (0, 0)
    rows = _rows_to_dicts(raw_rows, query_cols)
    if include_traj:
        rows = _hydrate_rca_rows(project_id, rows)
    count_rows = _execute_read(
        f"SELECT uniqExact(id), uniqExact(trace_id) {base}",
        count_params,
        server_execution_cap_ms=_SEARCH_COUNT_EXECUTION_CAP_MS,
    )
    if not count_rows:
        return rows, None
    return rows, (int(count_rows[0][0]), int(count_rows[0][1]))


# group_by token → (CH column, extra predicate) for span_count aggregation.
_SPAN_AGG_FIELDS: dict[str, tuple[str, str | None]] = {
    "span_tool_name": ("name", "observation_type = 'tool'"),
    "span_status": ("status", None),
    "span_type": ("observation_type", None),
}


def aggregate_span_field(
    project_id: str,
    trace_ids: Iterable[str],
    group_by: str,
) -> tuple[list[dict[str, Any]], int] | None:
    """span_count grouped by a whitelisted field (deduped via LIMIT 1 BY id).
    Returns (buckets, total) or None if group_by isn't whitelisted."""
    if group_by not in _SPAN_AGG_FIELDS:
        return None
    ids = _ids_list(trace_ids)
    if not ids:
        return [], 0
    field, extra = _SPAN_AGG_FIELDS[group_by]
    extra_pred = f"AND {extra}" if extra else ""
    query = f"""
        SELECT {field} AS k, count() AS c
        FROM (
            SELECT id, {field}
            FROM spans
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(tids)s
              {extra_pred}
            LIMIT 1 BY id
        )
        GROUP BY k ORDER BY c DESC
    """
    rows = _execute_read(query, {"pid": str(project_id), "tids": ids})
    buckets = [{"key": r[0] or "(none)", "count": r[1]} for r in rows]
    return buckets, sum(b["count"] for b in buckets)


def trace_roots(project_id: str, trace_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Per-trace representative (root) I/O + context, keyed by trace_id.

    The trace's I/O is its earliest span's I/O (argMin on start_time). Used
    for list(traces) snippets, read(session) member previews, etc. — a single
    batched query instead of N per-trace fetches.
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        is_trajectory_store_read_enabled,
    )

    ids = _ids_list(trace_ids)
    if not ids:
        return {}
    if not is_trajectory_store_read_enabled():
        query = """
            SELECT
                trace_id,
                argMin(input, start_time)       AS input,
                argMin(output, start_time)      AS output,
                any(trace_name)                 AS trace_name,
                toString(any(trace_session_id)) AS trace_session_id,
                max(status = 'ERROR')           AS has_error,
                min(start_time)                 AS first_start
            FROM (
                SELECT trace_id, input, output, trace_name, trace_session_id,
                       status, start_time, id
                FROM spans
                WHERE project_id = %(pid)s AND is_deleted = 0
                  AND trace_id IN %(tids)s
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        """
        rows = _execute_read(query, {"pid": str(project_id), "tids": ids})
        return {
            str(r[0]): {
                "input": r[1],
                "output": r[2],
                "trace_name": r[3],
                "trace_session_id": r[4] or None,
                "has_error": bool(r[5]),
                "first_start": str(r[6]) if r[6] else None,
            }
            for r in rows
        }

    # Pack I/O and trajectory pointer columns into a single argMin tuple keyed
    # on (start_time, id) so equal-timestamp spans can never mix pointers from
    # one span with previews from another.
    query = """
        SELECT
            trace_id,
            root_io.1 AS input,
            root_io.2 AS output,
            trace_name,
            trace_session_id,
            has_error,
            first_start,
            root_io.3 AS input_item_hashes,
            root_io.4 AS output_item_hashes,
            root_io.5 AS tool_def_hashes,
            root_io.6 AS item_scope_id,
            root_io.7 AS payload_encoding,
            root_io.8 AS payload_envelope
        FROM (
            SELECT
                trace_id,
                argMin(
                    tuple(input, output, input_item_hashes, output_item_hashes,
                          tool_def_hashes, item_scope_id, payload_encoding,
                          payload_envelope),
                    tuple(start_time, id)
                )                               AS root_io,
                any(trace_name)                 AS trace_name,
                toString(any(trace_session_id)) AS trace_session_id,
                max(status = 'ERROR')           AS has_error,
                min(start_time)                 AS first_start
            FROM (
                SELECT trace_id, input, output, trace_name, trace_session_id,
                       status, start_time, id,
                       input_item_hashes, output_item_hashes, tool_def_hashes,
                       item_scope_id, payload_encoding, payload_envelope
                FROM spans
                WHERE project_id = %(pid)s AND is_deleted = 0
                  AND trace_id IN %(tids)s
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        )
    """
    rows = _execute_read(query, {"pid": str(project_id), "tids": ids})
    dicts: list[dict[str, Any]] = []
    for r in rows:
        dicts.append(
            {
                "trace_id": str(r[0]),
                "input": r[1],
                "output": r[2],
                "trace_name": r[3],
                "trace_session_id": r[4] or None,
                "has_error": bool(r[5]),
                "first_start": str(r[6]) if r[6] else None,
                "input_item_hashes": r[7],
                "output_item_hashes": r[8],
                "tool_def_hashes": r[9],
                "item_scope_id": r[10],
                "payload_encoding": r[11],
                "payload_envelope": r[12],
            }
        )
    _hydrate_rca_rows(project_id, dicts)
    out: dict[str, dict[str, Any]] = {}
    for d in dicts:
        tid = d.pop("trace_id")
        out[tid] = d
    return out


# group_by token → CH trace-level column for trace_count aggregation.
_TRACE_AGG_FIELDS: dict[str, str] = {
    "version": "toString(project_version_id)",
    "session_id": "toString(trace_session_id)",
}


def aggregate_trace_field(
    project_id: str, trace_ids: Iterable[str], group_by: str
) -> tuple[list[dict[str, Any]], int] | None:
    """trace_count grouped by a CH trace-level field (version / session_id).
    Counts distinct traces per value. Returns (buckets, total) or None if
    group_by isn't a CH trace field (caller falls back to PG/relational)."""
    field = _TRACE_AGG_FIELDS.get(group_by)
    if field is None:
        return None
    ids = _ids_list(trace_ids)
    if not ids:
        return [], 0
    query = f"""
        SELECT k, uniqExact(trace_id) AS c
        FROM (
            SELECT trace_id, {field} AS k, id
            FROM spans
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(tids)s
            LIMIT 1 BY id
        )
        GROUP BY k ORDER BY c DESC
    """
    rows = _execute_read(query, {"pid": str(project_id), "tids": ids})
    buckets = [{"key": r[0] or "(none)", "count": r[1]} for r in rows]
    return buckets, len(ids)


def timeline_trace_counts(
    project_id: str, trace_ids: Iterable[str], bucket: str = "hour"
) -> list[dict[str, Any]]:
    """Distinct-trace count per time bucket (trace's earliest span time)."""
    bucket_fn = {
        "minute": "toStartOfMinute",
        "hour": "toStartOfHour",
        "day": "toStartOfDay",
    }.get(bucket)
    ids = _ids_list(trace_ids)
    if not bucket_fn or not ids:
        return []
    query = f"""
        SELECT {bucket_fn}(first_start) AS b, count() AS c
        FROM (
            SELECT trace_id, min(start_time) AS first_start
            FROM (
                SELECT trace_id, start_time, id FROM spans
                WHERE project_id = %(pid)s AND is_deleted = 0
                  AND trace_id IN %(tids)s
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        )
        GROUP BY b ORDER BY b
    """
    rows = _execute_read(query, {"pid": str(project_id), "tids": ids})
    return [{"bucket_start": str(r[0]) if r[0] else None, "count": r[1]} for r in rows]


def search_trace_ids(
    project_id: str, trace_ids: Iterable[str], query_text: str, *, limit: int = 50
) -> tuple[list[str] | None, int | None]:
    """Distinct trace_ids whose any span matches input/output/name/
    status_message, plus exact distinct trace count.

    Returns ``(None, None)`` if the page read fails, or ``(matched, None)`` if
    only the capped count read fails.
    """
    ids = _ids_list(trace_ids)
    if not ids or not query_text:
        return [], 0
    base = (
        "FROM spans "
        "PREWHERE project_id = %(pid)s AND is_deleted = 0 "
        "AND trace_id IN %(tids)s "
        f"WHERE {_SPAN_TEXT_MATCH_PRED}"
    )
    count_params: dict[str, Any] = {
        "pid": str(project_id),
        "tids": ids,
        "q": query_text,
    }
    raw_rows = _execute_read(
        f"SELECT DISTINCT toString(trace_id) {base} LIMIT %(limit)s",
        {**count_params, "limit": limit},
        none_on_error=True,
    )
    if raw_rows is None:
        return None, None
    if not raw_rows:
        return [], 0
    matched = [str(r[0]) for r in raw_rows]
    count_rows = _execute_read(
        f"SELECT uniqExact(trace_id) {base}",
        count_params,
        server_execution_cap_ms=_SEARCH_COUNT_EXECUTION_CAP_MS,
    )
    if not count_rows:
        return matched, None
    return matched, int(count_rows[0][0])


def search_sessions_in_traces(
    project_id: str,
    trace_ids: Iterable[str],
    query_text: str,
    *,
    limit: int = 20,
) -> tuple[list[str] | None, tuple[int, int] | None]:
    """Distinct session_ids of traces whose any span matches input/output/name/
    status_message, plus ``(total_sessions, matched_traces)``.

    The session is resolved at trace level: the matching span need not carry
    ``trace_session_id`` itself (collector-written child spans often do not;
    only the span with a ``session.id`` attribute, usually the root, is
    stamped). ``matched_traces`` counts matching traces that have a session.

    Returns ``(None, None)`` if the page read fails, or ``(sessions, None)`` if
    only the capped count read fails.
    """
    ids = _ids_list(trace_ids)
    if not ids or not query_text:
        return [], (0, 0)
    matching_trace_ids = (
        "SELECT trace_id FROM spans "
        "PREWHERE project_id = %(pid)s AND is_deleted = 0 "
        "AND trace_id IN %(tids)s "
        f"WHERE {_SPAN_TEXT_MATCH_PRED}"
    )
    base = (
        "FROM spans "
        "PREWHERE project_id = %(pid)s AND is_deleted = 0 "
        "AND trace_id IN %(tids)s "
        "AND trace_session_id IS NOT NULL "
        f"WHERE trace_id IN ({matching_trace_ids})"
    )
    count_params: dict[str, Any] = {
        "pid": str(project_id),
        "tids": ids,
        "q": query_text,
    }
    raw_rows = _execute_read(
        f"SELECT DISTINCT toString(trace_session_id) {base} LIMIT %(limit)s",
        {**count_params, "limit": limit},
        none_on_error=True,
    )
    if raw_rows is None:
        return None, None
    if not raw_rows:
        return [], (0, 0)
    sessions = [str(r[0]) for r in raw_rows if r[0]]
    count_sql = f"SELECT uniqExact(trace_session_id), uniqExact(trace_id) {base}"
    count_rows = _execute_read(
        count_sql,
        count_params,
        server_execution_cap_ms=_SEARCH_COUNT_EXECUTION_CAP_MS,
    )
    if not count_rows:
        return sessions, None
    return sessions, (int(count_rows[0][0]), int(count_rows[0][1]))


def distinct_sessions(project_id: str, trace_ids: Iterable[str]) -> list[str]:
    """Distinct trace_session_id values across a trace set (non-empty)."""
    ids = _ids_list(trace_ids)
    if not ids:
        return []
    query = """
        SELECT DISTINCT toString(trace_session_id)
        FROM spans
        WHERE project_id = %(pid)s AND is_deleted = 0
          AND trace_id IN %(tids)s
          AND trace_session_id IS NOT NULL
          AND toString(trace_session_id) != ''
    """
    rows = _execute_read(query, {"pid": str(project_id), "tids": ids})
    return [r[0] for r in rows if r[0]]


def traces_in_session(project_id: str, session_id: str) -> dict[str, dict[str, Any]]:
    """Per-trace root info for all traces in one session (chronological via
    first_start). Powers read(session). Returns {trace_id: root-info}."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        is_trajectory_store_read_enabled,
    )

    if not session_id:
        return {}
    if not is_trajectory_store_read_enabled():
        query = """
            SELECT
                trace_id,
                argMin(input, start_time)  AS input,
                argMin(output, start_time) AS output,
                any(trace_name)            AS trace_name,
                max(status = 'ERROR')      AS has_error,
                min(start_time)            AS first_start
            FROM (
                SELECT trace_id, input, output, trace_name, status, start_time, id
                FROM spans
                WHERE project_id = %(pid)s AND is_deleted = 0
                  AND toString(trace_session_id) = %(sid)s
                LIMIT 1 BY id
            )
            GROUP BY trace_id
            ORDER BY first_start
        """
        rows = _execute_read(query, {"pid": str(project_id), "sid": str(session_id)})
        return {
            str(r[0]): {
                "input": r[1],
                "output": r[2],
                "trace_name": r[3],
                "has_error": bool(r[4]),
                "first_start": str(r[5]) if r[5] else None,
            }
            for r in rows
        }

    query = """
        SELECT
            trace_id,
            root_io.1 AS input,
            root_io.2 AS output,
            trace_name,
            has_error,
            first_start,
            root_io.3 AS input_item_hashes,
            root_io.4 AS output_item_hashes,
            root_io.5 AS tool_def_hashes,
            root_io.6 AS item_scope_id,
            root_io.7 AS payload_encoding,
            root_io.8 AS payload_envelope
        FROM (
            SELECT
                trace_id,
                argMin(
                    tuple(input, output, input_item_hashes, output_item_hashes,
                          tool_def_hashes, item_scope_id, payload_encoding,
                          payload_envelope),
                    tuple(start_time, id)
                )                      AS root_io,
                any(trace_name)        AS trace_name,
                max(status = 'ERROR')  AS has_error,
                min(start_time)        AS first_start
            FROM (
                SELECT trace_id, input, output, trace_name, status, start_time, id,
                       input_item_hashes, output_item_hashes, tool_def_hashes,
                       item_scope_id, payload_encoding, payload_envelope
                FROM spans
                WHERE project_id = %(pid)s AND is_deleted = 0
                  AND toString(trace_session_id) = %(sid)s
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        )
        ORDER BY first_start
    """
    rows = _execute_read(query, {"pid": str(project_id), "sid": str(session_id)})
    dicts: list[dict[str, Any]] = []
    for r in rows:
        dicts.append(
            {
                "trace_id": str(r[0]),
                "input": r[1],
                "output": r[2],
                "trace_name": r[3],
                "has_error": bool(r[4]),
                "first_start": str(r[5]) if r[5] else None,
                "input_item_hashes": r[6],
                "output_item_hashes": r[7],
                "tool_def_hashes": r[8],
                "item_scope_id": r[9],
                "payload_encoding": r[10],
                "payload_envelope": r[11],
            }
        )
    _hydrate_rca_rows(project_id, dicts)
    out: dict[str, dict[str, Any]] = {}
    for d in dicts:
        tid = d.pop("trace_id")
        out[tid] = d
    return out


def error_messages_in_traces(
    project_id: str,
    trace_ids: Iterable[str],
    *,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Distinct ERROR-status span status_messages with counts. Returns
    (page_items, total_distinct)."""
    ids = _ids_list(trace_ids)
    if not ids:
        return [], 0
    query = """
        SELECT status_message AS k, count() AS c
        FROM (
            SELECT id, status_message
            FROM spans
            WHERE project_id = %(pid)s AND is_deleted = 0
              AND trace_id IN %(tids)s
              AND status = 'ERROR'
              AND notEmpty(ifNull(status_message, ''))
            LIMIT 1 BY id
        )
        GROUP BY k ORDER BY c DESC
    """
    rows = _execute_read(query, {"pid": str(project_id), "tids": ids})
    total = len(rows)
    page = rows[offset : offset + limit]
    return [{"key": r[0], "count": r[1]} for r in page], total
