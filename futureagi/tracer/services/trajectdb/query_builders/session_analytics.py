"""Session and user analytics queries."""

from __future__ import annotations

from typing import Any

from .base import BaseQueryBuilder, COST_SUM
from .merged_ids import USER_REMAP, every_id_sql, has_id_sql, stored_id


class SessionAnalyticsQueryBuilder(BaseQueryBuilder):
    def __init__(self, *args: Any, end_user_ids: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs); self.end_user_ids = tuple(end_user_ids or ())
    def build(self) -> tuple[str, dict[str, Any]]: raise NotImplementedError("Use a specific analytics query")
    def _time_scope(self, params: dict[str, Any]) -> str:
        return "AND " + self.ns_bounds(params, self.start_date, self.end_date, "analytics")
    def build_session_metrics_query(self, session_ids: list[str]) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["session_ids"] = tuple(session_ids); scope = self._time_scope(params)
        return f"SELECT session_id, min(start_ns) AS first_trace_time, max(end_ns) AS last_trace_time, uniqExact(trace_id) AS trace_count, sum(total_tokens) AS total_tokens, {COST_SUM} AS total_cost FROM spans WHERE {self.project_where()} AND session_id IN {{session_ids:Array(String)}} {scope} GROUP BY session_id", params
    def build_user_stats_query(self, user_id: str) -> tuple[str, dict[str, Any]]:
        """One user's totals, by any of the user's ids."""
        params = {**self.params, "user_id": stored_id(user_id), "user_ids": [stored_id(user_id)]}
        scope = self._time_scope(params)
        return f"""SELECT {{user_id:String}} AS user_id, min(start_ns) AS first_seen, max(end_ns) AS last_active,
            uniqExactIf(session_id, {has_id_sql("session_id")}) AS session_count, uniqExact(trace_id) AS trace_count,
            sum(total_tokens) AS total_tokens, {COST_SUM} AS total_cost
        FROM spans WHERE {self.project_where()} AND {self._of_users("user_ids")} {scope}
        HAVING count() > 0""", params

    @staticmethod
    def _of_users(name: str) -> str:
        return f"user_id != '' AND user_id IN {every_id_sql(USER_REMAP, f'{{{name}:Array(String)}}')}"

    def build_session_navigation_query(self, *, message_refs: bool = True) -> tuple[str, dict[str, Any]]:
        """The messages of every session in the window, of ``end_user_ids`` when
        there are any."""
        del message_refs
        params = dict(self.params)
        where = f"{self.project_where()} AND {has_id_sql('session_id')} {self._time_scope(params)}"
        if self.end_user_ids:
            params["end_user_ids"] = [stored_id(value) for value in self.end_user_ids]
            where += f" AND {self._of_users('end_user_ids')}"
        return f"SELECT session_id, trace_id, span_id, start_ns, input_text, output_text FROM spans WHERE {where} ORDER BY session_id, start_ns", params


SessionAnalyticsQueryBuilderV2 = SessionAnalyticsQueryBuilder

__all__ = ["SessionAnalyticsQueryBuilder", "SessionAnalyticsQueryBuilderV2"]
