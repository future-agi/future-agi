"""Trace list and trace-level auxiliary queries for TrajectDB."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .base import BaseQueryBuilder, SPAN_TABLE
from .filters import TrajectDbFilterCompiler


def _compile(builder: BaseQueryBuilder, filters: list[dict[str, Any]], *, alias: str = "s") -> str:
    compiler = TrajectDbFilterCompiler(alias=alias)
    predicate, values = compiler.compile(filters)
    builder.params.update(values)
    return predicate


def _window(builder: BaseQueryBuilder, alias: str = "s") -> str:
    builder.params["window_start_ns"] = int(builder.start_date.timestamp() * 1_000_000_000)
    builder.params["window_end_ns"] = int(builder.end_date.timestamp() * 1_000_000_000)
    return f"{alias}.start_ns >= {{window_start_ns:Int64}} AND {alias}.start_ns < {{window_end_ns:Int64}}"


class TraceListQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    SORT_FIELD_MAP = {"created_at": "s.start_ns", "start_time": "s.start_ns", "latency": "s.duration_ms", "latency_ms": "s.duration_ms", "cost": "s.cost_usd", "name": "s.name", "status": "s.status", "total_tokens": "s.total_tokens"}

    def __init__(self, *args: Any, eval_config_ids: list[str] | None = None, annotation_label_ids: list[str] | None = None, project_version_id: str | None = None, search: str | None = None, columns: list[str] | None = None, simulation_filter: str = "include", eval_filter_metadata: dict[str, Any] | None = None, eval_count_mode: bool = False, use_display_trace_name: bool = True, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.eval_config_ids = tuple(eval_config_ids or ())
        self.annotation_label_ids = tuple(annotation_label_ids or ())
        self.project_version_id = project_version_id
        self.search = search.strip() if search else None
        self.columns = columns
        self.simulation_filter = simulation_filter
        self.eval_filter_metadata = eval_filter_metadata
        self.eval_count_mode = eval_count_mode
        self.use_display_trace_name = use_display_trace_name

    def parse_time_range(self, filters: list[dict[str, Any]]) -> tuple[datetime, datetime]:
        return BaseQueryBuilder.parse_time_range(filters, strict=True)

    def _where(self) -> str:
        predicates = [self.project_predicate("s"), "ifNull(s.is_deleted, 0) = 0", "ifNull(s.parent_span_id, '') = ''", _window(self)]
        predicates.append(_compile(self, self.filters))
        if self.project_version_id:
            self.params["project_version_id"] = self.project_version_id
            predicates.append("s.project_version_id = {project_version_id:String}")
        if self.search:
            self.params["search"] = self.search
            predicates.append("(positionCaseInsensitive(ifNull(s.trace_name, ''), {search:String}) > 0 OR positionCaseInsensitive(ifNull(s.name, ''), {search:String}) > 0)")
        return " AND ".join(f"({predicate})" for predicate in predicates)

    def build(self, *, include_root_identity: bool = False, root_row_metrics: bool = False) -> tuple[str, dict[str, Any]]:
        metrics = ", sum(ifNull(s.input_tokens, 0) + ifNull(s.output_tokens, 0)) AS total_tokens, sumKahan(ifNull(s.cost_usd, 0)) AS total_cost" if root_row_metrics else ""
        identity = ", s.span_id AS root_span_id, s.start_ns AS root_start_ns" if include_root_identity else ""
        order = TrajectDbFilterCompiler().sort(self.sort_params).replace("s.", "") if self.sort_params else "s.start_ns DESC, s.trace_id DESC"
        query = f"""SELECT s.project_id, s.trace_id, s.span_id AS id,
            ifNull(s.trace_name, s.name) AS name, s.name AS span_name,
            s.status, s.start_ns, s.end_ns, s.duration_ms, s.cost_usd,
            s.cost_unknown, s.input_tokens, s.output_tokens, s.total_tokens,
            s.user_id, s.session_id, s.trace_session_id, s.environment, s.release,
            s.eval_status, s.tags{identity}{metrics}
        FROM {self.TABLE} AS s
        WHERE {self._where()}
        ORDER BY {order}
        {self.pagination(self.page_number, self.page_size, self.params)}"""
        return query, dict(self.params)

    def build_id_query(self, *, created_at_floor: datetime | None = None, created_at_ceiling: datetime | None = None, project_eval_config_ids: tuple[str, ...] | None = None) -> tuple[str, dict[str, Any]]:
        query, params = self.build(include_root_identity=True)
        return f"SELECT project_id, trace_id, id, root_start_ns FROM ({query}) AS roots", params

    def build_content_query(self, trace_ids: list[str], *, root_identities: list[tuple[str, str, str, Any]] | None = None, include_trace_rollup: bool = False, include_trajectory: bool = False) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        params["trace_ids"] = tuple(str(value) for value in trace_ids)
        return (f"SELECT project_id, trace_id, span_id AS id, parent_span_id, name, kind, observation_type, input_text, output_text, input, output, start_ns, end_ns, duration_ms, status, cost_usd, input_tokens, output_tokens, total_tokens FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND s.trace_id IN {{trace_ids:Array(String)}} AND ifNull(s.is_deleted, 0) = 0 ORDER BY s.trace_id, s.start_ns, s.span_id", params)

    def build_span_attributes_query(self, trace_ids: list[str]) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        params["trace_ids"] = tuple(str(value) for value in trace_ids)
        return (f"SELECT trace_id, span_id AS id, attributes, attributes_extra FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND s.trace_id IN {{trace_ids:Array(String)}} AND ifNull(s.is_deleted, 0) = 0", params)

    def build_count_query(self, *, root_row_metrics: bool = False, exact: bool = False) -> tuple[str, dict[str, Any]]:
        return f"SELECT count() AS count FROM {self.TABLE} AS s WHERE {self._where()}", dict(self.params)

    def build_span_count_query(self, trace_ids: list[str]) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["trace_ids"] = tuple(trace_ids)
        return f"SELECT trace_id, count() AS span_count FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND s.trace_id IN {{trace_ids:Array(String)}} AND ifNull(s.is_deleted, 0) = 0 GROUP BY trace_id", params

    def build_eval_query(self, trace_ids: list[str], *, count_mode: bool = False, **_: Any) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["trace_ids"] = tuple(trace_ids)
        extra = "count() AS eval_count" if count_mode else "score_id, name, value_num, value_bool, value_cat, pass, rationale, created_ns"
        return f"SELECT trace_id, {extra} FROM {self.SCORE_TABLE if hasattr(self, 'SCORE_TABLE') else 'scores'} WHERE project_id IN {{project_ids:Array(String)}} AND trace_id IN {{trace_ids:Array(String)}} GROUP BY trace_id" if self.project_ids else f"SELECT trace_id, {extra} FROM scores WHERE project_id = {{project_id:String}} AND trace_id IN {{trace_ids:Array(String)}}", params

    def build_annotation_query(self, trace_ids: list[str], annotation_label_ids: list[str] | None = None, **_: Any) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["trace_ids"] = tuple(trace_ids)
        return f"SELECT trace_id, span_id, name, value_num, value_bool, value_cat, rationale, created_ns FROM scores WHERE {self.project_predicate()} AND trace_id IN {{trace_ids:Array(String)}} AND source = 'annotation'", params

    def build_user_id_query(self, trace_ids: list[str], **_: Any) -> tuple[str, dict[str, Any]]:
        params = dict(self.params); params["trace_ids"] = tuple(trace_ids)
        return f"SELECT trace_id, any(user_id) AS user_id FROM {self.TABLE} AS s WHERE {self.project_predicate('s')} AND trace_id IN {{trace_ids:Array(String)}} AND ifNull(s.is_deleted, 0) = 0 GROUP BY trace_id", params

    def bounded_filter_row_identity(self, row: Mapping[str, Any]) -> tuple[str, str]: return (str(row.get("trace_id", "")), str(row.get("id", row.get("span_id", ""))))
    def bounded_filter_row_order_token(self, row: Mapping[str, Any]) -> tuple[Any, str]: return (row.get("start_ns", 0), str(row.get("id", "")))
    def bounded_filter_page_hydration_identity(self, row: Mapping[str, Any]) -> tuple[str, str]: return self.bounded_filter_row_identity(row)
    def supports_bounded_filter_scan(self) -> bool: return True
    def supports_filter_candidate_seed_page(self) -> bool: return True
    def filter_seed_proves_result_order(self) -> bool: return True
    def filter_candidate_seed_proves_result_order(self) -> bool: return True
    def filter_seed_witness_slack_hours(self) -> int | None: return None
    def pin_filter_seed_witness_slack_hours(self, hours: int | None) -> None: return None


TraceListQueryBuilderV2 = TraceListQueryBuilder

__all__ = ["TraceListQueryBuilder", "TraceListQueryBuilderV2"]
