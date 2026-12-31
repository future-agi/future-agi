"""Shared primitives for the TrajectDB Observe query builders.

What keeps a read of ``spans`` on the server's columnar path. Off it, every
span is read whole: 2 to 4 s instead of 0.02 s for 60,000 spans (1.14.2).

* No table alias: ``FROM spans AS s`` alone leaves the path. Columns are bare.
* ``is_deleted = 0``, not ``ifNull(is_deleted, 0) = 0``. Every writer sends it.
* Buckets are ``toStartOfHour(start_ns)``, without ``toDateTime``.
* A column our schema added is read from ``attributes``, which holds it too:
  ``attributes['observation_type']`` (``read_column``, ``read_columns``). The
  session and the user are the exception: ``session_id`` and ``user_id``.
* A row is read as plain columns and computed on outside: ``ifNull(end_ns, 0)``
  next to ``FROM spans`` reads every span whole, an aggregate does not.
* ``parent_span_id``, inputs and outputs are always slow, except for one
  ``trace_id = x``.
* ``spans`` is grouped before anything is joined to it.

The builders deliberately return SQL and a parameter mapping.  Execution is a
separate concern and is available through :meth:`BaseQueryBuilder.execute` for
callers that already have a ``ReadDeadline``.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.query_builders.why_events import to_ns
from tracer.services.trajectdb.query_service import TrajectDbQueryService

NIL_UUID = "00000000-0000-0000-0000-000000000000"
TRACE_TABLE = "traces"
SPAN_TABLE = "spans"
SCORE_TABLE = "scores"
SESSION_TABLE = "curated_trace_sessions"
USER_TABLE = "curated_end_users"
SAVED_TAG_TABLE = "saved_tags"
# A sum of floats depends on the order they are added in. Rounded, equal totals
# sort alike on every page. ``sumKahan`` would leave the columnar path.
COST_SUM = "round(sum(cost_usd), 12)"
# Columns ``schema/001`` added to ``spans``.
_ADDED_COLUMNS = frozenset(
    {
        "attributes_extra", "cost_unknown", "custom_eval_config_id",
        "environment", "eval_status", "input_length", "metadata",
        "observation_type", "org_id", "output_length", "project_version_id",
        "release", "resource_attrs", "semconv_source", "service_name",
        "workspace_id",
    }
)
# Added too, but the server fills a column of its own from each. Only the Python
# writer repeats them in ``attributes``: there they are NULL for the collector.
_BUILT_IN_COLUMNS = {"end_user_id": "user_id", "trace_session_id": "session_id"}


def read_column(name: str, prefix: str = "") -> str:
    """The fast expression for a column of ``spans``."""
    if name in _ADDED_COLUMNS:
        return f"{prefix}attributes['{name}']"
    return f"{prefix}{_BUILT_IN_COLUMNS.get(name, name)}"


def read_columns(names: str) -> str:
    """A select list. A ``WHERE`` beside it must not name an added column bare:
    it would mean this alias, which finds nothing."""
    listed = [(name.strip(), read_column(name.strip())) for name in names.split(",")]
    return ", ".join(name if read == name else f"{read} AS {name}" for name, read in listed)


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


@dataclass(frozen=True)
class BoundedDateTimeRange:
    """The half-open window of a request, and the ranges it leaves out."""

    start: datetime
    end: datetime
    exclusions: tuple[tuple[datetime, datetime], ...] = ()
    empty: bool = False


def default_lookback() -> timedelta:
    """How far back a request without a lower time bound reads."""
    from django.conf import settings

    days = 30
    if settings.configured or os.environ.get("DJANGO_SETTINGS_MODULE"):
        days = getattr(settings, "ANALYTICS_DEFAULT_LOOKBACK_DAYS", days)
    return timedelta(days=days)


def datetime_to_ns(value: Any) -> int:
    """Epoch nanoseconds. A float would move a bound by up to 128 ns."""
    parsed = _parse_datetime(value)
    if parsed is None:
        raise ValueError(f"invalid timestamp {value!r}")
    return to_ns(parsed)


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
        **unknown: Any,
    ) -> None:
        if unknown:
            # One that is dropped can be the one that narrows the read: a
            # builder that ignored ``end_user_id`` answered for every user.
            names = ", ".join(sorted(unknown))
            raise TypeError(f"{type(self).__name__} does not take {names}")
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
        return f"{self.project_predicate(alias)} AND {prefix}is_deleted = 0"

    def span_scope(self, params: dict[str, Any], prefix: str = "window") -> str:
        """The project's live spans that start in ``[start_date, end_date)``."""
        window = self.ns_bounds(params, self.start_date, self.end_date, prefix)
        return f"{self.project_where()} AND {window}"

    @staticmethod
    def is_datetime_filter(item: dict[str, Any]) -> bool:
        return _column_id(item) in {"created_at", "start_time"} and str(
            _filter_config(item).get("col_type") or _filter_config(item).get("colType") or ""
        ).upper() not in {"SPAN_ATTRIBUTE", "EVAL_METRIC", "ANNOTATION"}

    @staticmethod
    def is_datetime_complement_filter(item: dict[str, Any]) -> bool:
        """Whether a time filter leaves something out instead of bounding it."""
        return BaseQueryBuilder.is_datetime_filter(item) and _operator(item) in {
            "not_equals",
            "not_between",
            "is_null",
        }

    @staticmethod
    def parse_time_range(filters: list[dict[str, Any]], *, strict: bool = False) -> tuple[datetime, datetime]:
        """The half-open window of ``filters``; equal bounds are an empty one."""
        found = BaseQueryBuilder.analyze_bounded_datetime_filters(filters, strict=strict)
        return found.start, found.end

    @staticmethod
    def analyze_bounded_datetime_filters(filters: list[dict[str, Any]], *, strict: bool = True) -> BoundedDateTimeRange:
        """Every time filter holds at once, so two bounds give their overlap: a
        second filter can narrow a window and never widen it.

        A complement (``not_equals``, ``not_between``) only excludes inside the
        window: the filter compiler states it, and it counts here only when
        ``strict``. A contradiction is an empty
        window, not an error. When ``strict``, a malformed value raises
        ``ValueError``; otherwise that filter is left out.
        """
        precision = timedelta(microseconds=1)
        lowers: list[datetime] = []
        uppers: list[datetime] = []
        exclusions: list[tuple[datetime, datetime]] = []
        empty = False

        def refuse(message: str) -> None:
            if strict:
                raise ValueError(message)

        def bound(value: Any, op: str) -> datetime | None:
            parsed = _parse_datetime(value)
            if parsed is None:
                refuse(f"Datetime filter operator {op!r} requires a valid ISO-8601 timestamp.")
            return parsed

        def after(value: datetime, op: str) -> datetime:
            try:
                return value + precision
            except OverflowError as exc:
                raise ValueError(f"Datetime filter operator {op!r} exceeds the DateTime64(6) range.") from exc

        for item in filters:
            if not isinstance(item, dict) or not BaseQueryBuilder.is_datetime_filter(item):
                continue
            config = _filter_config(item)
            op = {"gt": "greater_than", "gte": "greater_than_or_equal", "lt": "less_than", "lte": "less_than_or_equal"}.get(_operator(item), _operator(item))
            value = config.get("filter_value", config.get("filterValue"))
            kind = config.get("filter_type") or config.get("filterType")
            if kind and str(kind).lower() not in {"date", "datetime", "timestamp"}:
                refuse(f"{_column_id(item)!r} must use the datetime filter type on bounded analytics endpoints.")
                continue
            if op == "is_null":
                empty = empty or strict
            elif op == "is_not_null" or (not strict and op in {"not_equals", "not_between"}):
                continue
            elif op in {"between", "not_between"}:
                if not isinstance(value, (list, tuple)) or len(value) != 2:
                    refuse(f"Datetime filter operator {op!r} requires two ISO-8601 timestamps.")
                    continue
                lower, upper = bound(value[0], op), bound(value[1], op)
                if lower is None or upper is None:
                    continue
                if lower > upper:
                    refuse(f"Datetime filter operator {op!r} requires its start timestamp to be before or equal to its end.")
                elif op == "between":
                    lowers.append(lower)
                    uppers.append(upper)
                elif lower < upper:
                    exclusions.append((lower, upper))
            elif op in {"equals", "not_equals", "greater_than", "greater_than_or_equal", "less_than", "less_than_or_equal"}:
                parsed = bound(value, op)
                if parsed is None:
                    continue
                if op == "not_equals":
                    exclusions.append((parsed, after(parsed, op)))
                if op in {"equals", "greater_than_or_equal"}:
                    lowers.append(parsed)
                if op == "greater_than":
                    lowers.append(after(parsed, op))
                if op == "less_than":
                    uppers.append(parsed)
                if op in {"equals", "less_than_or_equal"}:
                    uppers.append(after(parsed, op))
            else:
                refuse(f"Unsupported datetime filter operator {op!r}.")

        now = datetime.now(UTC)
        start = max(lowers) if lowers else now - default_lookback()
        end = min(uppers) if uppers else now
        merged: list[tuple[datetime, datetime]] = []
        for lower, upper in sorted(exclusions):
            if merged and lower <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], upper))
            else:
                merged.append((lower, upper))
        # Only a window the request itself bounds is known to be left out whole.
        covered = bool(lowers and uppers) and any(lower <= start and upper >= end for lower, upper in merged)
        if empty or covered or start >= end:
            return BoundedDateTimeRange(start, start, tuple(merged), True)
        return BoundedDateTimeRange(start, end, tuple(merged))

    @staticmethod
    def ns_bounds(params: dict[str, Any], start: datetime, end: datetime, prefix: str = "window") -> str:
        params[f"{prefix}_start_ns"] = datetime_to_ns(start)
        params[f"{prefix}_end_ns"] = datetime_to_ns(end)
        return f"start_ns >= {{{prefix}_start_ns:Int64}} AND start_ns < {{{prefix}_end_ns:Int64}}"

    @staticmethod
    def pagination(page_number: int, page_size: int, params: dict[str, Any]) -> str:
        params["limit"] = page_size
        params["offset"] = page_number * page_size
        return "LIMIT {limit:UInt64} OFFSET {offset:UInt64}"

    @staticmethod
    def bucket_start(value: Any, interval: str) -> datetime:
        """The UTC start of the bucket ``value`` is in: a time, or the epoch
        nanoseconds a bucket comes back as."""
        if isinstance(value, (int, float)):
            moment = datetime.fromtimestamp(int(value) // 1_000_000_000, UTC)
        elif isinstance(value, date) and not isinstance(value, datetime):
            moment = datetime(value.year, value.month, value.day, tzinfo=UTC)
        else:
            moment = _parse_datetime(value)
            if moment is None:
                raise ValueError(f"invalid bucket {value!r}")
        moment = moment.replace(second=0, microsecond=0)
        if interval == "minute":
            return moment
        moment = moment.replace(minute=0)
        if interval == "hour":
            return moment
        moment = moment.replace(hour=0)
        if interval == "week":
            return moment - timedelta(days=moment.weekday())
        if interval in {"month", "year"}:
            moment = moment.replace(day=1)
        return moment.replace(month=1) if interval == "year" else moment

    @staticmethod
    def bucket_starts(start: datetime, end: datetime, interval: str) -> Iterator[datetime]:
        """The buckets of ``[start, end)``; one when both are the same instant."""
        current = first = BaseQueryBuilder.bucket_start(start, interval)
        end = _parse_datetime(end)
        step = {"minute": timedelta(minutes=1), "hour": timedelta(hours=1), "week": timedelta(days=7)}.get(interval, timedelta(days=1))
        while current < end or current == first == end:
            yield current
            if interval == "year":
                current = current.replace(year=current.year + 1)
            elif interval == "month":
                current = (current + timedelta(days=32)).replace(day=1)
            else:
                current += step

    def format_time_series(self, rows: list[Any], columns: list[str], interval: str, start_date: datetime, end_date: datetime, value_keys: list[str] | None = None, fill: Any = 0) -> list[dict[str, Any]]:
        """A point for every bucket of the window. The first column is the
        bucket, and a bucket without a row has ``fill`` for every value."""
        interval = interval.lower()
        keys = columns[1:] if value_keys is None else value_keys
        found: dict[datetime, dict[str, Any]] = {}
        for row in rows:
            values = row if isinstance(row, dict) else dict(zip(columns, row, strict=False))
            if values.get(columns[0]) is None:
                continue
            point = {}
            for column in columns[1:]:
                value = values.get(column, 0)
                point[column] = fill if value is None else round(value, 9) if isinstance(value, float) else value
            found[self.bucket_start(values[columns[0]], interval)] = point
        return [
            {"timestamp": bucket.isoformat(), **found.get(bucket, dict.fromkeys(keys, fill))}
            for bucket in self.bucket_starts(start_date, end_date, interval)
        ]

    @staticmethod
    def time_bucket_expr(interval: str, column: str = "start_ns") -> str:
        unit = {"minute": "toStartOfMinute", "hour": "toStartOfHour", "day": "toStartOfDay", "week": "toMonday", "month": "toStartOfMonth", "year": "toStartOfYear"}.get(interval, "toStartOfHour")
        return f"{unit}({column})"


__all__ = ["BaseQueryBuilder", "BoundedDateTimeRange", "COST_SUM", "NIL_UUID", "datetime_to_ns", "read_column", "read_columns", "_column_id", "_filter_config", "_operator"]
