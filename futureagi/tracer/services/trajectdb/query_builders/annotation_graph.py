"""Annotations of a project over time, from the mirrored ``model_hub_score``.

Annotations are not evals: Postgres keeps them in ``model_hub_score``, with the
project in ``tracer_project_id`` and the value as JSON.
"""

from __future__ import annotations

from typing import Any

from .base import BaseQueryBuilder, datetime_to_ns
from .dashboard_base import bucket_sql
from .evals import ANNOTATION_TABLE, matching_targets_sql
from .expressions import annotation_numeric_value_expr
from .why_events import _eval_time_sql

_UP, _DOWN = (f"JSONExtractString(ifNull(value, ''), 'value') = '{word}'" for word in ("up", "down"))


class AnnotationGraphQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, annotation_id: str | None = None, annotation_name: str = "", start_date: Any = None, end_date: Any = None, interval: str = "day", output_type: str = "float", value: Any = None, filters: list[dict[str, Any]] | None = None, observe_type: str = "trace", annotation_label_id: str | None = None, score_name: str | None = None, targets: tuple[str, dict[str, Any]] | None = None, **kwargs: Any) -> None:
        """``targets`` is a statement of the ids of the traces to keep to, or of
        the spans when ``observe_type`` is ``span``, with its parameters.
        Without it the filters choose them."""
        if annotation_label_id is not None and annotation_id is None:
            annotation_id = annotation_label_id
        if isinstance(annotation_id, list) and filters is None:
            filters, annotation_id = annotation_id, None
        super().__init__(project_id, filters=filters, **kwargs)
        self.targets = targets
        if start_date is not None:
            self.start_date = start_date
        if end_date is not None:
            self.end_date = end_date
        self.annotation_id = annotation_id or score_name or ""
        self.annotation_name = annotation_name or "Unknown"
        self.interval, self.output_type, self.value, self.observe_type = interval, output_type, value, observe_type

    def _value(self, params: dict[str, Any]) -> str:
        """A number: its mean; up or down, or one choice: its share in percent;
        text: how many."""
        if self.output_type == "bool":
            wanted = self.value.lower() == "true" if isinstance(self.value, str) else self.value is not False
            return f"avg(if({_UP if wanted else _DOWN}, 100.0, 0.0))"
        if self.output_type == "str_list" and self.value:
            params["choice"] = str(self.value)
            return "avg(if(indexOf(ifNull(JSONExtract(ifNull(value, ''), 'selected', 'Array(String)'), []), {choice:String}) > 0, 100.0, 0.0))"
        if self.output_type in {"text", "str_list"}:
            return "count()"
        return f"avg({annotation_numeric_value_expr(nullable=True)})"

    def _targeted(self, params: dict[str, Any]) -> str:
        on_spans = self.observe_type == "span"
        if self.targets is None:
            return matching_targets_sql(self, params, spans=on_spans, trace="trace_id", span="observation_span_id", session="trace_session_id")
        sql, values = self.targets
        params.update(values)
        if on_spans:
            return f"ifNull(observation_span_id, '') != '' AND observation_span_id IN ({sql})"
        of_span = f"SELECT span_id FROM spans WHERE {self.project_where()} AND trace_id IN ({sql}) GROUP BY span_id"
        return f"(ifNull(trace_id, '') != '' AND trace_id IN ({sql}) OR ifNull(observation_span_id, '') != '' AND observation_span_id IN ({of_span}))"

    def build(self) -> tuple[str, dict[str, Any]]:
        params = {
            **self.params,
            "start_ns": datetime_to_ns(self.start_date),
            "end_ns": datetime_to_ns(self.end_date),
        }
        project = self.project_predicate().replace("project_id", "tracer_project_id", 1)
        conditions = [project, "NOT ifNull(deleted, false)"]
        conditions.append(self._targeted(params))
        if self.annotation_id:
            params["label_id"] = str(self.annotation_id)
            conditions.append("label_id = {label_id:String}")
        return f"""SELECT {bucket_sql(self.interval, "created_ns")} AS time_bucket, label_id AS annotation,
            {self._value(params)} AS value, count() AS count,
            countIf({_UP}) AS pass_count, countIf({_DOWN}) AS fail_count
        FROM (
            SELECT label_id, value, {_eval_time_sql("created_at")} AS created_ns
            FROM {ANNOTATION_TABLE} WHERE {" AND ".join(conditions)}
        ) AS notes
        WHERE created_ns >= {{start_ns:Int64}} AND created_ns < {{end_ns:Int64}}
        GROUP BY time_bucket, annotation ORDER BY time_bucket, annotation""", params

    def format_result(self, rows: list[tuple], columns: list[str]) -> list[dict[str, Any]]:
        return [dict(zip(columns, row, strict=False)) for row in rows]


AnnotationGraphQueryBuilderV2 = AnnotationGraphQueryBuilder

__all__ = ["AnnotationGraphQueryBuilder", "AnnotationGraphQueryBuilderV2"]
