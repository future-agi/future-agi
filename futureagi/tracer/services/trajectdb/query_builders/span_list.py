"""Span list builder and score/annotation helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .base import SPAN_TABLE, BaseQueryBuilder, read_columns
from .evals import (
    ANNOTATION_ROW_COLUMNS,
    ANNOTATION_TABLE,
    EVAL_ROW_COLUMNS,
    EVAL_TABLE,
    evals_of_configs_sql,
    id_list,
)
from .filters import TrajectDbFilterCompiler, union_sql
from .merged_ids import USER_REMAP, every_id_sql, stored_id
from .session_list import _seed_bounds
from .trace_list import _compile, _page_sql, _window

_CONTENT_COLUMNS = "project_id, trace_id, span_id AS id, parent_span_id, name, kind, observation_type, input_text, output_text, input, output, start_ns, end_ns, duration_ms, status, cost_usd, input_tokens, output_tokens, total_tokens"
_IDENTITY_COLUMNS = "project_id, trace_id, span_id AS id, span_id, name, status, start_ns, end_ns, duration_ms"


class SpanListQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    SORT_FIELD_MAP = {"created_at": "start_ns", "start_time": "start_ns", "latency": "duration_ms", "latency_ms": "duration_ms", "cost": "cost_usd", "name": "name", "status": "status", "total_tokens": "total_tokens"}

    def __init__(self, *args: Any, end_user_id: str | None = None, eval_config_ids: list[str] | None = None, annotation_label_ids: list[str] | None = None, project_version_id: str | None = None, eval_count_mode: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.end_user_id = end_user_id
        self.eval_config_ids = tuple(eval_config_ids or ())
        self.project_eval_config_ids = eval_config_ids
        self.annotation_label_ids = tuple(annotation_label_ids or ())
        self.project_version_id = project_version_id
        self.eval_count_mode = eval_count_mode

    def parse_time_range(self, filters: list[dict[str, Any]]) -> tuple[datetime, datetime]: return BaseQueryBuilder.parse_time_range(filters, strict=True)

    def _arms(self, *extra: str, windowed: bool = True) -> list[str]:
        scope = f"{self.project_where()} AND {_window(self)}" if windowed else self.project_where()
        predicates = [scope]
        if self.end_user_id is not None:
            self.params["end_user_ids"] = [stored_id(self.end_user_id)]
            predicates.append("user_id != '' AND user_id IN " + every_id_sql(USER_REMAP, "{end_user_ids:Array(String)}"))
        if self.project_version_id:
            self.params["project_version_id"] = self.project_version_id
            predicates.append("attributes['project_version_id'] = {project_version_id:String}")
        shared = " AND ".join(f"({item})" for item in (*predicates, *extra))
        return [f"{shared} AND ({filters})" for filters in _compile(self, self.filters, scope)]

    def build(self, since: Any = None) -> tuple[str, dict[str, Any]]:
        order = TrajectDbFilterCompiler(alias="").sort(self.sort_params)
        columns = read_columns("project_id, trace_id, span_id AS id, span_id, parent_span_id, name, kind, observation_type, service_name, status, start_ns, end_ns, duration_ms, ttft_ms, cost_usd AS cost, cost_unknown, input_tokens, output_tokens, total_tokens, input_text, output_text, input, output, user_id, session_id, trace_session_id, environment, release, eval_status, attributes, attributes_extra, tags")
        return _page_sql(columns, self._arms(), order, self), dict(self.params)

    def build_id_query(self, *, limit: int | None = None, created_at_floor: datetime | None = None, created_at_ceiling: datetime | None = None, resolved_candidate_spans_table: str | None = None, observation_types: tuple[str, ...] = (), project_eval_config_ids: tuple[str, ...] | None = None) -> tuple[str, dict[str, Any]]:
        query, params = self.build()
        return f"SELECT project_id, trace_id, id, start_ns FROM ({query}) AS page", params

    def build_content_query(self, span_ids: list[str], *, span_identities: list[tuple[str, str, str, Any]] | None = None, include_trajectory: bool = False) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        params["span_ids"] = tuple(span_ids)
        return f"SELECT {read_columns(_CONTENT_COLUMNS)} FROM {self.TABLE} WHERE {self.project_where()} AND span_id IN {{span_ids:Array(String)}} ORDER BY start_ns, span_id", params

    def build_count_query(self) -> tuple[str, dict[str, Any]]: return f"SELECT count() AS count FROM ({union_sql('span_id', self._arms())}) AS listed", dict(self.params)

    def build_eval_query(self, span_ids: list[str], created_after: Any = None, *, count_mode: bool = False, **_: Any) -> tuple[str, dict[str, Any]]:
        """As ``TraceListQueryBuilder.build_eval_query``, for a page of spans."""
        if not span_ids or not self.eval_config_ids:
            return "", {}
        params: dict[str, Any] = {"span_ids": id_list(span_ids)}
        where = f"{evals_of_configs_sql(self.eval_config_ids, params)} AND observation_span_id IN {{span_ids:Array(String)}}"
        if count_mode:
            return f"SELECT trace_id, observation_span_id AS span_id, count() AS eval_count FROM {EVAL_TABLE} WHERE {where} GROUP BY trace_id, span_id", params
        return f"SELECT trace_id, observation_span_id AS span_id, {EVAL_ROW_COLUMNS} FROM {EVAL_TABLE} WHERE {where} ORDER BY span_id, created_ns, score_id", params

    def build_annotation_query(self, span_ids: list[str], created_after: Any = None, annotation_label_ids: list[str] | None = None, **_: Any) -> tuple[str, dict[str, Any]]:
        labels = id_list(annotation_label_ids or self.annotation_label_ids)
        if not span_ids or not labels:
            return "", {}
        params = {**self.params, "span_ids": id_list(span_ids), "label_ids": labels}
        project = self.project_predicate().replace("project_id", "tracer_project_id", 1)
        return f"SELECT trace_id, observation_span_id AS span_id, {ANNOTATION_ROW_COLUMNS} FROM {ANNOTATION_TABLE} WHERE {project} AND NOT ifNull(deleted, false) AND observation_span_id IN {{span_ids:Array(String)}} AND label_id IN {{label_ids:Array(String)}} ORDER BY span_id, created_ns, score_id", params

    def bounded_filter_row_identity(self, row: Mapping[str, Any]) -> tuple[str, str]: return str(row.get("trace_id", "")), str(row.get("id", row.get("span_id", "")))
    def bounded_filter_row_order_token(self, row: Mapping[str, Any]) -> tuple[Any, str]: return row.get("start_ns", 0), str(row.get("id", ""))
    def supports_bounded_filter_scan(self) -> bool: return True
    def supports_filter_candidate_seed_page(self) -> bool: return True
    def filter_candidate_seed_proves_result_order(self) -> bool: return True
    def recommended_filter_seed_batch_size(self) -> int: return self.page_size
    def recommended_filter_classify_batch_size(self) -> int: return self.page_size
    def recommended_filter_max_query_count(self) -> int | None: return None
    def build_filter_seed_page(self, *, slice_start: Any = None, slice_end: Any = None, limit: int | None = None, before_start_time: Any = None, before_id: str | None = None, direction: str = "older") -> tuple[str, dict[str, Any]]:
        """The spans that meet the filters and start in ``[slice_start,
        slice_end)``, newest first, after the last row of the page before."""
        if direction != "older":
            raise ValueError("a seed page goes to older spans")
        bounds = _seed_bounds(self.params, "start_ns", "span_id", slice_start, slice_end, before_start_time, before_id)
        self.params["seed_limit"] = int(limit or self.page_size)
        cut = "ORDER BY start_ns DESC, span_id DESC LIMIT {seed_limit:UInt64}"
        return f"SELECT * FROM ({union_sql(_IDENTITY_COLUMNS, self._arms(bounds), cut)}) AS listed {cut}", dict(self.params)

    build_filter_candidate_seed_page = build_filter_seed_page

    def build_filter_match_query(self, candidate_ids: list[str], *, candidate_full_state: bool = False) -> tuple[str, dict[str, Any]]:
        """Those of ``candidate_ids`` that meet every filter.

        ``candidate_full_state`` leaves the default window out: only a filter
        sets the time."""
        ids = [str(value) for value in dict.fromkeys(candidate_ids) if value]
        if not ids:
            return "", {}
        self.params["candidate_ids"] = ids
        windowed = not candidate_full_state or any(map(self.is_datetime_filter, self.filters))
        arms = self._arms("span_id IN {candidate_ids:Array(String)}", windowed=windowed)
        return f"SELECT * FROM ({union_sql(_IDENTITY_COLUMNS, arms)}) AS listed ORDER BY start_ns DESC, span_id DESC", dict(self.params)

    def build_filter_match_query_from_seed_rows(self, candidate_rows: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        """As above, of the very spans the rows name: two traces can hold the
        same span id."""
        pairs = [f"{trace} {span}" for trace, span in map(self.bounded_filter_row_identity, candidate_rows)]
        query, params = self.build_filter_match_query([str(row.get("id", row.get("span_id", ""))) for row in candidate_rows])
        if not query:
            return query, params
        return f"SELECT * FROM ({query}) AS matched WHERE concat(trace_id, ' ', id) IN {{candidate_pairs:Array(String)}} ORDER BY start_ns DESC, id DESC", {**params, "candidate_pairs": pairs}

    def build_filter_navigation_target_query(self, *, target_id: str, result_limit: int = 2) -> tuple[str, dict[str, Any]]:
        self.params["target_id"] = target_id
        self.params["target_limit"] = result_limit
        return f"SELECT span_id AS id, start_ns FROM {self.TABLE} WHERE {self.project_where()} AND span_id = {{target_id:String}} LIMIT {{target_limit:UInt64}}", dict(self.params)


SpanListQueryBuilderV2 = SpanListQueryBuilder

__all__ = ["SpanListQueryBuilder", "SpanListQueryBuilderV2"]
