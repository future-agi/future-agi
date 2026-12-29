"""Execute public runs/traces/threads reads and shape the stable responses.

Pagination is keyset-based: every page is ordered by the requested
allowlisted column followed by the immutable CH25 span identity (or the
session id for threads), so the order is total and a page boundary is the
last row's complete order tuple. The continuation token is the shared signed
Observe list cursor (:mod:`tracer.services.clickhouse.list_cursor`): it
freezes the request window, carries the keyset and is bound to the caller's
organization, workspace, principal, API key, project, the normalized filter
and the order. ``select`` is deliberately not part of the cursor identity.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from django.conf import settings

from tracer.services.clickhouse.list_cursor import (
    ListCursorError,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.clickhouse.read_budget import ReadDeadline, WallCappedAnalytics
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
from tracer.services.clickhouse.v2.saved_tags_guard import read_saved_tags_tolerant
from tracer.services.clickhouse.v2.saved_tags_overlay import (
    build_saved_tags_query,
    saved_tags_from_rows,
    tag_names,
)
from tracer.services.clickhouse.v2.saved_tags_writer import ENTITY_SPAN, ENTITY_TRACE
from tracer.services.public_query.builder import PublicObserveQueryBuilder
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
from tracer.utils.media_offload import ResolveBudget, resolve_media

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
CURSOR_RESOURCE = {
    RUNS: "public_runs",
    TRACES: "public_traces",
    THREADS: "public_threads",
}
_SPAN_KEYSET_LENGTH = 6
_THREAD_KEYSET_LENGTH = 2


def _read_settings() -> dict[str, Any]:
    # The Observe list reads' settings. On an application read
    # (``application_read_settings``) only the memory ceiling and the block
    # size remain: the byte and row limits are reset to 0 (no limit), like every
    # other statement abort cap. The server cap ``_execute`` sends is what
    # stops a statement that runs too long.
    return {
        "max_block_size": cast(Any, settings).OBSERVABILITY_LIST_MAX_BLOCK_SIZE,
        "max_memory_usage": cast(Any, settings).OBSERVABILITY_LIST_MAX_MEMORY_BYTES,
        "max_bytes_to_read": cast(Any, settings).OBSERVABILITY_LIST_MAX_BYTES,
        "max_result_rows": cast(Any, settings).OBSERVABILITY_LIST_MAX_RESULT_ROWS,
        "read_overflow_mode": "throw",
        "result_overflow_mode": "throw",
    }


def _timeout_ms() -> int:
    return int(cast(Any, settings).INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS)


def _execute(
    query: str,
    params: dict[str, Any],
    deadline: ReadDeadline | None = None,
    *,
    max_result_rows: int | None = None,
) -> list[dict[str, Any]]:
    """Run one statement; under ``deadline`` the server stops it at what is left.

    A request that runs several statements passes the one deadline it started,
    so the statements share a single wall instead of one each. Below the floor
    nothing is sent and ``ReadDeadlineExceeded`` is raised (the views answer
    503). Without a deadline the statement carries its own server cap of
    ``_timeout_ms()``, as before; with one, the cap is the smaller of that and
    what is left of the request's wall.
    """

    if not query:
        return []
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    read_settings = _read_settings()
    if max_result_rows is not None:
        # A caller's own bound may tighten the operator's ceiling, never lift
        # it. A ceiling of 0 is ClickHouse's "no limit": the caller's applies.
        ceiling = int(read_settings["max_result_rows"] or 0)
        read_settings["max_result_rows"] = (
            min(ceiling, max_result_rows) if ceiling > 0 else max_result_rows
        )
    analytics: Any = V2AnalyticsQueryService()
    if deadline is not None:
        analytics = WallCappedAnalytics(
            analytics,
            deadline,
            floor_ms=int(cast(Any, settings).EXACT_GRAPH_MIN_REMAINING_MS),
        )
    # ``timeout_ms`` is not a statement deadline; the server cap is. A statement
    # the server stops raises ReadDeadlineExceeded, which the views answer 503.
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=_timeout_ms(),
        settings=read_settings,
        server_execution_cap_ms=_timeout_ms(),
    )
    return list(result.data or [])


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


def _uuid_text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    text = str(value)
    return None if text == "00000000-0000-0000-0000-000000000000" else text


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


def _span_payload(row: dict[str, Any]) -> dict[str, Any]:
    status = row.get("status") or ""
    return {
        "id": str(row.get("id") or ""),
        "trace_id": str(row.get("trace_id") or ""),
        "parent_run_id": _blank_none(row.get("parent_span_id")),
        "session_id": _uuid_text(row.get("trace_session_id")),
        "project_id": str(row.get("project_id") or ""),
        "name": row.get("name") or "",
        "run_type": row.get("observation_type") or "",
        "status": status or None,
        "status_message": _blank_none(row.get("status_message")),
        "error": status == "ERROR",
        "start_time": _iso(row.get("start_time")),
        "end_time": _iso(row.get("end_time")),
        "latency_ms": _number(row.get("latency_ms"), int),
        "model": _blank_none(row.get("model")),
        "provider": _blank_none(row.get("provider")),
        "prompt_tokens": _number(row.get("prompt_tokens"), int),
        "completion_tokens": _number(row.get("completion_tokens"), int),
        "total_tokens": _number(row.get("total_tokens"), int),
        "cost": _number(row.get("cost"), float),
        "tags": _tags(row.get("tags")),
    }


def _attributes(content: dict[str, Any] | None) -> dict[str, Any]:
    if not content:
        return {}
    merged: dict[str, Any] = {}
    for column, converter in (
        ("attrs_string", None),
        ("attrs_number", None),
        ("attrs_bool", bool),
    ):
        values = content.get(column) or {}
        for key, value in dict(values).items():
            merged[str(key)] = converter(value) if converter else value
    return merged


def _run_record(row: dict[str, Any], content: dict | None, fields) -> dict:
    payload = _span_payload(row)
    if "attributes" in fields:
        payload["attributes"] = _attributes(content)
    if "inputs" in fields:
        payload["inputs"] = _json_or_text((content or {}).get("input"))
    if "outputs" in fields:
        payload["outputs"] = _json_or_text((content or {}).get("output"))
    return {field: payload.get(field) for field in fields}


def _trace_record(row: dict[str, Any], content, tags, fields) -> dict:
    payload = _span_payload(row)
    payload["root_run_id"] = payload["id"]
    payload["id"] = payload.pop("trace_id")
    if tags is not None:
        # Saved trace tags win, then native ones; a trace with neither keeps
        # its root span's tags.
        payload["tags"] = _tags(tags)
    if "inputs" in fields:
        payload["inputs"] = _json_or_text((content or {}).get("input"))
    if "outputs" in fields:
        payload["outputs"] = _json_or_text((content or {}).get("output"))
    return {field: payload.get(field) for field in fields}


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


def _thread_record(row: dict[str, Any], name: str | None, project_id, fields) -> dict:
    payload = {
        "id": str(row.get("session_id") or ""),
        "name": _blank_none(name),
        "project_id": str(project_id),
        "start_time": _iso(row.get("session_start")),
        "end_time": _iso(row.get("session_end")),
        "latency_ms": _number(row.get("agg_latency_ms"), int),
        "trace_count": _number(row.get("trace_count"), int),
        "run_count": _number(row.get("run_count"), int),
        "error_count": _number(row.get("error_count"), int),
        "prompt_tokens": _number(row.get("agg_prompt_tokens"), int),
        "completion_tokens": _number(row.get("agg_completion_tokens"), int),
        "total_tokens": _number(row.get("agg_total_tokens"), int),
        "cost": _number(row.get("agg_cost"), float),
    }
    return {field: payload.get(field) for field in fields}


# ---------------------------------------------------------------------------
# hydration of fat / dimension columns for one finite page
# ---------------------------------------------------------------------------


def _content_map(
    builder, rows, fields, deadline=None
) -> dict[tuple[str, str, int], dict]:
    if not {"inputs", "outputs", "attributes"} & set(fields) or not rows:
        return {}
    from tracer.services.clickhouse.v2 import trajectory_sql
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    if trajectory_sql.require_logical_reads_for(builder.project_id):
        raise TrajectoryHydrationUnavailable("logical_public_content_unsupported")
    query, params = builder.build_public_content(
        [(row["trace_id"], row["id"]) for row in rows]
    )
    return {
        (str(c["trace_id"]), str(c["id"]), int(c["public_start_us"])): c
        for c in _execute(query, params, deadline)
    }


def _content_for(row, contents):
    return contents.get(
        (str(row["trace_id"]), str(row["id"]), int(row["public_start_us"]))
    )


def _saved_tags(builder, entity_type, entity_ids, deadline=None) -> dict[str, Any]:
    """Names of the tags saved in Observe, per id that has a live saved row.

    A cleared list is a saved value (``[]``). Nothing is read while saved tags
    are off, and a missing table reads as no saved rows.
    """
    if not saved_tags_enabled():
        return {}
    query, params = build_saved_tags_query(
        project_id=builder.project_id, entity_type=entity_type, entity_ids=entity_ids
    )
    rows: list[dict[str, Any]] = read_saved_tags_tolerant(
        lambda: _execute(query, params, deadline), default=[]
    )
    saved = saved_tags_from_rows((r["entity_id"], r["latest_tags"]) for r in rows)
    return {entity_id: tag_names(tags) for entity_id, tags in saved.items()}


def _with_saved_run_tags(
    builder, rows: list[dict[str, Any]], fields, deadline=None
) -> list[dict[str, Any]]:
    if "tags" not in fields or not rows:
        return rows
    saved = _saved_tags(builder, ENTITY_SPAN, [row["id"] for row in rows], deadline)
    return [
        {**row, "tags": saved[str(row["id"])]} if str(row["id"]) in saved else row
        for row in rows
    ]


def _trace_tags(builder, rows, fields, deadline=None) -> dict[str, Any]:
    if "tags" not in fields or not rows:
        return {}
    ids = [row["trace_id"] for row in rows]
    query, params = builder.build_public_trace_tags(ids)
    native = {str(r["trace_id"]): r["tags"] for r in _execute(query, params, deadline)}
    return {**native, **_saved_tags(builder, ENTITY_TRACE, ids, deadline)}


def _thread_names(builder, rows, fields, deadline=None) -> dict[str, str]:
    if "name" not in fields or not rows:
        return {}
    query, params = builder.build_public_thread_names(
        [row["session_id"] for row in rows]
    )
    return {str(r["session_id"]): r["name"] for r in _execute(query, params, deadline)}


# ---------------------------------------------------------------------------
# cursor
# ---------------------------------------------------------------------------


def cursor_scope(request, project) -> dict[str, Any]:
    scope = cursor_scope_for_request(request, project_ids=[str(project.id)])
    api_key = getattr(request, "org_api_key", None)
    scope["api_key_id"] = str(api_key.pk) if api_key is not None else None
    return scope


def _row_keyset(resource: str, row: dict[str, Any]) -> tuple[Any, ...]:
    if resource == THREADS:
        return (row["public_sort_key"], str(row["session_id"]))
    return (
        row["public_sort_key"],
        int(row["public_start_us"]),
        str(row["trace_id"]),
        str(row["id"]),
        str(row["observation_type"]),
        str(row["service_name"]),
    )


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


def _page_rows(
    builder: PublicObserveQueryBuilder,
    resource: str,
    *,
    order: OrderSpec,
    keyset: tuple[Any, ...] | None,
    limit: int,
    deadline: ReadDeadline,
) -> list[dict[str, Any]]:
    """The first ``limit`` rows of a page.

    Runs and traces ordered by start time are read from the page boundary
    outwards, one part of the window at a time, and stop at the part that
    fills the page. All parts share the request's one deadline.
    """

    if resource == THREADS:
        query, params = builder.build_public_threads_page(
            order=order, keyset=keyset, limit=limit
        )
        return _execute(query, params, deadline)
    roots_only = resource == TRACES
    build = (
        builder.build_public_traces_page
        if roots_only
        else builder.build_public_runs_page
    )
    rows: list[dict[str, Any]] = []
    for time_slice in builder.public_time_slices(
        order=order, keyset=keyset, roots_only=roots_only
    ):
        query, params = build(
            order=order,
            keyset=keyset,
            limit=limit - len(rows),
            time_slice=time_slice,
        )
        rows.extend(_execute(query, params, deadline))
        if len(rows) >= limit:
            break
    return rows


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
    deadline = ReadDeadline.start(_timeout_ms())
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
    builder = PublicObserveQueryBuilder(
        project_id=str(project.id), filters=builder_filters
    )
    window_start, window_end = builder.parse_time_range(builder.filters)
    rows = _page_rows(
        builder,
        resource,
        order=order_spec,
        keyset=keyset,
        limit=limit + 1,
        deadline=deadline,
    )
    has_more = len(rows) > limit
    rows = rows[:limit]

    next_cursor = None
    if has_more and rows:
        assert window_start is not None and window_end is not None
        next_cursor = encode_list_cursor(
            resource=CURSOR_RESOURCE[resource],
            scope=scope,
            query=cursor_query,
            page_size=limit,
            window_start=window_start,
            window_end=window_end,
            order=_row_keyset(resource, rows[-1]),
            seen_rows=seen_rows + len(rows),
        )

    if resource == RUNS:
        contents = _content_map(builder, rows, fields, deadline)
        rows = _with_saved_run_tags(builder, rows, fields, deadline)
        data = [_run_record(row, _content_for(row, contents), fields) for row in rows]
    elif resource == TRACES:
        contents = _content_map(builder, rows, fields, deadline)
        tags = _trace_tags(builder, rows, fields, deadline)
        data = [
            _trace_record(
                row,
                _content_for(row, contents),
                tags.get(str(row["trace_id"])),
                fields,
            )
            for row in rows
        ]
    else:
        names = _thread_names(builder, rows, fields, deadline)
        data = [
            _thread_record(row, names.get(str(row["session_id"])), project.id, fields)
            for row in rows
        ]
    if resource in (RUNS, TRACES):
        data = _resolve_media_fields(data, project)
    return PublicPage(data=data, next_cursor=next_cursor, has_more=has_more)


def get_resource(
    project, resource: str, resource_id: str, *, select: str | None = None
) -> dict[str, Any] | None:
    deadline = ReadDeadline.start(_timeout_ms())
    fields = parse_select(resource, select)
    builder = PublicObserveQueryBuilder(project_id=str(project.id))
    if resource == RUNS:
        rows = _execute(*builder.build_public_run(resource_id), deadline)
        if not rows:
            return None
        contents = _content_map(builder, rows, fields, deadline)
        rows = _with_saved_run_tags(builder, rows, fields, deadline)
        return cast(
            dict[str, Any],
            _resolve_media_fields(
                _run_record(rows[0], _content_for(rows[0], contents), fields), project
            ),
        )
    if resource == TRACES:
        rows = _execute(*builder.build_public_trace(resource_id), deadline)
        if not rows:
            return None
        contents = _content_map(builder, rows, fields, deadline)
        tags = _trace_tags(builder, rows, fields, deadline)
        return cast(
            dict[str, Any],
            _resolve_media_fields(
                _trace_record(
                    rows[0],
                    _content_for(rows[0], contents),
                    tags.get(str(rows[0]["trace_id"])),
                    fields,
                ),
                project,
            ),
        )
    rows = _execute(*builder.build_public_thread(resource_id), deadline)
    if not rows:
        return None
    names = _thread_names(builder, rows, fields, deadline)
    return _thread_record(
        rows[0], names.get(str(rows[0]["session_id"])), project.id, fields
    )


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

    deadline = ReadDeadline.start(_timeout_ms())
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

        builder = PublicObserveQueryBuilder(project_id=str(project.id), filters=items)
        for row in _execute(
            *builder.build_public_daily_traces(
                page_start=page_start, page_end=page_end
            ),
            deadline,
        ):
            day = rows.get(str(row["day"]))
            if day is None:
                continue
            day["trace_count"] = _number(row.get("trace_count"), int) or 0
            day["latency_p50"] = _finite(row.get("latency_p50"))
            day["latency_p95"] = _finite(row.get("latency_p95"))

        builder = PublicObserveQueryBuilder(project_id=str(project.id), filters=items)
        query, params = builder.build_public_daily_usage(
            page_start=page_start, page_end=page_end
        )
        for row in _execute(query, params, deadline):
            day = rows.get(str(row["day"]))
            if day is None:
                continue
            count = _number(row.get("run_count"), int) or 0
            cost = _number(row.get("usage_cost"), float) or 0.0
            input_tokens = _number(row.get("usage_input_tokens"), int) or 0
            output_tokens = _number(row.get("usage_output_tokens"), int) or 0
            day["observation_count"] += count
            day["total_cost"] += cost
            day["input_tokens"] += input_tokens
            day["output_tokens"] += output_tokens
            model = row.get("model_name") or ""
            if model:
                day["usage"].append(
                    {
                        "model": str(model),
                        "count": count,
                        "cost": cost,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                    }
                )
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
_INTEGER_METRICS = frozenset(
    {"trace_count", "span_count", "input_tokens", "output_tokens"}
)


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


def _metric_value(name: str, value: Any) -> Any:
    if name in _INTEGER_METRICS:
        return _number(value, int)
    return _finite(value)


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
    builder = PublicObserveQueryBuilder(project_id=str(project.id), filters=items)
    query, params = builder.build_public_metrics(
        start=start_time,
        end=end_time,
        interval=interval,
        group=group,
        group_key=group_key,
        metrics=names,
        groups_limit=limit + 1,
    )
    rows = _execute(query, params, max_result_rows=MAX_SERIES_POINTS)

    series: dict[str | None, list[dict[str, Any]]] = {}
    rank: dict[str | None, float] = {}
    for row in rows:
        key = _blank_none(row.get("grp"))
        key = None if key is None else str(key)
        point: dict[str, Any] = {
            "t": (
                None
                if interval == "none"
                else _iso(datetime.fromtimestamp(int(row["bucket"]), UTC))
            )
        }
        for name in names:
            point[name] = _metric_value(name, row.get(name))
        series.setdefault(key, []).append(point)
        rank[key] = rank.get(key, 0.0) + (_finite(row.get("rank_cost")) or 0.0)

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
