"""Session-level time series computed from raw spans."""
from __future__ import annotations
from datetime import datetime
from typing import Any
from .base import BaseQueryBuilder
from .dashboard_base import bucket_sql
from .filters import span_filters

class SessionTimeSeriesQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, filters: list[dict[str, Any]] | None = None, interval: str = "day", **kwargs: Any) -> None:
        super().__init__(project_id, filters=filters, **kwargs); self.interval = interval
    def build(self) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        where = f"{self.span_scope(params)} AND session_id != '' AND ({span_filters(self.filters, params)})"
        sql = f"""SELECT {bucket_sql(self.interval, "session_start")} AS time_bucket, count() AS session_count,
          avg(session_duration_ms) AS avg_duration, quantileExact(0.50)(session_duration_ms) AS p50_duration,
          quantileExact(0.95)(session_duration_ms) AS p95_duration, avg(session_traces) AS avg_traces_per_session,
          sum(session_tokens) AS total_tokens, round(sum(session_cost), 12) AS total_cost,
          countIf(session_errors > 0) * 100.0 / greatest(count(), 1) AS error_rate
        FROM (SELECT session_id, min(start_ns) AS session_start,
          (max(end_ns) - min(start_ns)) / 1000000.0 AS session_duration_ms,
          uniqExact(trace_id) AS session_traces, sum(total_tokens) AS session_tokens,
          sum(cost_usd) AS session_cost, countIf(status IN ('ERROR', 'error')) AS session_errors
        FROM spans WHERE {where} GROUP BY session_id) AS sessions
        GROUP BY time_bucket ORDER BY time_bucket"""
        return sql, params
    def format_result(self, rows: list[tuple], columns: list[str], **_: Any) -> dict[str, list[dict[str, Any]]]:
        data=[dict(zip(columns,r,strict=False)) for r in rows]; return {k:[{"timestamp":x.get("time_bucket"),"value":x.get(col,0)} for x in data] for k,col in {"sessions":"session_count","duration":"avg_duration","tokens":"total_tokens","cost":"total_cost","error_rate":"error_rate"}.items()}
    @staticmethod
    def rollup_scan_window(filters: list[dict[str, Any]]) -> tuple[datetime, datetime]: return BaseQueryBuilder.parse_time_range(filters)

class SessionRollupTimeSeriesQueryBuilder(SessionTimeSeriesQueryBuilder):
    def result_columns(self) -> tuple[str, ...]: return ("time_bucket", "session_count", "avg_duration", "total_tokens", "total_cost", "error_rate")

__all__=["SessionTimeSeriesQueryBuilder","SessionRollupTimeSeriesQueryBuilder"]
