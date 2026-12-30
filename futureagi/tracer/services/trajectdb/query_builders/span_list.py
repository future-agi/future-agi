"""Span list builder and score/annotation helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .base import BaseQueryBuilder, SPAN_TABLE
from .filters import TrajectDbFilterCompiler
from .trace_list import _compile, _window


class SpanListQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    SORT_FIELD_MAP = {"created_at": "s.start_ns", "start_time": "s.start_ns", "latency": "s.duration_ms", "latency_ms": "s.duration_ms", "cost": "s.cost_usd", "name": "s.name", "status": "s.status", "total_tokens": "s.total_tokens"}

    def __init__(self, *args: Any, end_user_id: str | None = None, eval_config_ids: list[str] | None = None, annotation_label_ids: list[str] | None = None, project_version_id: str | None = None, eval_count_mode: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.end_user_id = end_user_id
        self.eval_config_ids = tuple(eval_config_ids or ())
        self.annotation_label_ids = tuple(annotation_label_ids or ())
        self.project_version_id = project_version_id
        self.eval_count_mode = eval_count_mode

    def parse_time_range(self, filters: list[dict[str, Any]]) -> tuple[datetime, datetime]: return BaseQueryBuilder.parse_time_range(filters, strict=True)

    def _where(self) -> str:
        predicates = [self.project_predicate("s"), "ifNull(s.is_deleted, 0) = 0", _window(self), _compile(self, self.filters)]
        if self.end_user_id:
            self.params["end_user_id"] = self.end_user_id
            predicates.append("s.user_id = {end_user_id:String}")
        if self.project_version_id:
            self.params["project_version_id"] = self.project_version_id
            predicates.append("s.project_version_id = {project_version_id:String}")
        return " AND ".join(f"({item})" for item in predicates)

    def build(self, since: Any = None) -> tuple[str, dict[str, Any]]:
        order = TrajectDbFilterCompiler().sort(self.sort_params)
        return f"SELECT s.project_id, s.trace_id, s.span_id AS id, s.span_id, s.parent_span_id, s.name, s.kind, s.observation_type, s.service_name, s.status, s.start_ns, s.end_ns, s.duration_ms, s.ttft_ms, s.cost_usd AS cost, s.cost_unknown, s.input_tokens, s.output_tokens, s.total_tokens, s.input_text, s.output_text, s.input, s.output, s.user_id, s.session_id, s.trace_session_id, s.environment, s.release, s.eval_status, s.attributes, s.attributes_extra, s.tags FROM {self.TABLE} AS s WHERE {self._where()} ORDER BY {order} {self.pagination(self.page_number, self.page_size, self.params)}", dict(self.params)

    def build_id_query(self, *, limit: int | None = None, created_at_floor: datetime | None = None, created_at_ceiling: datetime | None = None, resolved_candidate_spans_table: str | None = None, observation_types: tuple[str, ...] = (), project_eval_config_ids: tuple[str, ...] | None = None) -> tuple[str, dict[str, Any]]:
        query, params = self.build(); return f"SELECT project_id, trace_id, id, start_ns FROM ({query}) AS page", params

    def build_content_query(self, span_ids: list[str], *, span_identities: list[tuple[str, str, str, Any]] | None = None, include_trajectory: bool = False) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["span_ids"] = tuple(span_ids)
        return f"SELECT project_id, trace_id, span_id AS id, parent_span_id, name, kind, observation_type, input_text, output_text, input, output, start_ns, end_ns, duration_ms, status, cost_usd, input_tokens, output_tokens, total_tokens FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND span_id IN {{span_ids:Array(String)}} AND ifNull(s.is_deleted, 0) = 0 ORDER BY start_ns, span_id", params

    def build_count_query(self) -> tuple[str, dict[str, Any]]: return f"SELECT count() AS count FROM {self.TABLE} AS s WHERE {self._where()}", dict(self.params)

    def build_eval_query(self, span_ids: list[str], created_after: Any = None, *, count_mode: bool = False, **_: Any) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["span_ids"] = tuple(span_ids); fields = "count() AS eval_count" if count_mode else "score_id, trace_id, span_id, name, value_num, value_bool, value_cat, pass, rationale, created_ns"
        return f"SELECT {fields} FROM scores WHERE {self.project_predicate()} AND span_id IN {{span_ids:Array(String)}} GROUP BY span_id", params

    def build_annotation_query(self, span_ids: list[str], created_after: Any = None, annotation_label_ids: list[str] | None = None, **_: Any) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["span_ids"] = tuple(span_ids)
        return f"SELECT score_id, trace_id, span_id, name, value_num, value_bool, value_cat, rationale, created_ns FROM scores WHERE {self.project_predicate()} AND span_id IN {{span_ids:Array(String)}} AND source = 'annotation'", params

    def bounded_filter_row_identity(self, row: Mapping[str, Any]) -> tuple[str, str]: return str(row.get("trace_id", "")), str(row.get("id", row.get("span_id", "")))
    def bounded_filter_row_order_token(self, row: Mapping[str, Any]) -> tuple[Any, str]: return row.get("start_ns", 0), str(row.get("id", ""))
    def supports_bounded_filter_scan(self) -> bool: return True
    def supports_filter_candidate_seed_page(self) -> bool: return True
    def filter_candidate_seed_proves_result_order(self) -> bool: return True
    def recommended_filter_seed_batch_size(self) -> int: return self.page_size
    def recommended_filter_classify_batch_size(self) -> int: return self.page_size
    def recommended_filter_max_query_count(self) -> int | None: return None
    def build_filter_candidate_seed_page(self, **kwargs: Any) -> tuple[str, dict[str, Any]]: return self.build()
    def build_filter_seed_page(self, **kwargs: Any) -> tuple[str, dict[str, Any]]: return self.build()
    def build_filter_match_query(self, candidate_ids: list[str], **kwargs: Any) -> tuple[str, dict[str, Any]]: return self.build_content_query(candidate_ids)
    def build_filter_match_query_from_seed_rows(self, candidate_rows: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]: return self.build_filter_match_query([str(row.get("id", row.get("span_id", ""))) for row in candidate_rows])
    def build_filter_navigation_target_query(self, *, target_id: str, result_limit: int = 2) -> tuple[str, dict[str, Any]]:
        self.params["target_id"] = target_id; self.params["target_limit"] = result_limit
        return f"SELECT span_id AS id, start_ns FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND span_id = {{target_id:String}} LIMIT {{target_limit:UInt64}}", dict(self.params)


SpanListQueryBuilderV2 = SpanListQueryBuilder

__all__ = ["SpanListQueryBuilder", "SpanListQueryBuilderV2"]
