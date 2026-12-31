"""Trace list and trace-level auxiliary queries for TrajectDB."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from tracer.services.simulation_visibility import marked_row_sql, unmarked_row_sql

from .base import SPAN_TABLE, BaseQueryBuilder, read_columns
from .evals import (
    ANNOTATION_ROW_COLUMNS,
    ANNOTATION_TABLE,
    EVAL_ROW_COLUMNS,
    EVAL_TABLE,
    evals_of_configs_sql,
    id_list,
)
from .filters import TrajectDbFilterCompiler, root_arms, span_filter_arms, union_sql


def _compile(builder: BaseQueryBuilder, filters: list[dict[str, Any]], scope: str) -> list[str]:
    """The filters as arms for ``union_sql``, of spans that all meet ``scope``."""
    return span_filter_arms(filters, builder.params, scope=scope, eval_config_ids=getattr(builder, "project_eval_config_ids", None))


def _page_sql(columns: str, arms: list[str], order: str, builder: BaseQueryBuilder) -> str:
    """One page of ``columns`` in ``order``, terms over ``spans``. An arm gives
    all that the page can need of it."""
    pagination = builder.pagination(builder.page_number, builder.page_size, builder.params)
    if len(arms) == 1:
        return f"SELECT {columns} FROM spans WHERE {arms[0]} ORDER BY {order} {pagination}"
    builder.params["arm_limit"] = (builder.page_number + 1) * builder.page_size
    terms = [term.rsplit(" ", 1) for term in order.split(", ")]
    names = [column.rsplit(" AS ", 1)[-1].strip() for column in split_columns(columns)]
    keys = ", ".join(f"{name} AS order_{n}" for n, (name, _) in enumerate(terms))
    read = union_sql(f"{columns}, {keys}", arms, f"ORDER BY {order} LIMIT {{arm_limit:UInt64}}")
    outer = ", ".join(f"order_{n} {word}" for n, (_, word) in enumerate(terms))
    return f"SELECT {', '.join(names)} FROM ({read}) AS every_arm ORDER BY {outer} {pagination}"


def split_columns(columns: str) -> list[str]:
    """The items of a select list, a comma inside brackets left alone."""
    items, depth = [""], 0
    for char in columns:
        depth += (char == "(") - (char == ")")
        if char == "," and not depth:
            items.append("")
        else:
            items[-1] += char
    return items


def _window(builder: BaseQueryBuilder) -> str:
    return builder.ns_bounds(builder.params, builder.start_date, builder.end_date)


def _simulation_predicate(simulation_filter: str | None) -> str | None:
    """The condition a root span meets, ``None`` for all of them. A trace is a
    simulation when its root span carries the mark."""
    if simulation_filter == "exclude":
        return unmarked_row_sql()
    return marked_row_sql() if simulation_filter == "only" else None


class TraceListQueryBuilder(BaseQueryBuilder):
    TABLE = SPAN_TABLE
    SORT_FIELD_MAP = {"created_at": "start_ns", "start_time": "start_ns", "latency": "duration_ms", "latency_ms": "duration_ms", "cost": "cost_usd", "name": "name", "status": "status", "total_tokens": "total_tokens"}

    def __init__(self, *args: Any, eval_config_ids: list[str] | None = None, annotation_label_ids: list[str] | None = None, project_version_id: str | None = None, search: str | None = None, columns: list[str] | None = None, simulation_filter: str = "include", eval_filter_metadata: dict[str, Any] | None = None, eval_count_mode: bool = False, use_display_trace_name: bool = True, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.eval_config_ids = tuple(eval_config_ids or ())
        self.project_eval_config_ids = eval_config_ids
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

    def _arms(self) -> list[str]:
        scope = f"{self.project_where()} AND {_window(self)}"
        predicates = [scope]
        if simulated := _simulation_predicate(self.simulation_filter):
            predicates.append(simulated)
        if self.project_version_id:
            self.params["project_version_id"] = self.project_version_id
            predicates.append("attributes['project_version_id'] = {project_version_id:String}")
        if self.search:
            self.params["search"] = self.search
            predicates.append("(positionCaseInsensitive(ifNull(trace_name, ''), {search:String}) > 0 OR positionCaseInsensitive(ifNull(name, ''), {search:String}) > 0)")
        shared = " AND ".join(f"({predicate})" for predicate in predicates)
        return [f"{shared} AND ({filters}) AND {root}" for filters in _compile(self, self.filters, scope) for root in root_arms(scope)]

    def build(self, *, include_root_identity: bool = False, root_row_metrics: bool = False) -> tuple[str, dict[str, Any]]:
        metrics = ", cost_usd AS total_cost" if root_row_metrics else ""
        identity = ", span_id AS root_span_id, start_ns AS root_start_ns" if include_root_identity else ""
        order = TrajectDbFilterCompiler(alias="").sort(self.sort_params)
        columns = f"""project_id, trace_id, span_id AS id,
            if(ifNull(trace_name, '') = '', name, trace_name) AS name, name AS span_name,
            status, start_ns, end_ns, duration_ms, cost_usd,
            input_tokens, output_tokens, total_tokens, user_id, session_id, tags,
            {read_columns("cost_unknown, trace_session_id, environment, release, eval_status")}{identity}{metrics}"""
        query = _page_sql(columns, self._arms(), order, self)
        return query, dict(self.params)

    def build_id_query(self, *, created_at_floor: datetime | None = None, created_at_ceiling: datetime | None = None, project_eval_config_ids: tuple[str, ...] | None = None) -> tuple[str, dict[str, Any]]:
        query, params = self.build(include_root_identity=True)
        return f"SELECT project_id, trace_id, id, root_start_ns FROM ({query}) AS roots", params

    def build_content_query(self, trace_ids: list[str], *, root_identities: list[tuple[str, str, str, Any]] | None = None, include_trace_rollup: bool = False, include_trajectory: bool = False) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        params["trace_ids"] = tuple(str(value) for value in trace_ids)
        columns = read_columns("project_id, trace_id, span_id AS id, parent_span_id, name, kind, observation_type, input_text, output_text, input, output, start_ns, end_ns, duration_ms, status, cost_usd, input_tokens, output_tokens, total_tokens")
        return (f"SELECT {columns} FROM {self.TABLE} WHERE {self.project_where()} AND trace_id IN {{trace_ids:Array(String)}} ORDER BY trace_id, start_ns, span_id", params)

    def build_span_attributes_query(self, trace_ids: list[str]) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        params["trace_ids"] = tuple(str(value) for value in trace_ids)
        return (f"SELECT trace_id, span_id AS id, attributes, attributes['attributes_extra'] AS attributes_extra FROM {self.TABLE} WHERE {self.project_where()} AND trace_id IN {{trace_ids:Array(String)}}", params)

    def build_count_query(self, *, root_row_metrics: bool = False, exact: bool = False) -> tuple[str, dict[str, Any]]:
        return f"SELECT count() AS count FROM ({union_sql('span_id', self._arms())}) AS roots", dict(self.params)

    def build_span_count_query(self, trace_ids: list[str]) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        params["trace_ids"] = tuple(trace_ids)
        return f"SELECT trace_id, count() AS span_count FROM {self.TABLE} WHERE {self.project_where()} AND trace_id IN {{trace_ids:Array(String)}} GROUP BY trace_id", params

    def build_eval_query(self, trace_ids: list[str], *, count_mode: bool = False, **_: Any) -> tuple[str, dict[str, Any]]:
        """The evals of the page's traces, of the builder's own eval configs.

        ``("", {})`` without a trace or a config: the eval table names no
        project, so a read without configs would be of every customer's."""
        if not trace_ids or not self.eval_config_ids:
            return "", {}
        params: dict[str, Any] = {"trace_ids": id_list(trace_ids)}
        where = f"{evals_of_configs_sql(self.eval_config_ids, params)} AND trace_id IN {{trace_ids:Array(String)}}"
        if count_mode:
            return f"SELECT trace_id, count() AS eval_count FROM {EVAL_TABLE} WHERE {where} GROUP BY trace_id", params
        return f"SELECT trace_id, {EVAL_ROW_COLUMNS} FROM {EVAL_TABLE} WHERE {where} ORDER BY trace_id, created_ns, score_id", params

    def build_annotation_query(self, trace_ids: list[str], annotation_label_ids: list[str] | None = None, **_: Any) -> tuple[str, dict[str, Any]]:
        labels = id_list(annotation_label_ids or self.annotation_label_ids)
        if not trace_ids or not labels:
            return "", {}
        params = {**self.params, "trace_ids": id_list(trace_ids), "label_ids": labels}
        project = self.project_predicate().replace("project_id", "tracer_project_id", 1)
        return f"SELECT trace_id, observation_span_id AS span_id, {ANNOTATION_ROW_COLUMNS} FROM {ANNOTATION_TABLE} WHERE {project} AND NOT ifNull(deleted, false) AND trace_id IN {{trace_ids:Array(String)}} AND label_id IN {{label_ids:Array(String)}} ORDER BY trace_id, created_ns, score_id", params

    def build_user_id_query(self, trace_ids: list[str], **_: Any) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        params["trace_ids"] = tuple(trace_ids)
        return f"SELECT trace_id, any(user_id) AS user_id FROM {self.TABLE} WHERE {self.project_where()} AND trace_id IN {{trace_ids:Array(String)}} GROUP BY trace_id", params

    def bounded_filter_row_identity(self, row: Mapping[str, Any]) -> tuple[str, str]: return (str(row.get("trace_id", "")), str(row.get("id", row.get("span_id", ""))))
    def bounded_filter_row_order_token(self, row: Mapping[str, Any]) -> tuple[Any, str]: return (row.get("start_ns", 0), str(row.get("id", "")))
    def bounded_filter_page_hydration_identity(self, row: Mapping[str, Any]) -> tuple[str, str]: return self.bounded_filter_row_identity(row)
    # Its filters are on the root, a trace list's on any span, so candidates are
    # not judged here: ``TraceViewListBuilder`` is the trace list.
    def supports_bounded_filter_scan(self) -> bool: return False
    def supports_filter_candidate_seed_page(self) -> bool: return False
    def filter_seed_proves_result_order(self) -> bool: return False
    def filter_candidate_seed_proves_result_order(self) -> bool: return False
    def filter_seed_witness_slack_hours(self) -> int | None: return None
    def pin_filter_seed_witness_slack_hours(self, hours: int | None) -> None: return None


TraceListQueryBuilderV2 = TraceListQueryBuilder

__all__ = ["TraceListQueryBuilder", "TraceListQueryBuilderV2"]
