"""ClickHouse span reads for the cluster RCA agent.

Covers both single-trace reads (trace summarizer bundle, ``read(trace)``,
``read(span)``) and cluster-wide span/trace/session reads (list, search,
aggregate, timeline). CH ``spans`` is the source of truth for tracing
telemetry; the PG table is the legacy mirror.

Reads are project-scoped. The list, aggregate, root, session and error reads
resolve the ReplacingMergeTree with ``_latest_spans``: the newest ``_version``
of each span (``trace_id, id``) first, then ``is_deleted = 0`` and every
predicate on a column an update can change, on that newest version. The text
searches (``_rca_text_search``) keep the dev statement, with the text
predicate in the scan: they are not yet version-resolved, so an older live
version of an updated or deleted span can still match.
Returns are column-keyed dicts (the natural DB-row shape); the agent reshapes
them into LLM-facing payloads with aliases.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, overload

import structlog

from tracer.services.clickhouse.application_read_policy import application_read_context
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.v2 import get_reader, trajectory_sql
from tracer.services.clickhouse.v2.span_reader import CHSpan

logger = structlog.get_logger(__name__)


# Columns cluster_rca needs off a span. Aliased to the agent's vocabulary.
# Includes the trace-level fields denormalized onto every span row
# (trace_name / trace_session_id) so the agent can derive trace context
# without a separate PG Trace read.
if TYPE_CHECKING:
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
    )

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
# The stored columns behind _SPAN_COLS, in the same order: what the
# newest-version subquery must carry for the outer _SPAN_COLS projection.
_SPAN_STORED_COLS = (
    "id",
    "trace_id",
    "parent_span_id",
    "name",
    "observation_type",
    "operation_name",
    "status",
    "status_message",
    "latency_ms",
    "start_time",
    "end_time",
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
    "trace_session_id",
)

# The columns the dedup subquery always carries under their own names: the
# spans sorting key, so the enclosing reads can filter, order and group on
# any key column (observation_type, start_time, trace_id, id).
_LATEST_SPANS_KEY_COLS = (
    "project_id",
    "observation_type",
    "service_name",
    "start_time",
    "trace_id",
    "id",
)


def _latest_spans(
    where: str, columns: Iterable[str] = (), *, alias: str = "latest_spans"
) -> str:
    """The newest version of each span that ``where`` admits, as a derived
    table named ``alias`` (``CHSpanReader._dedup_sql`` semantics, keyed per
    span).

    Versions collapse per span, ``ORDER BY _version DESC LIMIT 1 BY
    trace_id, id``: the newest ``_version`` of an id wins even when an
    older row of it sits under another sorting key (a moved key the writer
    could not retire), and a tombstone the writer leaves on an old key, one
    version below the new row, loses to the new row.

    ``where`` (a ``WHERE`` or ``PREWHERE`` clause) may only bound the rows
    by what every version of a span shares: the project, the trace set, or
    an id set. ``is_deleted = 0`` and any filter on a column an update can
    change (status, text, session) belong on the enclosing query. Applied
    before the dedup, they bring back an older version of a span whose
    newest version is deleted or changed. The subquery carries ``columns``,
    the key columns and ``is_deleted``, all under their stored names.
    """
    cols = ", ".join(dict.fromkeys((*columns, *_LATEST_SPANS_KEY_COLS, "is_deleted")))
    return (
        f"(SELECT {cols} FROM spans {where}"
        f" ORDER BY _version DESC LIMIT 1 BY trace_id, id) AS {alias}"
    )


# The project and trace-set scope of the newest-version subquery.
_RCA_SET_WHERE = "WHERE project_id = %(pid)s AND trace_id IN %(tids)s"
# A span page's order: the stored start_time column of the derived table, not
# the toString() alias _SPAN_COLS projects.
_RCA_SPAN_ORDER = "trace_id, latest_spans.start_time"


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
# The cluster's trace ids are rendered into the statement, about 40 bytes each,
# so a few thousand traces pass ClickHouse's 256 KiB default max_query_size.
# This leaves room for about 400,000 ids; a larger statement is refused.
_READ_SETTINGS = {"max_query_size": 16 * 1024 * 1024}


class ClusterReadUnavailable(RuntimeError):
    """A read of the cluster's spans failed: the answer is unknown, which is
    not the same as no matching spans. The text is shown to the agent."""

    def __init__(self) -> None:
        super().__init__(
            "ClickHouse could not complete this read. Retry it, or narrow the filter."
        )


# Shared case-insensitive substring predicate for search(spans/traces/sessions).
# Order cheap non-Nullable columns before larger input/output payloads so
# ClickHouse short-circuits before decompressing input/output where possible.
_SPAN_TEXT_MATCH_PRED = (
    "(positionCaseInsensitive(name, %(q)s) > 0 "
    "OR positionCaseInsensitive(status_message, %(q)s) > 0 "
    "OR positionCaseInsensitive(input, %(q)s) > 0 "
    "OR positionCaseInsensitive(output, %(q)s) > 0)"
)


def _execute_read_raising(
    query: str,
    params: dict,
    *,
    server_execution_cap_ms: int | None = _READ_EXECUTION_CAP_MS,
) -> list:
    # Route through AnalyticsQueryService (pooled clickhouse-driver). It returns
    # column-keyed dicts; re-tuple in driver column order so the positional
    # consumers in this file keep working unchanged. clickhouse-driver binds a
    # list directly for ``IN %(x)s``, so no tuple normalization is needed.
    result = _analytics.execute_ch_query(
        query,
        params,
        timeout_ms=_READ_TIMEOUT_MS,
        settings=_READ_SETTINGS,
        server_execution_cap_ms=server_execution_cap_ms,
    )
    cols = result.columns or []
    return [tuple(row[c] for c in cols) for row in result.data]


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
    try:
        return _execute_read_raising(
            query, params, server_execution_cap_ms=server_execution_cap_ms
        )
    except Exception as e:
        logger.warning("cluster_rca_ch_span_read_failed", error=str(e))
        return None if none_on_error else []


def _required_read(query: str, params: dict) -> list:
    """The read of a list, count or roll-up the agent takes as evidence: a
    failed read raises ``ClusterReadUnavailable`` (a tool error), never an
    empty result that reads as "this cluster has none"."""
    rows = _execute_read(query, params, none_on_error=True)
    if rows is None:
        raise ClusterReadUnavailable()
    return rows


def spans_for_trace(project_id: str, trace_id: str) -> list[dict[str, Any]]:
    """All spans of one trace, ordered by start_time (full columns).

    Powers the trace summarizer's top-down bundle and read(trace)'s span
    skeleton. A failed read raises ``ClusterReadUnavailable``.
    """
    if not trace_id:
        return []
    # Delegate to the canonical CHSpanReader (v2, FINAL-deduped, project-scoped)
    # instead of a parallel raw-SQL read; alias CHSpan → the agent dict shape.
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
        raise_if_content_unavailable,
    )

    try:
        with application_read_context(execution_cap_ms=_READ_EXECUTION_CAP_MS):
            reader = get_reader()
            try:
                spans = reader.list_by_trace(str(trace_id), project_id=str(project_id))
            finally:
                reader.close()
    except TrajectoryHydrationUnavailable:
        # Content temporarily unreadable: a tool error, never a silent [].
        raise
    except Exception as e:
        logger.warning("cluster_rca_ch_span_read_failed", error=str(e))
        raise ClusterReadUnavailable() from e
    raise_if_content_unavailable(spans, surface="cluster_rca")
    return [_chspan_to_agent_dict(s) for s in spans]


def read_span(project_id: str, span_id: str) -> dict[str, Any] | None:
    """One span by id, or None if absent. Delegates to the canonical
    CHSpanReader (v2, version-deduped, project-scoped). A failed read raises
    ``ClusterReadUnavailable``."""
    if not span_id:
        return None
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
        raise_if_content_unavailable,
    )

    try:
        with application_read_context(execution_cap_ms=_READ_EXECUTION_CAP_MS):
            reader = get_reader()
            try:
                span = reader.get(str(span_id), project_id=str(project_id))
            finally:
                reader.close()
    except TrajectoryHydrationUnavailable:
        raise
    except Exception as e:
        logger.warning("cluster_rca_ch_span_read_failed", error=str(e))
        raise ClusterReadUnavailable() from e
    if span:
        raise_if_content_unavailable([span], surface="cluster_rca")
    return _chspan_to_agent_dict(span) if span else None


def _hydrate_rca_rows(
    project_id: str, rows: list[dict[str, Any]], state: TrajectoryReadState
) -> list[dict[str, Any]]:
    """Hydrate any items_v1 rows in place and strip trajectory pointer columns.

    The items query runs on a raising executor: a failed query is
    ``TrajectoryHydrationUnavailable`` and a missing item is
    ``TrajectoryContentUnavailable``, which the agent's tool dispatch returns
    as a tool error. The agent never reads a preview as the span's content.
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_STATE_KEY,
        ENCODING_ITEMS_V1,
        TRAJECTORY_HYDRATION_COLUMNS,
        hydrate_span_dicts,
        raise_if_content_unavailable,
    )

    if any(r.get("payload_encoding") == ENCODING_ITEMS_V1 for r in rows):

        def _query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            res = _execute_read_raising(sql, params)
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
            state=state,
            surface="cluster_rca",
        )
        raise_if_content_unavailable(rows, surface="cluster_rca")
    for r in rows:
        for col in TRAJECTORY_HYDRATION_COLUMNS:
            r.pop(col, None)
        r.pop(CONTENT_STATE_KEY, None)
    return rows


def list_spans_in_traces(
    project_id: str,
    trace_ids: Iterable[str],
    *,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Paginated span list across a trace set. Returns (page, total_distinct).
    A failed page or count read raises ``ClusterReadUnavailable``."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TRAJECTORY_HYDRATION_COLUMNS,
        trajectory_read_state,
    )

    ids = _ids_list(trace_ids)
    if not ids:
        return [], 0
    read_state = trajectory_read_state()
    include_traj = read_state.projects_pointers
    query_cols = (
        _SPAN_COLS + TRAJECTORY_HYDRATION_COLUMNS if include_traj else _SPAN_COLS
    )
    stored_cols = (
        _SPAN_STORED_COLS + TRAJECTORY_HYDRATION_COLUMNS
        if include_traj
        else _SPAN_STORED_COLS
    )
    cols = ", ".join(query_cols)
    params = {"pid": str(project_id), "tids": ids, "limit": limit, "offset": offset}
    page = _rows_to_dicts(
        _required_read(
            f"SELECT {cols} FROM {_latest_spans(_RCA_SET_WHERE, stored_cols)} "
            f"WHERE is_deleted = 0 ORDER BY {_RCA_SPAN_ORDER} "
            "LIMIT 1 BY id LIMIT %(limit)s OFFSET %(offset)s",
            params,
        ),
        query_cols,
    )
    if include_traj:
        _hydrate_rca_rows(project_id, page, read_state)
    # The count needs only the key columns, not the payloads.
    total_rows = _required_read(
        f"SELECT uniqExact(id) FROM {_latest_spans(_RCA_SET_WHERE)} "
        "WHERE is_deleted = 0",
        params,
    )
    return page, (int(total_rows[0][0]) if total_rows else 0)


_RCA_TRACE_SCOPE_CTE = "WITH rca_traces AS (SELECT arrayJoin(%(tids)s) AS rca_trace_id)"
# trace_id is a String column; a bare predicate keeps its bloom index usable.
# The logical statements, and the relations they join, filter on the trace
# scope in an explicit PREWHERE rather than relying on the automatic move:
# the project's other spans are rejected on their filter columns, so their
# content, envelopes and hash arrays are read only in a granule that also
# holds a searched span. Both scopes are registered with the logical SQL's
# fragment allowlist.
_RCA_TRACE_SCOPE = trajectory_sql.scope_fragment(
    "trace_id IN (SELECT rca_trace_id FROM rca_traces)"
)
_RCA_PROJECT_SCOPE = "project_id = %(pid)s"
# The searched traces' live spans: the row source each side's relation is
# joined onto, once per side. ``*`` leaves out MATERIALIZED columns, so the
# one ``_SPAN_COLS`` reads (``trace_name``) is named.
_RCA_ROWS = "rca_rows"
_RCA_SCOPED_ROWS = (
    "(SELECT *, trace_name FROM spans "
    f"PREWHERE {_RCA_PROJECT_SCOPE} AND {_RCA_TRACE_SCOPE} "
    f"WHERE is_deleted = 0) AS {_RCA_ROWS}"
)
# The same scope on a joined row, qualified: the outer SELECT aliases
# trace_id (``_SPAN_COLS``).
_RCA_ROW_SCOPE = trajectory_sql.scope_fragment(
    f"{_RCA_ROWS}.project_id = %(pid)s AND {_RCA_ROWS}.is_deleted = 0 "
    f"AND {_RCA_ROWS}.trace_id IN (SELECT rca_trace_id FROM rca_traces)"
)
# The dev predicates, registered for the inline-scope guard.
_RCA_DEV_INPUT_PRED = trajectory_sql.predicate_fragment(
    "positionCaseInsensitive(input, %(q)s) > 0"
)
_RCA_DEV_OUTPUT_PRED = trajectory_sql.predicate_fragment(
    "positionCaseInsensitive(output, %(q)s) > 0"
)


def _rca_logical_text_preds(project_id: str) -> tuple[str, list[str]] | None:
    """The RCA text search over the logical input and output, as ``(joins,
    [input predicate, output predicate])`` over ``_RCA_SCOPED_ROWS``, or
    None to keep the dev predicate.

    None while NOT_READY and in a project the item gate found without
    items (its stored columns are the content). Otherwise each side's text
    is ``logical_text_join_sql``: an inline row's column, a compacted row's
    rebuilt text, so a match is exactly the match an inline row gives
    (envelope structure never matches, and a match across two items or an
    item and a gap is found). Each side's relation is joined once, so it
    is built once per statement; it reads only the searched trace set's
    spans, and a compacted row whose content is gone or not yet visible
    fails the statement (``logical_content_error``) rather than being
    skipped. The kill switch refuses (503).
    """
    if not trajectory_sql.require_logical_reads_for(project_id):
        return None
    joins, preds = [], []
    for side, join_alias in (
        (trajectory_sql.INPUT_SIDE, "lc_in"),
        (trajectory_sql.OUTPUT_SIDE, "lc_out"),
    ):
        join, text = trajectory_sql.logical_text_join_sql(
            side,
            project_sql=_RCA_PROJECT_SCOPE,
            alias=_RCA_ROWS,
            join_alias=join_alias,
            span_scope_sql=_RCA_TRACE_SCOPE,
            row_scope_sql=_RCA_ROW_SCOPE,
        )
        joins.append(join)
        preds.append(f"positionCaseInsensitive({text}, %(q)s) > 0")
    return "\n        ".join(joins), preds


def _execute_logical_read(
    query: str,
    params: dict,
    *,
    surface: str,
    count: bool = False,
    server_execution_cap_ms: int | None = _READ_EXECUTION_CAP_MS,
) -> list:
    """The read of a statement over logical content: any failure is a
    typed ``TrajectoryHydrationUnavailable`` (a tool error), never an empty
    result that reads as "no matches". A marker failure keeps its code, so
    content that is gone is not retryable and content not yet visible is.
    The query service raises a marker failure already typed (and reports
    it); that error is raised unchanged. One that arrives as a raw
    ClickHouse error is typed and reported here. A timeout or memory error
    is retryable. A *count* read raises a marker failure the same way; any
    other failure returns ``[]``, which the searches report as an unknown
    count next to the page they already read."""
    from tracer.services.clickhouse.v2 import trajectory_sql
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        TrajectoryHydrationUnavailable,
    )

    try:
        return _execute_read_raising(
            query, params, server_execution_cap_ms=server_execution_cap_ms
        )
    except (TrajectoryHydrationUnavailable, TrajectoryContentUnavailable):
        raise
    except Exception as e:
        typed = trajectory_sql.logical_content_error(e)
        if typed is not None:
            trajectory_sql.report_logical_content_failure(
                typed, params, surface=surface
            )
            raise typed from e
        logger.warning("cluster_rca_ch_logical_read_failed", error=str(e))
        if count:
            return []
        raise TrajectoryHydrationUnavailable("rca_logical_search_failed") from e


def _rca_dev_text_preds(include_traj: bool) -> tuple[str, str]:
    """The dev predicates over the stored ``input`` / ``output`` columns.

    While pointers are projected (READY or KILLED) these run only in a scope
    the item gate found without items, so the stored column is the content;
    each carries ``inline_scope_guard_sql`` so a compacted row the gate could
    not see fails the statement rather than match its preview (not yet
    visible, which is retryable, when it can be replica lag; unavailable
    otherwise). NOT_READY keeps the dev SQL byte for byte."""
    preds = (_RCA_DEV_INPUT_PRED, _RCA_DEV_OUTPUT_PRED)
    if not include_traj:
        return preds

    return (
        trajectory_sql.inline_scope_guard_sql(
            trajectory_sql.INPUT_SIDE, preds[0], project_sql=_RCA_PROJECT_SCOPE
        ),
        trajectory_sql.inline_scope_guard_sql(
            trajectory_sql.OUTPUT_SIDE, preds[1], project_sql=_RCA_PROJECT_SCOPE
        ),
    )


@overload
def _execute_guarded_read(
    query: str,
    params: dict,
    *,
    surface: str,
    none_on_error: Literal[False] = False,
    server_execution_cap_ms: int | None = _READ_EXECUTION_CAP_MS,
) -> list: ...


@overload
def _execute_guarded_read(
    query: str,
    params: dict,
    *,
    surface: str,
    none_on_error: Literal[True],
    server_execution_cap_ms: int | None = _READ_EXECUTION_CAP_MS,
) -> list | None: ...


def _execute_guarded_read(
    query: str,
    params: dict,
    *,
    surface: str,
    none_on_error: bool = False,
    server_execution_cap_ms: int | None = _READ_EXECUTION_CAP_MS,
) -> list | None:
    """The read of a statement whose dev predicates carry the inline-scope
    guard: a guard failure is a typed ``TrajectoryHydrationUnavailable`` (a
    tool error), never "no matches". The query service raises a guard
    failure already typed (and reports it); that error is raised unchanged.
    One that arrives as a raw ClickHouse error is typed and reported here.
    Any other failure keeps the dev read's behaviour (logged; ``None`` with
    *none_on_error*, else an empty result)."""
    from tracer.services.clickhouse.v2 import trajectory_sql
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        TrajectoryHydrationUnavailable,
    )

    try:
        return _execute_read_raising(
            query, params, server_execution_cap_ms=server_execution_cap_ms
        )
    except (TrajectoryHydrationUnavailable, TrajectoryContentUnavailable):
        raise
    except Exception as e:
        typed = trajectory_sql.logical_content_error(e)
        if typed is not None:
            trajectory_sql.report_logical_content_failure(
                typed, params, surface=surface
            )
            raise typed from e
        logger.warning("cluster_rca_ch_span_read_failed", error=str(e))
        return None if none_on_error else []


# The trace-set scope of the dev text search: the primary key and the
# trace_id bloom index prune on PREWHERE before any payload column is read.
_RCA_DEV_SEARCH_SCOPE = (
    "FROM spans "
    "PREWHERE project_id = %(pid)s AND is_deleted = 0 "
    "AND trace_id IN %(tids)s"
)
_RCA_NAME_STATUS_MATCH = (
    "positionCaseInsensitive(name, %(q)s) > 0 "
    "OR positionCaseInsensitive(ifNull(status_message, ''), %(q)s) > 0"
)


class _RcaTextSearch(NamedTuple):
    """How every RCA text search (spans, traces, sessions) reads in one read
    state: the statement prefix, the ``FROM ... WHERE`` clause that matches
    spans of the trace set, the ORDER BY of a span page, and the readers of
    the page and of its count."""

    cte: str
    match_from: str
    span_order: str
    read_page: Callable[[str, dict], list | None]
    read_count: Callable[[str, dict], list]


def _rca_text_search(
    project_id: str, include_traj: bool, *, surface: str = "cluster_rca_search"
) -> _RcaTextSearch:
    """The predicate and readers for the RCA text searches, chosen once per
    read state and used for the page, its count and the session search.

    NOT_READY keeps the dev statement byte for byte (``_SPAN_TEXT_MATCH_PRED``
    under the PREWHERE trace-set scope, ``_execute_read``: ``None`` for a
    failed page, ``[]`` for a failed count). While pointers are projected a
    scope that can hold compacted rows matches the logical input and output
    (``_rca_logical_text_preds``) and reads through ``_execute_logical_read``;
    a scope the item gate found without items keeps the stored columns under
    ``inline_scope_guard_sql`` and reads through ``_execute_guarded_read``.
    On both, a compacted row whose content is gone or not yet visible fails
    the statement (a typed error, the page and the count alike) instead of
    matching its preview.

    The searches are not version-resolved (unlike ``_latest_spans``): the
    text predicate stays in the scan, after ``is_deleted = 0`` in PREWHERE,
    so an older live version of a span can still match, an updated span's
    and a deleted span's (whose tombstone is a newer version) alike."""
    if not include_traj:
        return _RcaTextSearch(
            "",
            f"{_RCA_DEV_SEARCH_SCOPE} WHERE {_SPAN_TEXT_MATCH_PRED}",
            "trace_id, spans.start_time",
            lambda query, params: _execute_read(query, params, none_on_error=True),
            lambda query, params: _execute_read(
                query,
                params,
                server_execution_cap_ms=_SEARCH_COUNT_EXECUTION_CAP_MS,
            ),
        )
    logical = _rca_logical_text_preds(project_id)
    if logical is not None:
        joins, (in_pred, out_pred) = logical
        return _RcaTextSearch(
            f"{_RCA_TRACE_SCOPE_CTE} ",
            f"FROM {_RCA_SCOPED_ROWS} {joins} "
            f"WHERE ({in_pred} OR {out_pred} OR {_RCA_NAME_STATUS_MATCH})",
            # The column, not the toString() alias _SPAN_COLS projects.
            f"trace_id, {_RCA_ROWS}.start_time",
            lambda query, params: _execute_logical_read(query, params, surface=surface),
            lambda query, params: _execute_logical_read(
                query,
                params,
                surface=surface,
                count=True,
                server_execution_cap_ms=_SEARCH_COUNT_EXECUTION_CAP_MS,
            ),
        )
    input_pred, output_pred = _rca_dev_text_preds(include_traj)
    return _RcaTextSearch(
        "",
        f"{_RCA_DEV_SEARCH_SCOPE} "
        f"WHERE ({input_pred} OR {output_pred} OR {_RCA_NAME_STATUS_MATCH})",
        "trace_id, spans.start_time",
        lambda query, params: _execute_guarded_read(
            query, params, surface=surface, none_on_error=True
        ),
        lambda query, params: _execute_guarded_read(
            query,
            params,
            surface=surface,
            server_execution_cap_ms=_SEARCH_COUNT_EXECUTION_CAP_MS,
        ),
    )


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
    instead of zero. Content that cannot be read in full raises (see
    ``_rca_text_search``).
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TRAJECTORY_HYDRATION_COLUMNS,
        trajectory_read_state,
    )

    ids = _ids_list(trace_ids)
    if not ids or not query_text:
        return [], (0, 0)
    read_state = trajectory_read_state()
    include_traj = read_state.projects_pointers
    query_cols = (
        _SPAN_COLS + TRAJECTORY_HYDRATION_COLUMNS if include_traj else _SPAN_COLS
    )
    cols = ", ".join(query_cols)
    search = _rca_text_search(str(project_id), include_traj)
    count_params: dict[str, Any] = {
        "pid": str(project_id),
        "tids": ids,
        "q": query_text,
    }
    raw_rows = search.read_page(
        f"{search.cte}SELECT {cols} {search.match_from} "
        f"ORDER BY {search.span_order} LIMIT 1 BY id LIMIT %(limit)s",
        {**count_params, "limit": limit},
    )
    if raw_rows is None:
        return None, None
    if not raw_rows:
        return [], (0, 0)
    rows = _rows_to_dicts(raw_rows, query_cols)
    if include_traj:
        rows = _hydrate_rca_rows(project_id, rows, read_state)
    count_rows = search.read_count(
        f"{search.cte}SELECT uniqExact(id), uniqExact(trace_id) {search.match_from}",
        count_params,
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
    """span_count grouped by a whitelisted field, over each span's newest
    live version. Returns (buckets, total) or None if group_by isn't
    whitelisted."""
    if group_by not in _SPAN_AGG_FIELDS:
        return None
    ids = _ids_list(trace_ids)
    if not ids:
        return [], 0
    field, extra = _SPAN_AGG_FIELDS[group_by]
    extra_pred = f"AND {extra}" if extra else ""
    latest = _latest_spans(_RCA_SET_WHERE, (field,))
    query = f"""
        SELECT {field} AS k, count() AS c
        FROM (
            SELECT id, {field}
            FROM {latest}
            WHERE is_deleted = 0
              {extra_pred}
            LIMIT 1 BY id
        )
        GROUP BY k ORDER BY c DESC
    """
    rows = _required_read(query, {"pid": str(project_id), "tids": ids})
    buckets = [{"key": r[0] or "(none)", "count": r[1]} for r in rows]
    return buckets, sum(b["count"] for b in buckets)


def trace_roots(project_id: str, trace_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Per-trace representative (root) I/O + context, keyed by trace_id.

    The trace's I/O is its earliest span's I/O (argMin on start_time). Used
    for list(traces) snippets, read(session) member previews, etc. — a single
    batched query instead of N per-trace fetches.
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TRAJECTORY_SPAN_COLUMNS,
        trajectory_read_state,
    )

    ids = _ids_list(trace_ids)
    if not ids:
        return {}
    read_state = trajectory_read_state()
    root_cols = ("input", "output", "trace_name", "trace_session_id", "status")
    if not read_state.projects_pointers:
        latest = _latest_spans(_RCA_SET_WHERE, root_cols)
        query = f"""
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
                FROM {latest}
                WHERE is_deleted = 0
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        """
        rows = _required_read(query, {"pid": str(project_id), "tids": ids})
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
    latest = _latest_spans(_RCA_SET_WHERE, (*root_cols, *TRAJECTORY_SPAN_COLUMNS))
    query = f"""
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
                FROM {latest}
                WHERE is_deleted = 0
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        )
    """
    rows = _required_read(query, {"pid": str(project_id), "tids": ids})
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
    _hydrate_rca_rows(project_id, dicts, read_state)
    out: dict[str, dict[str, Any]] = {}
    for d in dicts:
        tid = d.pop("trace_id")
        out[tid] = d
    return out


# group_by token -> stored CH trace-level column for trace_count aggregation.
_TRACE_AGG_FIELDS: dict[str, str] = {
    "version": "project_version_id",
    "session_id": "trace_session_id",
}


def aggregate_trace_field(
    project_id: str, trace_ids: Iterable[str], group_by: str
) -> tuple[list[dict[str, Any]], int] | None:
    """trace_count grouped by a CH trace-level field (version / session_id).
    Resolves one value per trace (earliest non-null span) so each trace is
    counted once. Returns (buckets, total) or None if group_by isn't a CH
    trace field (caller falls back to PG/relational)."""
    column = _TRACE_AGG_FIELDS.get(group_by)
    if column is None:
        return None
    ids = _ids_list(trace_ids)
    if not ids:
        return [], 0
    latest = _latest_spans(_RCA_SET_WHERE, (column,))
    query = f"""
        SELECT k, count() AS c
        FROM (
            SELECT
                trace_id,
                if(
                    countIf({column} IS NOT NULL) = 0,
                    NULL,
                    toString(argMinIf({column}, (start_time, id), {column} IS NOT NULL))
                ) AS k
            FROM (
                SELECT trace_id, {column}, start_time, id
                FROM {latest}
                WHERE is_deleted = 0
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        )
        GROUP BY k ORDER BY c DESC
    """
    rows = _required_read(query, {"pid": str(project_id), "tids": ids})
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
    latest = _latest_spans(_RCA_SET_WHERE)
    query = f"""
        SELECT {bucket_fn}(first_start) AS b, count() AS c
        FROM (
            SELECT trace_id, min(start_time) AS first_start
            FROM (
                SELECT trace_id, start_time, id FROM {latest}
                WHERE is_deleted = 0
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        )
        GROUP BY b ORDER BY b
    """
    rows = _required_read(query, {"pid": str(project_id), "tids": ids})
    return [{"bucket_start": str(r[0]) if r[0] else None, "count": r[1]} for r in rows]


def search_trace_ids(
    project_id: str, trace_ids: Iterable[str], query_text: str, *, limit: int = 50
) -> tuple[list[str] | None, int | None]:
    """Distinct trace_ids whose any span matches input/output/name/
    status_message, plus exact distinct trace count.

    Returns ``(None, None)`` if the page read fails, or ``(matched, None)`` if
    only the capped count read fails. Content that cannot be read in full
    raises (see ``_rca_text_search``).
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        trajectory_read_state,
    )

    ids = _ids_list(trace_ids)
    if not ids or not query_text:
        return [], 0
    search = _rca_text_search(
        str(project_id), trajectory_read_state().projects_pointers
    )
    count_params: dict[str, Any] = {
        "pid": str(project_id),
        "tids": ids,
        "q": query_text,
    }
    raw_rows = search.read_page(
        f"{search.cte}SELECT DISTINCT toString(trace_id) {search.match_from} "
        "LIMIT %(limit)s",
        {**count_params, "limit": limit},
    )
    if raw_rows is None:
        return None, None
    if not raw_rows:
        return [], 0
    matched = [str(r[0]) for r in raw_rows]
    count_rows = search.read_count(
        f"{search.cte}SELECT uniqExact(trace_id) {search.match_from}",
        count_params,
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
    only the capped count read fails. Content that cannot be read in full
    raises (see ``_rca_text_search``).
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        trajectory_read_state,
    )

    ids = _ids_list(trace_ids)
    if not ids or not query_text:
        return [], (0, 0)
    search = _rca_text_search(
        str(project_id), trajectory_read_state().projects_pointers
    )
    matching_trace_ids = f"SELECT trace_id {search.match_from}"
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
    raw_rows = search.read_page(
        f"{search.cte}SELECT DISTINCT toString(trace_session_id) {base} "
        "LIMIT %(limit)s",
        {**count_params, "limit": limit},
    )
    if raw_rows is None:
        return None, None
    if not raw_rows:
        return [], (0, 0)
    sessions = [str(r[0]) for r in raw_rows if r[0]]
    count_sql = (
        f"{search.cte}SELECT uniqExact(trace_session_id), uniqExact(trace_id) {base}"
    )
    count_rows = search.read_count(count_sql, count_params)
    if not count_rows:
        return sessions, None
    return sessions, (int(count_rows[0][0]), int(count_rows[0][1]))


def distinct_sessions(project_id: str, trace_ids: Iterable[str]) -> list[str]:
    """Distinct trace_session_id values across a trace set (non-empty)."""
    ids = _ids_list(trace_ids)
    if not ids:
        return []
    latest = _latest_spans(_RCA_SET_WHERE, ("trace_session_id",))
    query = f"""
        SELECT DISTINCT toString(trace_session_id)
        FROM {latest}
        WHERE is_deleted = 0
          AND trace_session_id IS NOT NULL
          AND toString(trace_session_id) != ''
    """
    rows = _required_read(query, {"pid": str(project_id), "tids": ids})
    return [r[0] for r in rows if r[0]]


_ERROR_TRACE_BATCH = 2500


def _error_trace_ids(project_id: str, trace_ids: Iterable[str]) -> set[str]:
    """Return trace IDs in ``trace_ids`` that have any live ERROR span."""
    ids = _ids_list(trace_ids)
    if not ids:
        return set()
    latest = _latest_spans(_RCA_SET_WHERE, ("status",))
    query = f"""
        SELECT DISTINCT trace_id
        FROM (
            SELECT trace_id, status, id
            FROM {latest}
            WHERE is_deleted = 0
            LIMIT 1 BY id
        )
        WHERE status = 'ERROR'
    """
    errored: set[str] = set()
    for start in range(0, len(ids), _ERROR_TRACE_BATCH):
        chunk = ids[start : start + _ERROR_TRACE_BATCH]
        rows = _required_read(query, {"pid": str(project_id), "tids": chunk})
        errored.update(str(r[0]) for r in rows if r and r[0])
    return errored


def _apply_child_span_errors(
    project_id: str, out: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Mark traces whose error lives on a span without the session id."""
    unchecked = [tid for tid, info in out.items() if not info["has_error"]]
    if unchecked:
        for tid in _error_trace_ids(project_id, unchecked):
            if tid in out:
                out[tid]["has_error"] = True
    return out


def traces_in_session(project_id: str, session_id: str) -> dict[str, dict[str, Any]]:
    """Per-trace root info for all traces in one session (chronological via
    first_start). Powers read(session). Returns {trace_id: root-info}."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TRAJECTORY_SPAN_COLUMNS,
        trajectory_read_state,
    )

    if not session_id:
        return {}
    read_state = trajectory_read_state()
    # The session id can change between versions, so it is matched on the
    # newest live version, outside the dedup. The spans any version stamps
    # with the session only bound the dedup (the rows dev read): every
    # version of a span shares its id.
    session_where = (
        "WHERE project_id = %(pid)s AND id IN ("
        "SELECT id FROM spans WHERE project_id = %(pid)s "
        "AND toString(trace_session_id) = %(sid)s)"
    )
    root_cols = ("input", "output", "trace_name", "trace_session_id", "status")
    if not read_state.projects_pointers:
        latest = _latest_spans(session_where, root_cols)
        query = f"""
            SELECT
                trace_id,
                argMin(input, start_time)  AS input,
                argMin(output, start_time) AS output,
                any(trace_name)            AS trace_name,
                max(status = 'ERROR')      AS has_error,
                min(start_time)            AS first_start
            FROM (
                SELECT trace_id, input, output, trace_name, status, start_time, id
                FROM {latest}
                WHERE is_deleted = 0
                  AND toString(trace_session_id) = %(sid)s
                LIMIT 1 BY id
            )
            GROUP BY trace_id
            ORDER BY first_start
        """
        rows = _required_read(query, {"pid": str(project_id), "sid": str(session_id)})
        out = {
            str(r[0]): {
                "input": r[1],
                "output": r[2],
                "trace_name": r[3],
                "has_error": bool(r[4]),
                "first_start": str(r[5]) if r[5] else None,
            }
            for r in rows
        }
        return _apply_child_span_errors(project_id, out)

    latest = _latest_spans(session_where, (*root_cols, *TRAJECTORY_SPAN_COLUMNS))
    query = f"""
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
                FROM {latest}
                WHERE is_deleted = 0
                  AND toString(trace_session_id) = %(sid)s
                LIMIT 1 BY id
            )
            GROUP BY trace_id
        )
        ORDER BY first_start
    """
    rows = _required_read(query, {"pid": str(project_id), "sid": str(session_id)})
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
    _hydrate_rca_rows(project_id, dicts, read_state)
    rows_out: dict[str, dict[str, Any]] = {}
    for d in dicts:
        tid = d.pop("trace_id")
        rows_out[tid] = d
    return _apply_child_span_errors(project_id, rows_out)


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
    # status is matched on the newest version: filtered before the dedup, a
    # span that was ERROR and was then fixed would still count.
    latest = _latest_spans(_RCA_SET_WHERE, ("status", "status_message"))
    query = f"""
        SELECT status_message AS k, count() AS c
        FROM (
            SELECT id, status_message
            FROM {latest}
            WHERE is_deleted = 0
              AND status = 'ERROR'
              AND notEmpty(ifNull(status_message, ''))
            LIMIT 1 BY id
        )
        GROUP BY k ORDER BY c DESC
    """
    rows = _required_read(query, {"pid": str(project_id), "tids": ids})
    total = len(rows)
    page = rows[offset : offset + limit]
    return [{"key": r[0], "count": r[1]} for r in page], total
