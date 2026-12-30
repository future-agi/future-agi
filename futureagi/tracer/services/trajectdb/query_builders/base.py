"""Shared primitives for the TrajectDB Observe query builders.

The builders deliberately return SQL and a parameter mapping.  Execution is a
separate concern and is available through :meth:`BaseQueryBuilder.execute` for
callers that already have a ``ReadDeadline``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from typing import Any

from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.query_service import TrajectDbQueryService

NIL_UUID = "00000000-0000-0000-0000-000000000000"
TRACE_TABLE = "traces"
SPAN_TABLE = "spans"
SCORE_TABLE = "scores"
SESSION_TABLE = "curated_trace_sessions"
USER_TABLE = "curated_end_users"
SAVED_TAG_TABLE = "saved_tags"


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def datetime_to_ns(value: Any) -> int:
    parsed = _parse_datetime(value)
    if parsed is None:
        raise ValueError(f"invalid timestamp {value!r}")
    return int(parsed.timestamp() * 1_000_000_000)


def _filter_config(item: dict[str, Any]) -> dict[str, Any]:
    return item.get("filter_config") or item.get("filterConfig") or {}


def _column_id(item: dict[str, Any]) -> str:
    return str(item.get("column_id") or item.get("columnId") or "")


def _operator(item: dict[str, Any]) -> str:
    config = _filter_config(item)
    return str(config.get("filter_op") or config.get("filterOp") or "equals").lower()


class BaseQueryBuilder(ABC):
    """Base class with tenant scope, time-window and execution helpers."""

    TABLE = SPAN_TABLE

    def __init__(
        self,
        project_id: str | None = None,
        project_ids: list[str] | tuple[str, ...] | None = None,
        *,
        filters: list[dict[str, Any]] | None = None,
        page_number: int = 0,
        page_size: int = 50,
        sort_params: list[dict[str, Any]] | None = None,
        query_service: TrajectDbQueryService | None = None,
        client: TrajectDbClient | None = None,
        deadline: ReadDeadline | None = None,
        **_: Any,
    ) -> None:
        if project_id is None and not project_ids:
            raise ValueError("project_id or project_ids is required")
        self.project_id = str(project_id) if project_id is not None else None
        self.project_ids = tuple(str(value) for value in project_ids) if project_ids else None
        self.filters = list(filters or [])
        self.page_number = max(0, int(page_number))
        self.page_size = max(1, min(int(page_size), 10_000))
        self.sort_params = list(sort_params or [])
        self.query_service = query_service or (TrajectDbQueryService(client) if client is not None else None)
        self.deadline = deadline
        self.params: dict[str, Any] = {}
        if self.project_ids:
            self.params["project_ids"] = self.project_ids
        else:
            self.params["project_id"] = self.project_id
        self.start_date, self.end_date = self.parse_time_range(self.filters)

    @abstractmethod
    def build(self) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError

    def execute(self, *, query_service: TrajectDbQueryService | None = None, deadline: ReadDeadline | None = None):
        service = query_service or self.query_service or TrajectDbQueryService()
        sql, params = self.build()
        return service.execute(sql, params, deadline=deadline or self.deadline)

    def project_predicate(self, alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        return f"{prefix}project_id IN {{project_ids:Array(String)}}" if self.project_ids else f"{prefix}project_id = {{project_id:String}}"

    def project_where(self, alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        return f"{self.project_predicate(alias)} AND ifNull({prefix}is_deleted, 0) = 0"

    @staticmethod
    def is_datetime_filter(item: dict[str, Any]) -> bool:
        return _column_id(item) in {"created_at", "start_time"} and str(
            _filter_config(item).get("col_type") or _filter_config(item).get("colType") or ""
        ).upper() not in {"SPAN_ATTRIBUTE", "EVAL_METRIC", "ANNOTATION"}

    @staticmethod
    def parse_time_range(filters: list[dict[str, Any]], *, strict: bool = False) -> tuple[datetime, datetime]:
        now = datetime.now(UTC)
        start = now - timedelta(days=30)
        end = now
        explicit_start = False
        explicit_end = False
        for item in filters:
            if not isinstance(item, dict) or not BaseQueryBuilder.is_datetime_filter(item):
                continue
            config = _filter_config(item)
            op = _operator(item)
            value = config.get("filter_value") if "filter_value" in config else config.get("filterValue")
            if op in {"between", "not_between"}:
                if not isinstance(value, (list, tuple)) or len(value) != 2:
                    if strict:
                        raise ValueError("between requires two timestamps")
                    continue
                lower, upper = _parse_datetime(value[0]), _parse_datetime(value[1])
                if lower is None or upper is None:
                    if strict:
                        raise ValueError("invalid datetime range")
                    continue
                start, end = lower, upper
                explicit_start = explicit_end = True
            else:
                parsed = _parse_datetime(value)
                if parsed is None:
                    if strict:
                        raise ValueError("invalid datetime value")
                    continue
                if op == "equals":
                    start, end = parsed, parsed + timedelta(microseconds=1)
                    explicit_start = explicit_end = True
                elif op in {"greater_than", "gt"}:
                    start = parsed + timedelta(microseconds=1)
                    explicit_start = True
                elif op in {"greater_than_or_equal", "gte"}:
                    start = parsed
                    explicit_start = True
                elif op in {"less_than", "lt"}:
                    end = parsed
                    explicit_end = True
                elif op in {"less_than_or_equal", "lte"}:
                    end = parsed + timedelta(microseconds=1)
                    explicit_end = True
        return start, end

    @staticmethod
    def ns_bounds(params: dict[str, Any], start: datetime, end: datetime, prefix: str = "window") -> str:
        params[f"{prefix}_start_ns"] = datetime_to_ns(start)
        params[f"{prefix}_end_ns"] = datetime_to_ns(end)
        return f"start_ns >= {{{prefix}_start_ns:UInt64}} AND start_ns < {{{prefix}_end_ns:UInt64}}"

    @staticmethod
    def pagination(page_number: int, page_size: int, params: dict[str, Any]) -> str:
        params["limit"] = page_size
        params["offset"] = page_number * page_size
        return "LIMIT {limit:UInt64} OFFSET {offset:UInt64}"

    @staticmethod
    def time_bucket_expr(interval: str, column: str = "start_ns") -> str:
        unit = {"minute": "toStartOfMinute", "hour": "toStartOfHour", "day": "toStartOfDay", "week": "toMonday", "month": "toStartOfMonth", "year": "toStartOfYear"}.get(interval, "toStartOfHour")
        return f"{unit}(toDateTime({column} / 1000000000, 'UTC'))"


__all__ = ["BaseQueryBuilder", "NIL_UUID", "datetime_to_ns", "_column_id", "_filter_config", "_operator"]
