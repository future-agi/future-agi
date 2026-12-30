"""Session list builder backed by direct span aggregation."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from .base import BaseQueryBuilder, SPAN_TABLE
from .filters import TrajectDbFilterCompiler
from .trace_list import _compile, _window


class ResolvedSpanSource(str, Enum):
    SPANS = "spans"
    CURATED = "curated_trace_sessions"


class SessionListQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    SESSION_USAGE_FILTER_COLUMNS = frozenset({"total_cost", "total_tokens"})

    @classmethod
    def is_sortable_column(cls, column_id: str | None) -> bool: return column_id in {"created_at", "start_time", "last_active", "total_cost", "total_tokens", "num_traces"}
    @classmethod
    def filters_need_session_usage(cls, filters: list[dict[str, Any]]) -> bool: return any(str(item.get("column_id") or item.get("columnId")) in cls.SESSION_USAGE_FILTER_COLUMNS for item in filters)

    def __init__(self, *args: Any, eval_config_ids: list[str] | None = None, annotation_label_ids: list[str] | None = None, eval_filter_metadata: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.eval_config_ids = tuple(eval_config_ids or ())
        self.annotation_label_ids = tuple(annotation_label_ids or ())
        self.eval_filter_metadata = eval_filter_metadata

    def parse_time_range(self, filters: list[dict[str, Any]]) -> tuple[datetime, datetime]: return BaseQueryBuilder.parse_time_range(filters, strict=True)
    def _where(self) -> str: return " AND ".join((self.project_predicate("s"), "ifNull(s.is_deleted, 0) = 0", _window(self), _compile(self, self.filters)))

    def build(self) -> tuple[str, dict[str, Any]]:
        order = "first_seen DESC, session_id DESC"
        if self.sort_params:
            order_map = {"created_at": "first_seen", "start_time": "first_seen", "last_active": "last_active", "total_cost": "total_cost", "total_tokens": "total_tokens", "num_traces": "num_traces"}
            item = self.sort_params[0]; field = order_map.get(str(item.get("column_id") or item.get("columnId")), "first_seen"); direction = str(item.get("order") or item.get("direction") or "desc").upper(); order = f"{field} {'DESC' if direction.startswith('DESC') else 'ASC'}, session_id ASC"
        return f"SELECT s.project_id, s.session_id, s.session_id AS trace_session_id, min(s.start_ns) AS first_seen, max(s.end_ns) AS last_active, uniqExact(s.trace_id) AS num_traces, count() AS num_spans, sum(ifNull(s.input_tokens, 0) + ifNull(s.output_tokens, 0)) AS total_tokens, sumKahan(ifNull(s.cost_usd, 0)) AS total_cost, any(s.user_id) AS end_user_id FROM {self.TABLE} AS s WHERE {self._where()} AND ifNull(s.session_id, '') != '' GROUP BY s.project_id, s.session_id ORDER BY {order} {self.pagination(self.page_number, self.page_size, self.params)}", dict(self.params)

    def build_id_query(self, *, created_at_floor: datetime | None = None, created_at_ceiling: datetime | None = None, project_eval_config_ids: tuple[str, ...] | None = None) -> tuple[str, dict[str, Any]]: query, params = self.build(); return f"SELECT project_id, session_id AS id, first_seen FROM ({query}) AS page", params
    def build_count_query(self) -> tuple[str, dict[str, Any]]: return f"SELECT uniqExact(s.session_id) AS count FROM {self.TABLE} AS s WHERE {self._where()} AND ifNull(s.session_id, '') != ''", dict(self.params)
    def build_filter_candidate_seed_page(self, **kwargs: Any) -> tuple[str, dict[str, Any]]: return self.build()
    def build_filter_seed_page(self, **kwargs: Any) -> tuple[str, dict[str, Any]]: return self.build()
    def build_filter_match_query(self, candidate_ids: list[str], **kwargs: Any) -> tuple[str, dict[str, Any]]: self.params["candidate_ids"] = tuple(candidate_ids); return f"SELECT session_id AS id FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND session_id IN {{candidate_ids:Array(String)}} GROUP BY session_id", dict(self.params)
    def build_page_hydration_query(self, session_ids: list[str]) -> tuple[str, dict[str, Any]]: self.params["session_ids"] = tuple(session_ids); return f"SELECT s.project_id, s.session_id, s.trace_id, s.span_id, s.start_ns, s.end_ns, s.name, s.status, s.input_text, s.output_text FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND s.session_id IN {{session_ids:Array(String)}} ORDER BY s.session_id, s.start_ns", dict(self.params)
    def format_sessions(self, rows: list[tuple], columns: list[str]) -> list[dict[str, Any]]: return [dict(zip(columns, row, strict=False)) for row in rows]
    def supports_bounded_filter_scan(self) -> bool: return True
    def supports_filter_candidate_seed_page(self) -> bool: return True
    def filter_candidate_seed_proves_result_order(self) -> bool: return True
    def candidate_slice_narrows_root_scan(self) -> bool: return True


SessionListQueryBuilderV2 = SessionListQueryBuilder

__all__ = ["ResolvedSpanSource", "SessionListQueryBuilder", "SessionListQueryBuilderV2"]
