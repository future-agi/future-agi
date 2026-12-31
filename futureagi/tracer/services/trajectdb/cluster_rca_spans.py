"""Span reads of the cluster root cause agent: one trace, or the traces of a
cluster.

A cluster can hold thousands of traces, and TrajectDB answers a list of trace ids
quickly only from narrow columns. So a read first finds the spans by those
(``index``) and then loads the rest of the few it returns (``load``). Only the
text searches read every span of the set, 32 traces at a time.

A failed read raises ``ClusterReadUnavailable``, whose text the agent is shown;
an empty answer means the cluster has none. The searches report a failure as
None instead (see each).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from functools import wraps
from typing import Any, ParamSpec, TypeVar

import structlog

from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.span_reader import (
    LEAN_FIELDS,
    LIVE_SQL,
    SpanReadScope,
    TrajectDbSpanReader,
    batches,
    decode_rows,
    get_reader,
    select_sql,
)

logger = structlog.get_logger(__name__)

_READ_TIMEOUT_MS = 10_000
_SEARCH_TRACES = 32
_SEARCH_MAX_TRACE_BATCHES = 512
_SEARCH_MAX_SPANS = 100_000
_MAX_PAGE_OFFSET = 100_000
_MAX_PAGE_SIZE = 1_000
_MAX_GROUP_BUCKETS = 10_000

_P = ParamSpec("_P")
_R = TypeVar("_R")
Row = dict[str, Any]


class ClusterReadUnavailable(RuntimeError):
    """The spans of the cluster could not be read. The agent sees this text."""

    def __init__(self) -> None:
        super().__init__(
            "TrajectDB could not complete this read. Retry it, or narrow the filter."
        )


def _required(read: Callable[_P, _R]) -> Callable[_P, _R]:
    @wraps(read)
    def run(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return read(*args, **kwargs)
        except Exception as exc:
            logger.warning(
                "cluster_rca_span_read_failed",
                read=read.__name__,
                error_class=type(exc).__name__,
            )
            raise ClusterReadUnavailable() from exc

    return run


def _open(project_id: str) -> tuple[TrajectDbSpanReader, SpanReadScope]:
    return (
        get_reader(ReadDeadline.start(_READ_TIMEOUT_MS)),
        SpanReadScope.of(project_id=str(project_id)),
    )


def _ids(values: Iterable[Any]) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values if value))


def _agent_span(span: Row) -> Row:
    """A span as the agent reads it."""
    return {
        "span_id": span["id"],
        **{
            name: span[name]
            for name in (
                "trace_id",
                "parent_span_id",
                "name",
                "observation_type",
                "operation_name",
                "status",
                "status_message",
                "latency_ms",
            )
        },
        "start_time": str(span["start_time"]) if span["start_time"] else None,
        "end_time": str(span["end_time"]) if span["end_time"] else None,
        **{
            name: span[name]
            for name in (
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
        },
    }


def _agent_spans(
    reader: TrajectDbSpanReader, scope: SpanReadScope, identities: list[Row]
) -> list[Row]:
    """The spans of ``identities``, in their order, with edited tags in place of
    the ingested ones. One that is gone is left out."""
    found = {
        (row["trace_id"], row["id"]): row
        for row in reader.with_saved_tags(reader.load(scope, identities, LEAN_FIELDS))
    }
    keys = [(row["trace_id"], row["id"]) for row in identities]
    return [_agent_span(found[key]) for key in keys if key in found]


def _in_order(row: Row) -> tuple[Any, ...]:
    return row["trace_id"], row["start_time"], row["id"]


def _page_bounds(limit: int, offset: int) -> tuple[int, int]:
    """Keep page statements bounded even when a caller bypasses the agent."""
    return min(max(0, int(limit)), _MAX_PAGE_SIZE), min(
        max(0, int(offset)), _MAX_PAGE_OFFSET
    )


def _trace_predicates(
    scope: SpanReadScope, ids: list[str], params: dict[str, Any]
) -> list[str]:
    params["trace_ids"] = ids
    return [*scope.where(params), "trace_id IN {trace_ids:Array(String)}", LIVE_SQL]


def _count_query(reader: TrajectDbSpanReader, predicates: list[str], params: dict) -> int:
    row = reader.query(
        f"SELECT count() FROM spans WHERE {' AND '.join(predicates)}", params
    )
    return int(row[0][0]) if row else 0


# -- one trace or span -------------------------------------------------------------------


@_required
def spans_for_trace(project_id: str, trace_id: str) -> list[Row]:
    """Every span of a trace, in the order they began."""
    if not trace_id:
        return []
    reader, scope = _open(project_id)
    rows = reader.by_traces(scope, [trace_id], LEAN_FIELDS)
    return [_agent_span(row) for row in reader.with_saved_tags(rows)]


@_required
def read_span(project_id: str, span_id: str) -> Row | None:
    """One span by its id, or None."""
    if not span_id:
        return None
    reader, scope = _open(project_id)
    found = reader.index(scope, "span_id", [str(span_id)], fields=["version_ns"])
    if not found:
        return None
    newest = max(found, key=lambda row: (row["version_ns"] or 0, row["trace_id"]))
    return next(iter(_agent_spans(reader, scope, [newest])), None)


# -- the traces of a cluster ------------------------------------------------------------------


@_required
def list_spans_in_traces(
    project_id: str, trace_ids: Iterable[str], *, limit: int = 20, offset: int = 0
) -> tuple[list[Row], int]:
    """``(a page of the spans by trace and start, how many there are)``."""
    ids = _ids(trace_ids)
    if not ids:
        return [], 0
    limit, offset = _page_bounds(limit, offset)
    reader, scope = _open(project_id)
    params: dict[str, Any] = {
        "page_limit": limit,
        "page_offset": offset,
    }
    predicates = _trace_predicates(scope, ids, params)
    # Only identities are returned by this statement. Content is loaded for the
    # page below, so a million-span cluster never enters Python memory.
    identities = reader.rows(
        ["project_id", "trace_id", "id", "start_time"],
        predicates[:-1],
        params,
        tail=(
            "ORDER BY trace_id ASC, start_time ASC, id ASC "
            "LIMIT {page_limit:UInt64} OFFSET {page_offset:UInt64}"
        ),
    )
    params = {"trace_ids": ids}
    predicates = _trace_predicates(scope, ids, params)
    total = _count_query(reader, predicates, params)
    return _agent_spans(reader, scope, identities), total


# What a group is called -> the column, and the spans that count.
_SPAN_GROUPS: dict[str, tuple[str, str | None]] = {
    "span_tool_name": ("name", "tool"),
    "span_status": ("status", None),
    "span_type": ("observation_type", None),
}
_TRACE_GROUPS = {"version": "project_version_id", "session_id": "trace_session_id"}


def _buckets(counts: Counter[Any]) -> list[Row]:
    ordered = sorted(counts.items(), key=lambda item: (-item[1], str(item[0] or "")))
    return [{"key": key or "(none)", "count": count} for key, count in ordered]


@_required
def aggregate_span_field(
    project_id: str, trace_ids: Iterable[str], group_by: str
) -> tuple[list[Row], int] | None:
    """``(the spans of each group, how many in all)``; None for a group this
    module does not know."""
    if group_by not in _SPAN_GROUPS:
        return None
    ids = _ids(trace_ids)
    if not ids:
        return [], 0
    column, only = _SPAN_GROUPS[group_by]
    reader, scope = _open(project_id)
    params: dict[str, Any] = {"bucket_limit": _MAX_GROUP_BUCKETS}
    predicates = _trace_predicates(scope, ids, params)
    if only is not None:
        params["only"] = only
        predicates.append("observation_type = {only:String}")
    grouped = reader.query(
        f"SELECT {column} AS bucket, count() AS n FROM spans "
        f"WHERE {' AND '.join(predicates)} "
        f"GROUP BY {column} ORDER BY n DESC, {column} ASC "
        "LIMIT {bucket_limit:UInt64}",
        params,
    )
    buckets = [
        {"key": row[0] or "(none)", "count": int(row[1])} for row in grouped
    ]
    return buckets, _count_query(reader, predicates, params)


@_required
def aggregate_trace_field(
    project_id: str, trace_ids: Iterable[str], group_by: str
) -> tuple[list[Row], int] | None:
    """``(the traces of each group, how many were asked about)``. A trace counts
    under the value of its earliest span that has one. None for a group that is
    not a column of the spans."""
    column = _TRACE_GROUPS.get(group_by)
    if column is None:
        return None
    ids = _ids(trace_ids)
    if not ids:
        return [], 0
    reader, scope = _open(project_id)
    params: dict[str, Any] = {"trace_limit": _SEARCH_MAX_SPANS}
    predicates = _trace_predicates(scope, ids, params)
    values: dict[str, Any] = {
        str(row[0]): row[1] or None
        for row in reader.query(
            f"SELECT trace_id, argMin({column}, tuple(start_time, id)) AS value "
            f"FROM spans WHERE {' AND '.join(predicates)} GROUP BY trace_id "
            "ORDER BY trace_id ASC LIMIT {trace_limit:UInt64}",
            params,
        )
    }
    if group_by == "session_id":
        kept = reader.resolve_session_ids_to_canonical(
            value for value in values.values() if value
        )
        values = {trace: kept.get(value, value) for trace, value in values.items()}
    return _buckets(Counter(values.values())), len(ids)


def _trace_infos(
    reader: TrajectDbSpanReader, scope: SpanReadScope, spans: list[Row]
) -> dict[str, Row]:
    """What stands for each trace of ``spans``: the input and output of its
    earliest span, its name and session, and whether a span failed. In the order
    the traces began."""
    first: dict[str, Row] = {}
    infos: dict[str, Row] = {}
    for row in sorted(spans, key=lambda row: (row["start_time"], row["id"])):
        info = infos.setdefault(
            row["trace_id"],
            {
                "input": None,
                "output": None,
                "trace_name": "",
                "trace_session_id": None,
                "has_error": False,
                "first_start": str(row["start_time"]) if row["start_time"] else None,
            },
        )
        first.setdefault(row["trace_id"], row)
        info["trace_name"] = info["trace_name"] or row["trace_name"]
        info["trace_session_id"] = info["trace_session_id"] or row["trace_session_id"]
        info["has_error"] = info["has_error"] or row["status"] == "ERROR"
    for row in reader.load(scope, list(first.values()), ["input", "output"]):
        infos[row["trace_id"]] |= {"input": row["input"], "output": row["output"]}
    return infos


_INFO_FIELDS = ("status", "trace_name", "trace_session_id")


@_required
def trace_roots(project_id: str, trace_ids: Iterable[str]) -> dict[str, Row]:
    """``{trace: {input, output, trace_name, trace_session_id, has_error,
    first_start}}``."""
    ids = _ids(trace_ids)
    if not ids:
        return {}
    reader, scope = _open(project_id)
    return _trace_infos(
        reader, scope, reader.index(scope, "trace_id", ids, fields=_INFO_FIELDS)
    )


@_required
def traces_in_session(project_id: str, session_id: str) -> dict[str, Row]:
    """The same for the traces of a session, by the session's own spans. An error
    counts on any span: a child often does not name the session."""
    if not session_id:
        return {}
    reader, scope = _open(project_id)
    _, aliases = reader.resolve_ids("trace_session_id_remap", [session_id])
    infos = _trace_infos(
        reader,
        scope,
        reader.index(scope, "trace_session_id", sorted(aliases), fields=_INFO_FIELDS),
    )
    unsure = [trace for trace, info in infos.items() if not info["has_error"]]
    for row in reader.index(
        scope,
        "trace_id",
        unsure,
        where=["status = {failed:String}"],
        params={"failed": "ERROR"},
    ):
        infos[row["trace_id"]]["has_error"] = True
    for info in infos.values():
        del info["trace_session_id"]
    return infos


_BUCKET_STARTS: dict[str, dict[str, int]] = {
    "minute": {"second": 0, "microsecond": 0},
    "hour": {"minute": 0, "second": 0, "microsecond": 0},
    "day": {"hour": 0, "minute": 0, "second": 0, "microsecond": 0},
}


@_required
def timeline_trace_counts(
    project_id: str, trace_ids: Iterable[str], bucket: str = "hour"
) -> list[Row]:
    """How many of the traces began in each minute, hour or day (UTC)."""
    ids = _ids(trace_ids)
    if bucket not in _BUCKET_STARTS or not ids:
        return []
    reader, scope = _open(project_id)
    began: dict[str, Any] = {}
    for row in reader.index(scope, "trace_id", ids):
        start = began.get(row["trace_id"])
        if start is None or row["start_time"] < start:
            began[row["trace_id"]] = row["start_time"]
    counts = Counter(at.replace(**_BUCKET_STARTS[bucket]) for at in began.values())
    return [{"bucket_start": str(at), "count": counts[at]} for at in sorted(counts)]


@_required
def distinct_sessions(project_id: str, trace_ids: Iterable[str]) -> list[str]:
    """The sessions of the traces, a merged one once."""
    ids = _ids(trace_ids)
    if not ids:
        return []
    reader, scope = _open(project_id)
    spans = reader.index(scope, "trace_id", ids, fields=["trace_session_id"])
    raw = {row["trace_session_id"] for row in spans if row["trace_session_id"]}
    return sorted(set(reader.resolve_session_ids_to_canonical(raw).values()))


@_required
def error_messages_in_traces(
    project_id: str, trace_ids: Iterable[str], *, limit: int = 20, offset: int = 0
) -> tuple[list[Row], int]:
    """``(a page of the messages of failed spans with their counts, how many
    different ones there are)``."""
    ids = _ids(trace_ids)
    if not ids:
        return [], 0
    limit, offset = _page_bounds(limit, offset)
    reader, scope = _open(project_id)
    params: dict[str, Any] = {
        "failed": "ERROR",
        "page_limit": limit,
    }
    predicates = _trace_predicates(scope, ids, params)
    predicates.extend(["status = {failed:String}", "status_message != ''"])
    grouped = reader.query(
        "SELECT status_message AS bucket, count() AS n FROM spans "
        f"WHERE {' AND '.join(predicates)} GROUP BY status_message "
        "ORDER BY n DESC, status_message ASC "
        "LIMIT {page_limit:UInt64} OFFSET {bucket_offset:UInt64}",
        {**params, "bucket_offset": offset},
    )
    rows = [{"key": row[0], "count": int(row[1])} for row in grouped]
    total_rows = reader.query(
        "SELECT uniqExact(status_message) FROM spans "
        f"WHERE {' AND '.join(predicates)}",
        params,
    )
    return rows, int(total_rows[0][0]) if total_rows else 0


# -- text search ---------------------------------------------------------------------------

# In the SELECT, not the WHERE: a text test there makes TrajectDB leave the trace
# index and read the project (1.5 s where 35 ms do).
_FOUND = " OR ".join(
    f"positionCaseInsensitiveUTF8(ifNull({column}, ''), {{needle:String}}) > 0"
    for column in ("name", "status_message", "input", "output")
)


def _matching(
    reader: TrajectDbSpanReader, scope: SpanReadScope, ids: list[str], query: str
) -> Iterator[list[Row]]:
    """The spans whose name, message, input or output holds ``query``, whatever
    the case, for one group of traces after the other in order of their id."""
    fields = ("project_id", "trace_id", "id", "start_time")
    for group in batches(sorted(ids), _SEARCH_TRACES):
        params: dict[str, Any] = {"needle": query}
        where = " AND ".join([*scope.where(params), LIVE_SQL])
        branches = []
        for number, trace_id in enumerate(group):
            params[f"trace_{number}"] = trace_id
            branches.append(
                f"SELECT {select_sql(fields)}, ({_FOUND}) AS found FROM spans "  # noqa: S608
                f"WHERE trace_id = {{trace_{number}:String}} AND {where}"
            )
        rows = [
            row[:-1]
            for row in reader.query(" UNION ALL ".join(branches), params)
            if row[-1]
        ]
        yield sorted(decode_rows(fields, rows), key=_in_order)


def _search(
    project_id: str,
    ids: list[str],
    query: str,
    enough: Callable[[list[Row]], bool],
    minimum: int = 1,
) -> tuple[TrajectDbSpanReader, SpanReadScope, list[Row] | None, bool, bool]:
    """``(reader, scope, the matches, whether those are all)``. The matches are
    None when the read failed before there were ``enough`` for the page. The
    final flag is true when the hard scan budget, rather than a page stop, was
    reached."""
    reader, scope = _open(project_id)
    found: list[Row] = []
    batches_seen = 0
    spans_seen = 0
    try:
        for rows in _matching(reader, scope, ids, query):
            batches_seen += 1
            spans_seen += len(rows)
            if batches_seen > _SEARCH_MAX_TRACE_BATCHES or spans_seen > _SEARCH_MAX_SPANS:
                logger.warning(
                    "cluster_rca_search_scan_budget_exhausted",
                    batches=batches_seen,
                    spans=spans_seen,
                )
                return (
                    reader,
                    scope,
                    found if enough(found) or len(found) >= minimum else None,
                    False,
                    True,
                )
            found.extend(rows)
            # A page only needs one look-ahead row. This avoids issuing further
            # trace-batch statements while retaining the existing page contract.
            if enough(found):
                return reader, scope, found, False, False
    except Exception as exc:  # noqa: BLE001 - told apart by the caller
        logger.warning(
            "cluster_rca_search_incomplete",
            error_class=type(exc).__name__,
            matches=len(found),
        )
        return (
            reader,
            scope,
            found if enough(found) or len(found) >= minimum else None,
            False,
            True,
        )
    return reader, scope, found, True, False


def _matching_counts(
    reader: TrajectDbSpanReader, scope: SpanReadScope, ids: list[str], query: str
) -> tuple[int, int] | None:
    """Count matches in TrajectDB without materializing matching spans."""
    total = traces = 0
    for group_number, group in enumerate(batches(sorted(ids), _SEARCH_TRACES), 1):
        if group_number > _SEARCH_MAX_TRACE_BATCHES:
            return None
        params: dict[str, Any] = {"needle": query}
        where = " AND ".join([*scope.where(params), LIVE_SQL])
        branches = []
        for number, trace_id in enumerate(group):
            params[f"trace_{number}"] = trace_id
            branches.append(
                "SELECT trace_id FROM spans "
                f"WHERE trace_id = {{trace_{number}:String}} AND {where} "
                f"AND ({_FOUND})"
            )
        rows = reader.query(
            "SELECT count(), uniqExact(trace_id) FROM ("
            + " UNION ALL ".join(branches)
            + ")",
            params,
        )
        if not rows:
            continue
        total += int(rows[0][0])
        traces += int(rows[0][1])
    return total, traces


def _matching_session_counts(
    reader: TrajectDbSpanReader, scope: SpanReadScope, ids: list[str], query: str
) -> tuple[list[str], int] | None:
    """Return ordered canonical sessions and named matching traces."""
    named: list[tuple[str, str]] = []
    for group_number, group in enumerate(batches(sorted(ids), _SEARCH_TRACES), 1):
        if group_number > _SEARCH_MAX_TRACE_BATCHES:
            return None
        params: dict[str, Any] = {"needle": query}
        where = " AND ".join([*scope.where(params), LIVE_SQL])
        branches = []
        for number, trace_id in enumerate(group):
            params[f"trace_{number}"] = trace_id
            branches.append(
                "SELECT trace_id, trace_session_id, start_time FROM spans "
                f"WHERE trace_id = {{trace_{number}:String}} AND {where} "
                f"AND ifNull(trace_session_id, '') != '' AND ({_FOUND})"
            )
        rows = reader.query(
            "SELECT trace_id, trace_session_id, min(start_time) AS first_start "
            "FROM (" + " UNION ALL ".join(branches) + ") "
            "GROUP BY trace_id, trace_session_id ORDER BY first_start, trace_id",
            params,
        )
        named.extend((str(row[0]), str(row[1])) for row in rows)
    if not named:
        return [], 0
    kept = reader.resolve_session_ids_to_canonical(session for _, session in named)
    sessions = _ids(kept.get(session, session) for _, session in named)
    return sessions, len({trace for trace, _ in named})


def search_spans_in_traces(
    project_id: str, trace_ids: Iterable[str], query_text: str, *, limit: int = 20
) -> tuple[list[Row] | None, tuple[int, int] | None]:
    """``(the first matching spans, (matching spans, their traces))``.

    ``(None, None)`` when the page could not be read. ``(page, None)`` when it
    could, but not every trace was searched, so the numbers are not known.
    """
    ids = _ids(trace_ids)
    if not ids or not query_text:
        return [], (0, 0)
    reader, scope, found, whole, budget_exhausted = _search(
        project_id,
        ids,
        query_text,
        lambda rows: len(rows) >= limit + 1,
        limit,
    )
    if found is None:
        return None, None
    counts = None
    if not whole and not budget_exhausted:
        try:
            counts = _matching_counts(reader, scope, ids, query_text)
        except Exception as exc:  # noqa: BLE001 - count is an optimization
            logger.warning("cluster_rca_search_count_failed", error_class=type(exc).__name__)
    if not whole:
        # The time is used up; the page itself still has to be read.
        reader, scope = _open(project_id)
    try:
        page = _agent_spans(reader, scope, found[:limit])
    except Exception as exc:  # noqa: BLE001 - see the docstring
        logger.warning("cluster_rca_search_failed", error_class=type(exc).__name__)
        return None, None
    if counts is None and whole:
        counts = (len(found), len({row["trace_id"] for row in found}))
    return page, counts


def search_trace_ids(
    project_id: str, trace_ids: Iterable[str], query_text: str, *, limit: int = 50
) -> tuple[list[str] | None, int | None]:
    """``(the first traces with a matching span, how many there are)``, with None
    as in ``search_spans_in_traces``."""
    ids = _ids(trace_ids)
    if not ids or not query_text:
        return [], 0
    reader, scope, found, whole, budget_exhausted = _search(
        project_id,
        ids,
        query_text,
        lambda rows: len({row["trace_id"] for row in rows}) >= limit + 1,
        limit,
    )
    if found is None:
        return None, None
    matched = _ids(row["trace_id"] for row in found)
    if not whole and not budget_exhausted:
        try:
            counts = _matching_counts(reader, scope, ids, query_text)
            return matched[:limit], counts[1]
        except Exception as exc:  # noqa: BLE001 - count is an optimization
            logger.warning("cluster_rca_search_count_failed", error_class=type(exc).__name__)
    return matched[:limit], len(matched) if whole else None


def search_sessions_in_traces(
    project_id: str, trace_ids: Iterable[str], query_text: str, *, limit: int = 20
) -> tuple[list[str] | None, tuple[int, int] | None]:
    """``(the sessions of the traces with a matching span, (sessions, those of the
    traces that have one))``, with None as in ``search_spans_in_traces``. The span
    that matches need not name the session itself."""
    ids = _ids(trace_ids)
    if not ids or not query_text:
        return [], (0, 0)
    reader, scope, found, whole, budget_exhausted = _search(
        project_id, ids, query_text, bool
    )
    if found is None:
        return None, None
    if not found:
        return [], (0, 0)
    if not whole and not budget_exhausted:
        try:
            sessions, matched_traces = _matching_session_counts(
                reader, scope, ids, query_text
            )
            return sessions[:limit], (len(sessions), matched_traces)
        except Exception as exc:  # noqa: BLE001 - count is an optimization
            logger.warning("cluster_rca_search_count_failed", error_class=type(exc).__name__)
    if not whole:
        reader, scope = _open(project_id)
    try:
        spans = reader.index(
            scope,
            "trace_id",
            _ids(row["trace_id"] for row in found),
            fields=["trace_session_id"],
        )
        named = [row for row in spans if row["trace_session_id"]]
        kept = reader.resolve_session_ids_to_canonical(
            row["trace_session_id"] for row in named
        )
    except Exception as exc:  # noqa: BLE001 - see search_spans_in_traces
        logger.warning("cluster_rca_search_failed", error_class=type(exc).__name__)
        return None, None
    sessions = _ids(
        kept[row["trace_session_id"]] for row in sorted(named, key=_in_order)
    )
    counts = (len(sessions), len({row["trace_id"] for row in named}))
    return sessions[:limit], counts if whole else None


__all__ = [
    "ClusterReadUnavailable",
    "aggregate_span_field",
    "aggregate_trace_field",
    "distinct_sessions",
    "error_messages_in_traces",
    "list_spans_in_traces",
    "read_span",
    "search_sessions_in_traces",
    "search_spans_in_traces",
    "search_trace_ids",
    "spans_for_trace",
    "timeline_trace_counts",
    "trace_roots",
    "traces_in_session",
]
