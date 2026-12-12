"""Read a project's end users and their aggregates for the public API.

``GET .../users/`` lists one row per end user active in the project in the
half-open ``[from, to)`` window, with the aggregates the Observe Users view
shows: traces, sessions, cost (and its coverage), tokens, latency, LLM calls,
errors, guardrails, active days and the boolean eval pass rate. The rows come from
``UsersListManager``, the reader behind that view, scoped to the one project
and the window; nothing here builds a query. Rows are ordered as the
manager's cursor reads them: newest last activity first (users without one
last), then end-user id descending. The continuation token is the shared
signed list cursor, bound to the caller, the project and the whole query,
and carrying the manager's checkpoint.

``first_active`` is the user's lifetime first sighting in the project
(``end_users.first_seen``), so it may be before ``from``. ``last_active`` is
the latest span end among the user's spans that started in the window, so it
may be slightly after ``to``.

Every statement of one request runs under one wall, the interactive analytics
wall the other public reads use: each asks ClickHouse to stop at what is left
of it, and none is sent once it is spent. A read that runs out answers 503;
a page the manager cut short at its own page wall is returned as it stands
with ``degraded`` set.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from tracer.services.clickhouse.list_cursor import (
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.public_query.service import (
    PublicPage,
    _iso,
    _timeout_ms,
    cursor_scope,
)

CURSOR_RESOURCE = "public_users"
DEFAULT_USERS_LIMIT = 50
MAX_USERS_LIMIT = 100

# The per-user metrics the Users view shows beside usage and cost, by the
# manager's column names. Usage, cost and activity come with every row.
USER_METRIC_COLUMNS = (
    "num_sessions",
    "avg_session_duration",
    "avg_trace_latency",
    "num_llm_calls",
    "num_guardrails_triggered",
    "num_active_days",
    "num_traces_with_errors",
    "bool_eval_pass_rate",
)

# Public field -> the manager row's field.
_FIELDS = (
    ("trace_count", "num_traces"),
    ("session_count", "num_sessions"),
    ("error_trace_count", "num_traces_with_errors"),
    ("llm_call_count", "num_llm_calls"),
    ("guardrails_triggered", "num_guardrails_triggered"),
    ("active_days", "num_active_days"),
    ("total_cost", "total_cost"),
    ("cost_coverage", "cost_coverage"),
    ("input_tokens", "input_tokens"),
    ("output_tokens", "output_tokens"),
    ("total_tokens", "total_tokens"),
    ("avg_trace_latency_ms", "avg_trace_latency"),
    ("avg_session_duration_s", "avg_session_duration"),
    ("eval_pass_rate", "bool_eval_pass_rate"),
)


@dataclass(frozen=True)
class PublicUserPage(PublicPage):
    # The manager stopped this page at its page wall: the rows shown are exact
    # and in order, but there may be fewer than ``limit`` before ``has_more``.
    degraded: bool = False


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


def _timestamp(value: Any) -> str | None:
    """A row time as UTC ISO-8601 with ``Z``; the manager gives naive UTC."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    return _iso(value)


def _record(row: dict[str, Any]) -> dict[str, Any]:
    end_user_id = row.get("end_user_id")
    record = {
        "id": str(end_user_id) if end_user_id else None,
        "user_id": row.get("user_id"),
        "user_id_type": row.get("user_id_type"),
        "first_active": _timestamp(row.get("activated_at")),
        "last_active": _timestamp(row.get("last_active")),
    }
    for public, field in _FIELDS:
        if field in row:
            record[public] = _plain(row[field])
    return record


def _window_filter(start_time: datetime, end_time: datetime) -> dict[str, Any]:
    """The window leaf the Users page sends: ``[start_time, end_time)``."""
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [_iso(start_time), _iso(end_time)],
        },
    }


def list_users(
    request,
    project,
    *,
    start_time: datetime,
    end_time: datetime,
    limit: int = DEFAULT_USERS_LIMIT,
    cursor: str | None = None,
) -> PublicUserPage:
    # Imported here: the ClickHouse readers are not needed to load the public
    # query serializers that read this module's limits.
    from tracer.services.users_list_manager import UsersListManager

    limit = max(1, min(int(limit), MAX_USERS_LIMIT))
    scope = cursor_scope(request, project)
    cursor_query = {
        "project_id": str(project.id),
        "from": start_time,
        "to": end_time,
    }
    state = None
    if cursor:
        state = decode_list_cursor(
            cursor,
            resource=CURSOR_RESOURCE,
            scope=scope,
            query=cursor_query,
            page_size=limit,
        )
    manager = UsersListManager(
        organization_id=str(project.organization_id),
        allowed_project_ids=[str(project.id)],
        project_id=str(project.id),
        filters=[_window_filter(start_time, end_time)],
        requested_columns=list(USER_METRIC_COLUMNS),
        read_wall=ReadDeadline.start(_timeout_ms()),
    )
    read = manager.list_cursor_payload(page_size=limit, cursor=state)
    next_cursor = None
    if read.has_more:
        if read.checkpoint_order is None:
            raise RuntimeError("user cursor page omitted its scan checkpoint")
        next_cursor = encode_list_cursor(
            resource=CURSOR_RESOURCE,
            scope=scope,
            query=cursor_query,
            page_size=limit,
            window_start=read.window_start,
            window_end=read.window_end,
            order=read.checkpoint_order,
            seen_rows=read.seen_rows,
        )
    return PublicUserPage(
        data=[_record(row) for row in read.payload.get("table") or []],
        next_cursor=next_cursor,
        has_more=read.has_more,
        degraded=read.payload.get("query_status") == "degraded",
    )
