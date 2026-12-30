"""Evaluation metric time series from the mirrored eval rows.

A point counts completed rows with a usable output, as the change explanations
do (``why_events.EVAL_COUNTED``), and is a percentage.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from .base import BaseQueryBuilder, datetime_to_ns
from .dashboard_base import bucket_sql
from .evals import matching_targets_sql, project_evals_sql
from .why_events import EVAL_COUNTED, EVAL_ROW_VALUES, eval_rows_sql, eval_window_sql

SCORE = "SCORE"
PASS_FAIL = "PASS_FAIL"
CHOICES = "CHOICES"


def normalize_eval_output_type(value: Any) -> str:
    """Map persisted and model aliases to the query builder's canonical values.

    ``EvalTemplate.config["output"]`` stores the model-facing spellings
    (``score``, ``Pass/Fail`` and ``choices``), while older callers supplied
    the uppercase query constants.
    """
    token = str(value or SCORE).strip().upper()
    token = token.replace("/", "_").replace("-", "_").replace(" ", "_")
    while "__" in token:
        token = token.replace("__", "_")
    aliases = {
        "SCORE": SCORE,
        "FLOAT": SCORE,
        "PASS_FAIL": PASS_FAIL,
        "PASSFAIL": PASS_FAIL,
        "BOOL": PASS_FAIL,
        "BOOLEAN": PASS_FAIL,
        "CHOICE": CHOICES,
        "CHOICES": CHOICES,
        "STR_LIST": CHOICES,
    }
    return aliases.get(token, SCORE)


def selected_pass_fail_value(value: Any) -> bool:
    """The Pass/Fail verdict a graph selection asks for; no selection is pass."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "failed", "fail", "no", "0"}
    return True


class EvalMetricsRawQueryBuilder(BaseQueryBuilder):
    """One eval config of the project over time.

    ``time_bucket``, ``value`` and ``sample_count``: a point per bucket, and for
    a choices eval one per label, whose ``value`` is the label.
    """

    def __init__(self, custom_eval_config_id: str, project_id: str, start_date: datetime | None = None, end_date: datetime | None = None, interval: str = "hour", eval_output_type: str = SCORE, eval_name: str = "", choices: list[str] | None = None, use_preaggregated: bool = False, filters: list[dict] | None = None, pass_fail_value: Any = True, observe_type: str = "trace", **kwargs: Any) -> None:
        super().__init__(project_id, filters=filters, **kwargs)
        self.custom_eval_config_id = custom_eval_config_id
        if start_date or end_date or not any(self.is_datetime_filter(item) for item in self.filters):
            self.start_date = start_date or datetime.now(UTC) - timedelta(days=7)
            self.end_date = end_date or datetime.now(UTC)
        self.interval = interval
        self.observe_type = observe_type
        self.eval_output_type = normalize_eval_output_type(eval_output_type)
        self.eval_name = eval_name
        self.choices = choices or []
        self.pass_fail_value = selected_pass_fail_value(pass_fail_value)

    def build(self) -> tuple[str, dict[str, Any]]:
        params = {
            **self.params,
            "config_id": str(self.custom_eval_config_id or ""),
            "start_ns": datetime_to_ns(self.start_date),
            "end_ns": datetime_to_ns(self.end_date),
        }
        rows = project_evals_sql(eval_rows_sql(eval_window_sql()), self.project_predicate())
        chosen = matching_targets_sql(self, params, spans=self.observe_type == "span", trace="eval_trace", span="eval_span", session="eval_session")
        bucket = bucket_sql(self.interval, "created_ns")
        if self.eval_output_type == CHOICES:
            return f"""SELECT {bucket} AS time_bucket, label AS value, count() AS sample_count
            FROM (
                SELECT created_ns, arrayJoin(if(
                    notEmpty(JSONExtract(ifNull(output_str_list, '[]'), 'Array(String)')),
                    JSONExtract(ifNull(output_str_list, '[]'), 'Array(String)'),
                    [ifNull(output_str, '')])) AS label
                FROM {rows} AS scored WHERE row_completed AND {chosen}
            ) AS labels
            WHERE label != ''
            GROUP BY time_bucket, value ORDER BY time_bucket, value""", params
        value = EVAL_ROW_VALUES[self.eval_output_type]
        if self.eval_output_type == PASS_FAIL and not self.pass_fail_value:
            value = "if(output_bool, 0.0, 100.0)"
        return f"""SELECT {bucket} AS time_bucket, avg({value}) AS value, count() AS sample_count
        FROM {rows} AS scored
        WHERE {EVAL_COUNTED[self.eval_output_type]} AND {chosen}
        GROUP BY time_bucket ORDER BY time_bucket""", params

    def format_result(self, rows: list[tuple], columns: list[str]) -> dict[str, Any] | list[dict[str, Any]]:
        data = [dict(zip(columns, row, strict=False)) for row in rows]
        if self.eval_output_type == CHOICES:
            return data
        return {"name": self.eval_name, "id": self.custom_eval_config_id, "data": data}


class EvalMetricsQueryBuilder(EvalMetricsRawQueryBuilder):
    pass


EvalMetricsQueryBuilderV2 = EvalMetricsQueryBuilder

__all__ = ["CHOICES", "PASS_FAIL", "SCORE", "EvalMetricsQueryBuilder", "EvalMetricsQueryBuilderV2", "EvalMetricsRawQueryBuilder", "normalize_eval_output_type", "selected_pass_fail_value"]
