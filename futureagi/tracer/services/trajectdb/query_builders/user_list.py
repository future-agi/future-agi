"""Observe users list and usage builders."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .base import BaseQueryBuilder, SPAN_TABLE, USER_TABLE
from .filters import TrajectDbFilterCompiler
from .trace_list import _compile, _window


class UserListQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    OUTPUT_FILTER_MAP = {"user_id": "user_id", "user_id_type": "user_id_type", "activated_at": "activated_at", "created_at": "activated_at", "last_active": "last_active", "num_sessions": "num_sessions", "num_traces": "num_traces", "total_tokens": "total_tokens", "total_cost": "total_cost"}

    def __init__(self, *args: Any, eval_config_ids: list[str] | None = None, annotation_label_ids: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs); self.eval_config_ids = tuple(eval_config_ids or ()); self.annotation_label_ids = tuple(annotation_label_ids or ())
    def _where(self) -> str: return " AND ".join((self.project_predicate("s"), "ifNull(s.is_deleted, 0) = 0", _window(self), "ifNull(s.user_id, '') != ''", _compile(self, self.filters)))
    def build(self) -> tuple[str, dict[str, Any]]:
        order = "last_active DESC, user_id ASC"
        return f"SELECT s.project_id, s.user_id, s.user_id AS end_user_id, min(s.start_ns) AS activated_at, max(s.end_ns) AS last_active, uniqExact(s.session_id) AS num_sessions, uniqExact(s.trace_id) AS num_traces, count() AS num_spans, sum(ifNull(s.input_tokens, 0) + ifNull(s.output_tokens, 0)) AS total_tokens, sumKahan(ifNull(s.cost_usd, 0)) AS total_cost FROM {self.TABLE} AS s WHERE {self._where()} GROUP BY s.project_id, s.user_id ORDER BY {order} {self.pagination(self.page_number, self.page_size, self.params)}", dict(self.params)
    def build_count_query(self) -> tuple[str, dict[str, Any]]: return f"SELECT uniqExact(s.user_id) AS count FROM {self.TABLE} AS s WHERE {self._where()}", dict(self.params)
    def build_id_query(self, **kwargs: Any) -> tuple[str, dict[str, Any]]: query, params = self.build(); return f"SELECT project_id, user_id AS id, activated_at FROM ({query}) AS page", params
    def build_page_metrics_query(self, end_user_ids: list[str]) -> tuple[str, dict[str, Any]]: self.params["user_ids"] = tuple(end_user_ids); return f"SELECT user_id, uniqExact(session_id) AS num_sessions, uniqExact(trace_id) AS num_traces, sumKahan(cost_usd) AS total_cost, sum(total_tokens) AS total_tokens FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND user_id IN {{user_ids:Array(String)}} GROUP BY user_id", dict(self.params)
    def build_dimension_candidate_query(self, *, limit: int, before_first_seen: datetime | None = None, before_end_user_id: str | None = None, window_start: datetime | None = None, window_end: datetime | None = None) -> tuple[str, dict[str, Any]]: self.params["dimension_limit"] = limit; return f"SELECT project_id, end_user_id AS user_id, first_seen FROM {USER_TABLE} WHERE {self.project_predicate()} AND ifNull(is_deleted, 0) = 0 ORDER BY first_seen DESC, end_user_id DESC LIMIT {{dimension_limit:UInt64}}", dict(self.params)
    def build_physical_user_presence_query(self) -> tuple[str, dict[str, Any]]: return f"SELECT DISTINCT user_id FROM {self.TABLE} AS s WHERE {self._where()}", dict(self.params)
    def build_relation_filter_user_query(self, relation_filters: list[dict[str, Any]] | tuple[dict[str, Any], ...], **kwargs: Any) -> tuple[str, dict[str, Any]]: self.filters = list(relation_filters); return self.build()
    def build_candidate_page_query(self, **kwargs: Any) -> tuple[str, dict[str, Any]]: return self.build()
    def build_eval_query(self, end_user_ids: list[str], **kwargs: Any) -> tuple[str, dict[str, Any]]: self.params["user_ids"] = tuple(end_user_ids); return f"SELECT user_id, count() AS eval_count FROM scores AS sc JOIN {self.TABLE} AS s ON s.trace_id = sc.trace_id WHERE {self.project_predicate('s')} AND s.user_id IN {{user_ids:Array(String)}} GROUP BY user_id", dict(self.params)
    @staticmethod
    def format_rows(rows: list[dict[str, Any]]) -> dict[str, Any]: return {"results": rows, "count": len(rows)}
    def supports_candidate_first_page(self) -> bool: return True


UserListQueryBuilderV2 = UserListQueryBuilder

__all__ = ["UserListQueryBuilder", "UserListQueryBuilderV2"]
