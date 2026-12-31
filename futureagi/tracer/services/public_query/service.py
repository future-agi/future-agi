"""Execute public runs, traces and threads reads and shape the stable responses.

Every page is ordered by the requested column, then by a span's start, trace and
id (a thread's id), so the order is total and a page ends at the last row's
complete position. The continuation token is the shared signed list cursor
(``tracer.services.read_deadlines.list_cursor``): it freezes the request window,
carries that position and is bound to the caller's organization, workspace,
principal, API key, project, filter and order. ``select`` is not part of it.

A request has one deadline for all its statements. When it runs out the read
raises ``ReadDeadlineExceeded``, which the views answer with 503: a page is never
silently short.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from django.conf import settings

from tracer.services.public_query.builder import (
    PublicObserveQueryBuilder,
    group_text,
)
from tracer.services.public_query.expression import Comparison
from tracer.services.public_query.fields import (
    RUNS,
    THREADS,
    TRACES,
    OrderSpec,
    parse_order,
    parse_select,
)
from tracer.services.public_query.translator import (
    compile_public_comparisons,
    compile_public_filter,
    end_user_leaf,
    environment_leaf,
)
from tracer.services.read_deadlines.list_cursor import (
    ListCursorError,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.end_user_dict_reader import resolve_user_ids
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import (
    ROOT_SQL,
    USER_REMAP,
    SpanReadScope,
    TrajectDbSpanReader,
    from_ns,
    get_reader,
)
from tracer.services.trajectdb.writers.tags import (
    ENTITY_TRACE,
    build_saved_tags_query,
    parse_tags,
    saved_tags_from_rows,
    tag_names,
)
from tracer.utils.media_offload import ResolveBudget, resolve_media

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
CURSOR_RESOURCE = {
    RUNS: "public_runs",
    TRACES: "public_traces",
    THREADS: "public_threads",
}
_SPAN_KEYSET_LENGTH = 4
_THREAD_KEYSET_LENGTH = 2


def _timeout_ms() -> int:
    return int(cast(Any, settings).INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS)


def _execute(
    query: str,
    params: dict[str, Any],
    deadline: ReadDeadline | None = None,
    *,
    max_result_rows: int | None = None,
) -> list[dict[str, Any]]:
    """The rows of one statement by column, within ``deadline`` and the wall of
    one read. More than ``max_result_rows`` rows is a ``ValueError``: the server
    has no such limit, so a statement brings its own LIMIT."""
    if not query:
        return []
    rows = (
        TrajectDbQueryService()
        .execute(query, params, deadline=deadline, timeout_ms=_timeout_ms())
        .as_dicts()
    )
    if max_result_rows is not None and len(rows) > max_result_rows:
        raise ValueError("the read returned more rows than its caller allows")
    return rows


def _open_reader() -> TrajectDbSpanReader:
    return get_reader(ReadDeadline.start(_timeout_ms()))


def _builder(
    reader: TrajectDbSpanReader, project: Any, filters: list[dict] | None = None
) -> PublicObserveQueryBuilder:
    def end_user_ids(user_id: str) -> list[str]:
        """Every id that spans of this sender's user carry."""
        rows = reader.query(
            "SELECT DISTINCT end_user_id FROM curated_end_users "
            "WHERE project_id = {project_id:String} AND user_id = {user_id:String} "
            "AND is_deleted = 0",
            {"project_id": str(project.id), "user_id": user_id},
        )
        _, aliases = reader.resolve_ids(USER_REMAP, [row[0] for row in rows])
        return sorted(aliases)

    return PublicObserveQueryBuilder(
        project_id=str(project.id), filters=filters, end_user_ids=end_user_ids
    )


@dataclass(frozen=True)
class PublicPage:
    data: list[dict[str, Any]]
    next_cursor: str | None
    has_more: bool


# ---------------------------------------------------------------------------
# value shaping
# ---------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return str(value.astimezone(UTC).isoformat().replace("+00:00", "Z"))
    return str(value)


def _blank_none(value: Any) -> Any:
    return None if value in (None, "") else value


def _json_or_text(value: Any) -> Any:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _tags(value: Any) -> list[Any]:
    parsed = _json_or_text(value)
    if isinstance(parsed, list):
        return parsed
    return []


def _number(value: Any, cast: type) -> Any:
    if value is None:
        return None
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


# The span fields behind each public field of a run or trace.
_PAYLOAD_FIELDS = (
    "id",
    "trace_id",
    "parent_span_id",
    "trace_session_id",
    "project_id",
    "name",
    "observation_type",
    "status",
    "status_message",
    "start_time",
    "end_time",
    "latency_ms",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "tags",
)
_CONTENT_FIELDS = {
    "inputs": ("input",),
    "outputs": ("output",),
    "attributes": ("attrs_string", "attrs_number", "attrs_bool"),
}


def _span_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    status = row["status"]
    return {
        "id": row["id"],
        "trace_id": row["trace_id"],
        "parent_run_id": _blank_none(row["parent_span_id"]),
        "session_id": row["trace_session_id"],
        "project_id": row["project_id"],
        "name": row["name"],
        "run_type": row["observation_type"],
        "status": status or None,
        "status_message": _blank_none(row["status_message"]),
        "error": status == "ERROR",
        "start_time": _iso(row["start_time"]),
        "end_time": _iso(row["end_time"]),
        "latency_ms": row["latency_ms"],
        "model": _blank_none(row["model"]),
        "provider": _blank_none(row["provider"]),
        "prompt_tokens": row["prompt_tokens"],
        "completion_tokens": row["completion_tokens"],
        "total_tokens": row["total_tokens"],
        # A span whose price is unknown is stored, and shown, as 0.
        "cost": 0.0 if row["cost"] is None else row["cost"],
        "tags": _tags(row["tags"]),
    }


def _content(row: Mapping[str, Any], fields) -> dict[str, Any]:
    content: dict[str, Any] = {}
    if "attributes" in fields:
        content["attributes"] = {
            **row["attrs_string"],
            **row["attrs_number"],
            **{key: bool(value) for key, value in row["attrs_bool"].items()},
        }
    if "inputs" in fields:
        content["inputs"] = _json_or_text(row["input"])
    if "outputs" in fields:
        content["outputs"] = _json_or_text(row["output"])
    return content


def _run_record(row: Mapping[str, Any], fields) -> dict:
    payload = {**_span_payload(row), **_content(row, fields)}
    return {name: payload.get(name) for name in fields}


def _trace_record(row: Mapping[str, Any], tags: list[str] | None, fields) -> dict:
    payload = {**_span_payload(row), **_content(row, fields)}
    payload["root_run_id"] = payload["id"]
    payload["id"] = payload.pop("trace_id")
    if tags is not None:
        payload["tags"] = tags
    return {name: payload.get(name) for name in fields}


_MEDIA_FIELDS = ("inputs", "outputs", "attributes")


def _resolve_media_fields(records, project, budget=None):
    """Records (one dict or a page of them) with offloaded media tokens in
    inputs, outputs and attributes replaced by data URIs, scoped to
    ``project``. One record keeps its own size budget; a page shares one
    budget across all its records, and media past it is a placeholder."""
    if isinstance(records, dict):
        carried = {key: records[key] for key in _MEDIA_FIELDS if key in records}
        resolved = resolve_media(carried, project, budget=budget)
        return records if resolved is carried else {**records, **resolved}
    budget = ResolveBudget() if budget is None else budget
    return [_resolve_media_fields(record, project, budget) for record in records]


def _thread_record(
    row: Mapping[str, Any], name: str | None, project_id, fields
) -> dict:
    payload = {
        "id": str(row["session_id"]),
        "name": _blank_none(name),
        "project_id": str(project_id),
        "start_time": _iso(from_ns(row["session_start"])),
        "end_time": _iso(from_ns(row["session_end"])),
        "cost": _number(row["cost"], float),
    }
    for column in (
        "latency_ms",
        "trace_count",
        "run_count",
        "error_count",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
    ):
        payload[column] = _number(row[column], int)
    return {name: payload.get(name) for name in fields}


# ---------------------------------------------------------------------------
# the rest of a finite page
# ---------------------------------------------------------------------------


def _spans_of_page(
    reader: TrajectDbSpanReader, builder, page: list[dict[str, Any]], fields
) -> list[dict[str, Any]]:
    """The page's spans with every selected field, in the page's order. A span
    deleted since the page was read is left out."""
    columns = [
        *_PAYLOAD_FIELDS,
        *(column for name in fields for column in _CONTENT_FIELDS.get(name, ())),
    ]
    rows = reader.load(SpanReadScope.of(project_id=builder.project_id), page, columns)
    found = {(row["trace_id"], row["id"]): row for row in rows}
    keys = [(row["trace_id"], row["id"]) for row in page]
    return [found[key] for key in keys if key in found]


def _trace_tags(
    reader: TrajectDbSpanReader, builder, rows, fields
) -> dict[str, list[str]]:
    """``{trace_id: tag names}``: the tags edited in Observe, a cleared list
    included, else those the trace was stored with. A trace with neither is
    absent and shows its root's."""
    if "tags" not in fields or not rows:
        return {}
    ids = [row["trace_id"] for row in rows]
    stored = reader.query(
        "SELECT trace_id, tags FROM curated_traces "
        "WHERE project_id = {project_id:String} "
        "AND trace_id IN {ids:Array(String)} AND is_deleted = 0",
        {"project_id": builder.project_id, "ids": ids},
    )
    query, params = build_saved_tags_query(
        project_id=builder.project_id, entity_type=ENTITY_TRACE, entity_ids=ids
    )
    tags = {
        **{str(trace_id): parse_tags(value) or [] for trace_id, value in stored},
        **saved_tags_from_rows(reader.query(query, params)),
    }
    return {trace_id: tag_names(items) for trace_id, items in tags.items()}


def _thread_names(reader: TrajectDbSpanReader, builder, rows, fields) -> dict[str, str]:
    if "name" not in fields or not rows:
        return {}
    return {
        str(session_id): name
        for session_id, name in reader.query(
            "SELECT trace_session_id, external_session_id FROM curated_trace_sessions "
            "WHERE project_id = {project_id:String} "
            "AND trace_session_id IN {ids:Array(String)} AND is_deleted = 0",
            {
                "project_id": builder.project_id,
                "ids": [str(row["session_id"]) for row in rows],
            },
        )
    }


# ---------------------------------------------------------------------------
# cursor
# ---------------------------------------------------------------------------


def cursor_scope(request, project) -> dict[str, Any]:
    scope = cursor_scope_for_request(request, project_ids=[str(project.id)])
    api_key = getattr(request, "org_api_key", None)
    scope["api_key_id"] = str(api_key.pk) if api_key is not None else None
    return scope


def _row_keyset(resource: str, order: OrderSpec, row: Mapping[str, Any]) -> tuple:
    if resource == THREADS:
        return (row[order.expression], str(row["session_id"]))
    return (row["sort_key"], row["start_ns"], row["trace_id"], row["id"])


def _check_keyset(resource: str, order: OrderSpec, keyset: tuple) -> tuple:
    expected = _THREAD_KEYSET_LENGTH if resource == THREADS else _SPAN_KEYSET_LENGTH
    if len(keyset) != expected:
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    head = keyset[0]
    head_ok = (
        isinstance(head, str)
        if order.value_kind == "text"
        else isinstance(head, (int, float)) and not isinstance(head, bool)
    )
    tail_ok = (
        all(isinstance(value, str) for value in keyset[1:])
        if resource == THREADS
        else isinstance(keyset[1], int)
        and all(isinstance(value, str) for value in keyset[2:])
    )
    if not (head_ok and tail_ok):
        raise ListCursorError("invalid_cursor", "The continuation cursor is invalid.")
    return keyset


def _window_leaf(start: datetime, end: datetime) -> dict[str, Any]:
    """Re-apply a cursor's frozen half-open request window."""

    return {
        "column_id": "start_time",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [_iso(start), _iso(end)],
        },
    }


# ---------------------------------------------------------------------------
# public entry points
# ---------------------------------------------------------------------------


def _span_page(
    reader: TrajectDbSpanReader,
    builder: PublicObserveQueryBuilder,
    *,
    order: OrderSpec,
    keyset: tuple[Any, ...] | None,
    limit: int,
    roots_only: bool,
) -> list[dict[str, Any]]:
    """The positions of the first ``limit`` runs or traces of a page.

    By start time the window is read in parts, from the page's start outwards,
    until the page is full. A trace is listed at its earliest root in the window
    only, so a later root is dropped and the read goes on after it.
    """
    page: list[dict[str, Any]] = []
    for part in builder.public_time_slices(order=order, keyset=keyset):
        after = keyset
        while len(page) < limit:
            wanted = limit - len(page)
            query, params = builder.build_page(
                order=order,
                keyset=after,
                limit=wanted,
                roots_only=roots_only,
                time_slice=part,
            )
            names = ("project_id", "trace_id", "id", "start_ns", "sort_key")
            rows = [
                dict(zip(names, values, strict=True))
                for values in reader.query(query, params)
            ]
            if rows:
                after = _row_keyset(TRACES, order, rows[-1])
            page += _earliest_roots(reader, builder, rows) if roots_only else rows
            if len(rows) < wanted:
                break
        if len(page) >= limit:
            break
    return page


def _earliest_roots(
    reader: TrajectDbSpanReader,
    builder: PublicObserveQueryBuilder,
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Those of ``rows`` that are their trace's earliest root in the window."""
    window = builder.window
    where = [ROOT_SQL, "start_ns >= {low:Int64}", "start_ns < {high:Int64}"]
    params = {"low": window.start_ns, "high": window.end_ns}
    for number, (low, high) in enumerate(window.excluded):
        where.append(
            f"(start_ns < {{low_{number}:Int64}} OR start_ns >= {{high_{number}:Int64}})"
        )
        params |= {f"low_{number}": low, f"high_{number}": high}
    first = reader.first_roots(
        SpanReadScope.of(project_id=builder.project_id),
        [row["trace_id"] for row in rows],
        where=where,
        params=params,
    )
    return [
        row
        for row in rows
        if row["trace_id"] in first and first[row["trace_id"]]["id"] == row["id"]
    ]


def _threads(
    reader: TrajectDbSpanReader, statement: tuple[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    names = PublicObserveQueryBuilder.THREAD_COLUMNS
    return [dict(zip(names, row, strict=True)) for row in reader.query(*statement)]


def list_resource(
    request,
    project,
    resource: str,
    *,
    filter_expression: str | None = None,
    select: str | None = None,
    order: str | None = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> PublicPage:
    reader = _open_reader()
    order_spec = parse_order(resource, order)
    fields = parse_select(resource, select)
    items = compile_public_filter(
        resource, filter_expression, start_time=start_time, end_time=end_time
    )
    limit = max(1, min(int(limit), MAX_LIMIT))
    scope = cursor_scope(request, project)
    cursor_query = {
        "project_id": str(project.id),
        "filters": items,
        "order": order_spec.token,
    }
    keyset = None
    seen_rows = 0
    builder_filters = list(items)
    if cursor:
        state = decode_list_cursor(
            cursor,
            resource=CURSOR_RESOURCE[resource],
            scope=scope,
            query=cursor_query,
            page_size=limit,
        )
        keyset = _check_keyset(resource, order_spec, tuple(state.order))
        seen_rows = state.seen_rows
        builder_filters.append(_window_leaf(state.window_start, state.window_end))
    builder = _builder(reader, project, builder_filters)
    if resource == THREADS:
        rows = _threads(
            reader,
            builder.build_public_threads_page(
                order=order_spec, keyset=keyset, limit=limit + 1
            ),
        )
    else:
        rows = _span_page(
            reader,
            builder,
            order=order_spec,
            keyset=keyset,
            limit=limit + 1,
            roots_only=resource == TRACES,
        )
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more:
        next_cursor = encode_list_cursor(
            resource=CURSOR_RESOURCE[resource],
            scope=scope,
            query=cursor_query,
            page_size=limit,
            window_start=builder.window.start,
            window_end=builder.window.end,
            order=_row_keyset(resource, order_spec, rows[-1]),
            seen_rows=seen_rows + len(rows),
        )
    data = _records(reader, builder, project, resource, rows, fields)
    return PublicPage(data=data, next_cursor=next_cursor, has_more=has_more)


def _records(
    reader: TrajectDbSpanReader,
    builder: PublicObserveQueryBuilder,
    project: Any,
    resource: str,
    rows: list[dict[str, Any]],
    fields,
) -> list[dict[str, Any]]:
    """The public records of a page's positions, or of its threads."""
    if resource == THREADS:
        names = _thread_names(reader, builder, rows, fields)
        return [
            _thread_record(row, names.get(str(row["session_id"])), project.id, fields)
            for row in rows
        ]
    spans = _spans_of_page(reader, builder, rows, fields)
    if resource == RUNS:
        if "tags" in fields:
            spans = reader.with_saved_tags(spans, names_only=True)
        records = [_run_record(row, fields) for row in spans]
    else:
        tags = _trace_tags(reader, builder, spans, fields)
        records = [
            _trace_record(row, tags.get(row["trace_id"]), fields) for row in spans
        ]
    return cast(list[dict[str, Any]], _resolve_media_fields(records, project))


def get_resource(
    project, resource: str, resource_id: str, *, select: str | None = None
) -> dict[str, Any] | None:
    reader = _open_reader()
    fields = parse_select(resource, select)
    builder = _builder(reader, project)
    scope = SpanReadScope.of(project_id=builder.project_id)
    if resource == THREADS:
        rows = _threads(reader, builder.build_public_thread(resource_id))
    elif resource == TRACES:
        rows = list(reader.first_roots(scope, [resource_id]).values())
    else:
        # A span id can be in two traces: the later one is served.
        copies = reader.index(scope, "span_id", [str(resource_id)])
        copies.sort(key=lambda row: (row["start_time"], row["trace_id"]))
        rows = copies[-1:]
    if not rows:
        return None
    records = _records(reader, builder, project, resource, rows, fields)
    return records[0] if records else None


# ---------------------------------------------------------------------------
# daily metrics
# ---------------------------------------------------------------------------

DEFAULT_METRICS_DAYS = 30
MAX_METRICS_DAYS = 90
DEFAULT_METRICS_LIMIT = 30
MAX_METRICS_LIMIT = 90


@dataclass(frozen=True)
class DailyMetricsPage:
    data: list[dict[str, Any]]
    page: int
    limit: int
    total_days: int
    has_more: bool


def _utc_day(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def metrics_days(start: datetime, end: datetime) -> list[datetime]:
    """UTC day starts covering the half-open ``[start, end)``, newest first."""

    first = _utc_day(start)
    last = _utc_day(end - timedelta(microseconds=1))
    count = (last - first).days + 1
    return [last - timedelta(days=offset) for offset in range(count)]


def _finite(value: Any) -> float | None:
    number = _number(value, float)
    if number is None or number != number or number in (float("inf"), float("-inf")):
        return None
    return float(number)


def _empty_day(day: datetime) -> dict[str, Any]:
    return {
        "date": day.strftime("%Y-%m-%d"),
        "trace_count": 0,
        "observation_count": 0,
        "total_cost": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_p50": None,
        "latency_p95": None,
        "usage": [],
    }


def daily_metrics(
    project,
    *,
    start_time: datetime,
    end_time: datetime,
    name: str | None = None,
    user_id: str | None = None,
    tags: list[str] | None = None,
    environments: list[str] | None = None,
    limit: int = DEFAULT_METRICS_LIMIT,
    page: int = 1,
) -> DailyMetricsPage:
    """One page of per-UTC-day aggregates over ``[start_time, end_time)``.

    Days are listed newest first and every day of the window is present (a day
    without traces is a zero row), so a page is a plain slice of the calendar.
    Traces are chosen over the whole window and only bucketed by the page's
    days, so the totals do not depend on ``limit``. ``user_id`` is the
    external (SDK) end-user id, matched on any span of the trace exactly like
    the Observe Users filter. ``environments`` admits a trace when any of its
    spans is in one of them, exactly like the Observe environment filter.
    """

    reader = _open_reader()
    limit = max(1, min(int(limit), MAX_METRICS_LIMIT))
    page = max(1, int(page))
    days = metrics_days(start_time, end_time)
    window = days[(page - 1) * limit : page * limit]
    rows = {day.strftime("%Y-%m-%d"): _empty_day(day) for day in window}
    if window:
        comparisons = []
        if name:
            comparisons.append(Comparison("eq", "name", name))
        if tags:
            comparisons.append(Comparison("contains", "tags", list(tags)))
        # Trace selection (root collapse, filters, trace scope) always sees
        # the FULL requested window, so totals never depend on ``limit``.
        items = compile_public_comparisons(
            TRACES,
            comparisons,
            start_time=start_time,
            end_time=end_time,
            extra_items=[
                *([end_user_leaf(user_id)] if user_id else ()),
                *([environment_leaf(environments)] if environments else ()),
            ],
        )
        # The page's own days, clipped to the requested window: buckets only.
        page_start = max(window[-1], start_time)
        page_end = min(window[0] + timedelta(days=1), end_time)

        builder = _builder(reader, project, items)
        for number, traces, p50, p95 in reader.query(
            *builder.build_public_daily_traces(page_start=page_start, page_end=page_end)
        ):
            started = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(days=int(number))
            day = rows.get(started.strftime("%Y-%m-%d"))
            if day is not None:
                day["trace_count"] = int(traces)
                day["latency_p50"] = _finite(p50)
                day["latency_p95"] = _finite(p95)
        usage = reader.query(
            *builder.build_public_daily_usage(page_start=page_start, page_end=page_end)
        )
        # The dearest model of a day first.
        for started, model, runs, cost, tokens_in, tokens_out in sorted(
            usage, key=lambda row: (-float(row[3] or 0), str(row[1] or ""))
        ):
            day = rows.get((from_ns(started) or window[0]).strftime("%Y-%m-%d"))
            if day is None:
                continue
            figures = {
                "count": int(runs),
                "cost": float(cost or 0),
                "input_tokens": int(tokens_in or 0),
                "output_tokens": int(tokens_out or 0),
            }
            day["observation_count"] += figures["count"]
            day["total_cost"] += figures["cost"]
            day["input_tokens"] += figures["input_tokens"]
            day["output_tokens"] += figures["output_tokens"]
            if model:
                day["usage"].append({"model": str(model), **figures})
    return DailyMetricsPage(
        data=[rows[day.strftime("%Y-%m-%d")] for day in window],
        page=page,
        limit=limit,
        total_days=len(days),
        has_more=page * limit < len(days),
    )


# ---------------------------------------------------------------------------
# metrics with group-by
# ---------------------------------------------------------------------------

METRIC_NAMES = (
    "trace_count",
    "span_count",
    "error_rate",
    "total_cost",
    "input_tokens",
    "output_tokens",
    "p50_latency_ms",
    "p95_latency_ms",
)
GROUP_DIMENSIONS = ("model", "end_user", "environment", "release")
ATTRIBUTE_GROUP_PREFIX = "attribute:"
MAX_GROUP_KEY_CHARS = 128
METRICS_INTERVALS = ("hour", "day", "none")
DEFAULT_GROUPS_LIMIT = 20
MAX_GROUPS_LIMIT = 100
# Rows one metrics read may return: groups (plus the probe group) times buckets.
MAX_SERIES_POINTS = 50_000
_INTERVAL_SECONDS = {"hour": 3600, "day": 86_400}


@dataclass(frozen=True)
class MetricsPage:
    data: list[dict[str, Any]]
    has_more: bool


def series_point_bound(
    start: datetime, end: datetime, interval: str, limit: int
) -> int:
    """Upper bound of the rows a metrics read returns (probe group included)."""

    seconds = _INTERVAL_SECONDS.get(interval)
    buckets = 1
    if seconds:
        buckets = math.ceil((end - start).total_seconds() / seconds) + 1
    return (int(limit) + 1) * buckets


def _metric(name: str, row: Mapping[str, Any]) -> Any:
    """A figure no run of the point reports is None, never 0."""
    if name in ("trace_count", "span_count"):
        return int(row[name])
    if name == "error_rate":
        return row["error_count"] / row["span_count"] if row["span_count"] else None
    if name == "total_cost":
        return _finite(row["cost"]) if row["priced_runs"] else None
    if name == "input_tokens":
        return int(row[name]) if row["runs_with_input"] else None
    if name == "output_tokens":
        return int(row[name]) if row["runs_with_output"] else None
    return _finite(row[name])


def _user_names(
    reader: TrajectDbSpanReader, project: Any, end_user_ids: list[Any]
) -> tuple[dict[str, list[str]], list[str]]:
    """``{name: the ids spans of that user carry}`` for these users, and the ids
    among them that were not asked for. A migrated user has several ids; one
    without a stored name keeps its id."""
    asked = {str(value) for value in end_user_ids if value}
    _, aliases = reader.resolve_ids(USER_REMAP, asked)
    stored = resolve_user_ids(set(aliases.values()), project_ids=[project.id])
    names: dict[str, list[str]] = {}
    for raw, survivor in sorted(aliases.items()):
        names.setdefault(stored.get(survivor) or survivor, []).append(raw)
    return names, sorted(set(aliases) - asked)


def metrics_query(
    project,
    *,
    start_time: datetime,
    end_time: datetime,
    interval: str = "day",
    group_by: str | None = None,
    metrics: list[str] | None = None,
    limit: int = DEFAULT_GROUPS_LIMIT,
) -> MetricsPage:
    """Series of ``metrics`` over ``[start_time, end_time)``, split by ``group_by``.

    Groups are the ``limit`` highest by total cost, then by key; a run without
    a value for the dimension is the ``None`` group. Points are the buckets
    that have runs, oldest first; a figure no run reports is ``None``, never
    ``0``.
    """

    limit = max(1, min(int(limit), MAX_GROUPS_LIMIT))
    names = [name for name in METRIC_NAMES if name in (metrics or METRIC_NAMES)]
    group, group_key = None, None
    if group_by:
        if group_by.startswith(ATTRIBUTE_GROUP_PREFIX):
            group, group_key = "attribute", group_by[len(ATTRIBUTE_GROUP_PREFIX) :]
        else:
            group = group_by
    items = compile_public_comparisons(
        TRACES, [], start_time=start_time, end_time=end_time
    )
    reader = _open_reader()
    builder = _builder(reader, project, items)
    columns = ("group", "bucket", *builder.METRIC_COLUMNS)

    def read(
        interval: str,
        groups: list[Any] | None,
        rows: int,
        merged: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        query, params = builder.build_public_metrics(
            start=start_time,
            end=end_time,
            interval=interval,
            group=group,
            group_key=group_key,
            groups=groups,
            limit=rows,
            merged=merged,
        )
        found = reader.query(query, params)
        return [dict(zip(columns, row, strict=True)) for row in found]

    # First the groups with the highest cost, one more than asked for, then the
    # points of those.
    top: list[Any] = [None]
    if group is not None:
        top = [row["group"] for row in read("none", None, limit + 1)]
    names_of_users: dict[str, list[str]] = {}
    if group == "end_user":
        names_of_users, others = _user_names(reader, project, top)
        top = [*top, *others]
    points = read(interval, top, MAX_SERIES_POINTS + 1, names_of_users) if top else []
    if len(points) > MAX_SERIES_POINTS:
        raise ValueError("the request asks for too many points")
    series: dict[str | None, list[dict[str, Any]]] = {}
    rank: dict[str | None, float] = {}
    for row in points:
        key = None if row["group"] in (None, "") else group_text(row["group"])
        started = None if interval == "none" else _iso(from_ns(row["bucket"]))
        series.setdefault(key, []).append(
            {"t": started, **{name: _metric(name, row) for name in names}}
        )
        rank[key] = rank.get(key, 0.0) + (_finite(row["cost"]) or 0.0)

    ordered = sorted(series, key=lambda key: (-rank[key], key or ""))
    return MetricsPage(
        data=[
            {
                "group": key,
                "points": sorted(series[key], key=lambda point: point["t"] or ""),
            }
            for key in ordered[:limit]
        ],
        has_more=len(ordered) > limit,
    )
