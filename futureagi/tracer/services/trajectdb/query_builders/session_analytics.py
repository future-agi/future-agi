"""Session and user analytics queries."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .base import BaseQueryBuilder


class SessionAnalyticsQueryBuilder(BaseQueryBuilder):
    def __init__(self, *args: Any, end_user_ids: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs); self.end_user_ids = tuple(end_user_ids or ())
    def build(self) -> tuple[str, dict[str, Any]]: raise NotImplementedError("Use a specific analytics query")
    def _time_scope(self, params: dict[str, Any]) -> str:
        params["analytics_start_ns"] = int(self.start_date.timestamp() * 1e9); params["analytics_end_ns"] = int(self.end_date.timestamp() * 1e9)
        return "AND start_ns >= {analytics_start_ns:Int64} AND start_ns < {analytics_end_ns:Int64}"
    def build_session_metrics_query(self, session_ids: list[str]) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["session_ids"] = tuple(session_ids); scope = self._time_scope(params)
        return f"SELECT session_id, min(start_ns) AS first_trace_time, max(end_ns) AS last_trace_time, uniqExact(trace_id) AS trace_count, sum(input_tokens + output_tokens) AS total_tokens, sumKahan(ifNull(cost_usd, 0)) AS total_cost FROM spans WHERE {self.project_predicate()} AND session_id IN {{session_ids:Array(String)}} AND ifNull(is_deleted, 0) = 0 {scope} GROUP BY session_id", params
    def build_user_stats_query(self, user_id: str) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["user_id"] = user_id; scope = self._time_scope(params)
        return f"SELECT user_id, min(start_ns) AS first_seen, max(end_ns) AS last_active, uniqExact(session_id) AS session_count, uniqExact(trace_id) AS trace_count, sum(input_tokens + output_tokens) AS total_tokens, sumKahan(ifNull(cost_usd, 0)) AS total_cost FROM spans WHERE {self.project_predicate()} AND user_id = {{user_id:String}} AND ifNull(is_deleted, 0) = 0 {scope} GROUP BY user_id", params
    def build_session_navigation_query(self, *, message_refs: bool = True) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["session_ids"] = self.end_user_ids; return f"SELECT session_id, trace_id, span_id, start_ns, input_text, output_text FROM spans WHERE {self.project_predicate()} AND session_id IN {{session_ids:Array(String)}} AND ifNull(is_deleted, 0) = 0 ORDER BY session_id, start_ns", params


SessionAnalyticsQueryBuilderV2 = SessionAnalyticsQueryBuilder

__all__ = ["SessionAnalyticsQueryBuilder", "SessionAnalyticsQueryBuilderV2"]
