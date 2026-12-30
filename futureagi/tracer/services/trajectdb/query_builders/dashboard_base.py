"""Shared, backend-neutral helpers for TrajectDB dashboard builders.

The dashboard API accepts the same JSON shape as the legacy Observe endpoint.
This module normalizes that shape and keeps SQL generation deliberately small.
All timestamps sent to TrajectDB are UTC nanoseconds and all SQL bucketing is
UTC.  Calendar-day presets are resolved in Python with :mod:`zoneinfo`.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .base import BaseQueryBuilder, datetime_to_ns

GRANULARITIES = {"minute", "hour", "day", "week", "month", "year"}
PRESET_DAYS = {"day": 1, "1d": 1, "7d": 7, "week": 7, "30d": 30, "month": 30, "90d": 90}


def parse_utc(value: Any, default: datetime | None = None) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            result = default or datetime.now(UTC)
    else:
        result = default or datetime.now(UTC)
    if result.tzinfo is None:
        return result.replace(tzinfo=UTC)
    return result.astimezone(UTC)


def resolve_dashboard_window(config: dict[str, Any]) -> tuple[datetime, datetime]:
    """Resolve custom or preset windows, shifting calendar days in Python."""
    now = datetime.now(UTC)
    raw = config.get("time_range") or config.get("timeRange") or {}
    start = raw.get("custom_start") or raw.get("start")
    end = raw.get("custom_end") or raw.get("end")
    if start is not None and end is not None:
        return parse_utc(start, now - timedelta(days=30)), parse_utc(end, now)
    preset = str(raw.get("preset") or "30d").lower()
    if preset in {"today", "calendar_day"}:
        zone = ZoneInfo(str(raw.get("timezone") or "UTC"))
        local_now = now.astimezone(zone)
        local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return local_start.astimezone(UTC), now
    days = PRESET_DAYS.get(preset)
    if days is None:
        days = 30
    return now - timedelta(days=days), now


def bucket_sql(granularity: str, column: str = "start_ns") -> str:
    """The start of ``column``'s UTC bucket. Both are epoch nanoseconds."""
    unit = str(granularity or "day").lower()
    if unit not in GRANULARITIES:
        unit = "day"
    fn = {
        "minute": "toStartOfMinute",
        "hour": "toStartOfHour",
        "day": "toStartOfDay",
        "week": "toMonday",
        "month": "toStartOfMonth",
        "year": "toStartOfYear",
    }[unit]
    return f"{fn}({column})"


def window_sql(params: dict[str, Any], start: datetime, end: datetime, *, prefix: str = "window") -> str:
    params[f"{prefix}_start_ns"] = datetime_to_ns(start)
    params[f"{prefix}_end_ns"] = datetime_to_ns(end)
    return f"start_ns >= {{{prefix}_start_ns:Int64}} AND start_ns < {{{prefix}_end_ns:Int64}}"


def safe_identifier(value: Any, default: str = "value") -> str:
    text = str(value or default)
    return text if text.replace("_", "").isalnum() and text[0].isalpha() else default


class DashboardQueryBuilderBase:
    """Common dashboard configuration and response formatting."""

    def __init__(self, query_config: dict[str, Any] | None = None, **kwargs: Any) -> None:
        config = dict(query_config or {})
        config.update({key: value for key, value in kwargs.items() if value is not None})
        self.config = config
        self.project_ids = tuple(str(x) for x in (config.get("project_ids") or config.get("projectIds") or ()))
        if not self.project_ids and config.get("project_id") is not None:
            self.project_ids = (str(config["project_id"]),)
        self.project_id = self.project_ids[0] if len(self.project_ids) == 1 else None
        self.organization_id = str(config.get("organization_id") or config.get("organizationId") or "")
        self.workspace_id = str(config.get("workspace_id") or config.get("workspaceId") or "")
        self.granularity = str(config.get("granularity") or "day").lower()
        self.metrics = list(config.get("metrics") or ())
        self.global_filters = list(config.get("filters") or ())
        self.breakdowns = list(config.get("breakdowns") or ())
        self.start_date, self.end_date = resolve_dashboard_window(config)

    def project_predicate(self, alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        if len(self.project_ids) == 1:
            return f"{prefix}project_id = {{project_id:String}}"
        return f"{prefix}project_id IN {{project_ids:Array(String)}}"

    def window_params(self) -> dict[str, Any]:
        return {
            "window_start_ns": datetime_to_ns(self.start_date),
            "window_end_ns": datetime_to_ns(self.end_date),
        }

    def base_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if len(self.project_ids) == 1:
            params["project_id"] = self.project_ids[0]
        else:
            params["project_ids"] = self.project_ids
        params["window_start_ns"] = datetime_to_ns(self.start_date)
        params["window_end_ns"] = datetime_to_ns(self.end_date)
        return params

    def time_scope(self, params: dict[str, Any]) -> str:
        """The projects' live spans in the window, over an unaliased ``spans``."""
        params["window_start_ns"] = datetime_to_ns(self.start_date)
        params["window_end_ns"] = datetime_to_ns(self.end_date)
        return f"{self.project_predicate()} AND is_deleted = 0 AND start_ns >= {{window_start_ns:Int64}} AND start_ns < {{window_end_ns:Int64}}"

    def build_all_queries(self) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        return [(*self.build_metric_query(metric), self.metric_info(metric)) for metric in self.metrics]

    def metric_info(self, metric: dict[str, Any]) -> dict[str, Any]:
        return {"id": metric.get("id") or metric.get("name") or "", "name": metric.get("display_name") or metric.get("displayName") or metric.get("name") or metric.get("id") or "", "type": metric.get("type", "system_metric"), "aggregation": metric.get("aggregation", "avg")}

    def build_metric_query(self, metric: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError

    @staticmethod
    def format_rows(rows: list[tuple[Any, ...]], columns: list[str]) -> list[dict[str, Any]]:
        return [dict(zip(columns, row, strict=False)) for row in rows]

    @staticmethod
    def format_series(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"timestamp": row.get("time_bucket"), "value": row.get("value", 0), **{k: v for k, v in row.items() if k not in {"time_bucket", "value"}}} for row in rows]

    def parse_time_range(self) -> tuple[datetime, datetime]:
        return self.start_date, self.end_date


__all__ = ["DashboardQueryBuilderBase", "GRANULARITIES", "bucket_sql", "parse_utc", "resolve_dashboard_window", "safe_identifier", "window_sql"]
