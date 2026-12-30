"""Monitor statements: a metric's value, its baseline and its graph.

A rate is a share of 0 to 1, as the alert thresholds are. The value, the mean
and the standard deviation of one metric are taken over the same units, so a
baseline is comparable with the value it judges:

* a rate or a latency over spans, or over sessions or providers,
* a count, a token or a cost total over one bucket of time.

No data is NULL, so that a threshold monitor does not fire on it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .base import BaseQueryBuilder
from .eval_metrics import CHOICES, PASS_FAIL, SCORE, normalize_eval_output_type
from .evals import project_evals_sql
from .filters import span_filters
from .why_events import IS_LLM, IS_TOOL, eval_rows_sql, eval_window_sql, to_ns

_SECOND_NS = 1_000_000_000
_IS_ERROR = "if(status IN ('ERROR', 'error'), 1.0, 0.0)"
_HAS_ERROR = "countIf(status IN ('ERROR', 'error')) > 0"
# metric -> (value of one span, which spans)
_SPAN_UNITS = {
    "error_rates_for_function_calling": (_IS_ERROR, IS_TOOL),
    "llm_api_failure_rates": (_IS_ERROR, IS_LLM),
    "span_response_time": ("duration_ms", ""),
    "llm_response_time": ("duration_ms", IS_LLM),
}
# metric -> (the unit's column, value of one unit)
_GROUP_UNITS = {
    "error_free_session_rates": ("session_id", f"if({_HAS_ERROR}, 0.0, 1.0)"),
    "service_provider_error_rates": ("provider", f"if({_HAS_ERROR}, 1.0, 0.0)"),
}
# metric -> its total over any set of spans
_TOTALS = {
    "count_of_errors": "countIf(status IN ('ERROR', 'error'))",
    "token_usage": "sum(total_tokens)",
    "daily_tokens_spent": "sum(total_tokens)",
    "monthly_tokens_spent": "sum(total_tokens)",
    "daily_cost": "sum(cost_usd)",
}
_EVALS = "evaluation_metrics"
_NO_VALUE = "SELECT NULL AS value"
_NO_STATS = "SELECT NULL AS mean, NULL AS stddev"


def _no_spend_is_null(metric: str) -> str:
    total = _TOTALS[metric]
    return total if metric == "count_of_errors" else f"nullIf({total}, 0)"


class MonitorMetricsQueryBuilder(BaseQueryBuilder):
    def __init__(self, project_id: str, filters: dict | list | None = None, eval_config_id: str | None = None, eval_output_type: str | None = None, threshold_metric_value: str | None = None, provider_error_free: bool = False, **kwargs: Any) -> None:
        super().__init__(project_id, filters=filters if isinstance(filters, list) else [], **kwargs)
        self.raw_filters = filters if isinstance(filters, dict) else {}
        self.eval_config_id = eval_config_id
        self.eval_output_type = eval_output_type
        self.threshold_metric_value = threshold_metric_value
        self.provider_error_free = provider_error_free

    def build(self) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError("Use build_metric_value_query or build_time_series_query")

    # -- what a metric is taken over ----------------------------------------------

    def _spans(self, params: dict[str, Any], start: datetime, end: datetime, *more: str) -> str:
        """The live spans the monitor watches in ``[start, end)``."""
        conditions = [self.project_where(), self.ns_bounds(params, start, end, "monitor"), *filter(None, more)]
        filters = [*self.filters, *(self.raw_filters.get("span_attributes_filters") or [])]
        if filters:
            conditions.append(f"({span_filters(filters, params)})")
        kinds = self.raw_filters.get("observation_type")
        if kinds is not None:
            if not isinstance(kinds, (str, list)):
                raise ValueError(f"Invalid value for observation_type filter: {kinds!r}")
            # An empty list watches nothing.
            params["monitor_observation_types"] = [kinds] if isinstance(kinds, str) else [str(kind) for kind in kinds]
            conditions.append("attributes['observation_type'] IN {monitor_observation_types:Array(String)}")
        return "FROM spans WHERE " + " AND ".join(conditions)

    def _units(self, metric: str, params: dict[str, Any], start: datetime, end: datetime, bucket: str = "") -> str | None:
        """One row per unit of a rate, a latency or an eval, as ``unit``; with
        ``bucket``, an expression over its time, also ``bucket``."""
        at = f"{bucket.format(column='start_ns')} AS bucket, " if bucket else ""
        if metric in _SPAN_UNITS:
            value, kind = _SPAN_UNITS[metric]
            return f"(SELECT {at}{value} AS unit {self._spans(params, start, end, kind)}) AS units"
        if metric in _GROUP_UNITS:
            column, value = _GROUP_UNITS[metric]
            if metric == "service_provider_error_rates" and self.provider_error_free:
                value = f"1.0 - {value}"
            by = f"bucket, {column}" if bucket else column
            spans = self._spans(params, start, end, column + " != ''")
            return f"(SELECT {at}{column}, {value} AS unit {spans} GROUP BY {by}) AS units"
        return self._eval_units(params, start, end, bucket) if metric == _EVALS else None

    def _eval_units(self, params: dict[str, Any], start: datetime, end: datetime, bucket: str) -> str | None:
        if not self.eval_config_id:
            return None
        output = normalize_eval_output_type(self.eval_output_type)
        choice = str(self.threshold_metric_value or "")
        if output == CHOICES and not choice:
            return None
        params.update(config_id=str(self.eval_config_id), start_ns=to_ns(start), end_ns=to_ns(end))
        value, counted = {
            SCORE: ("output_float", "output_float IS NOT NULL AND isFinite(output_float)"),
            PASS_FAIL: (f"if(output_bool = {'true' if choice == 'Passed' else 'false'}, 1.0, 0.0)", "output_bool IS NOT NULL"),
            CHOICES: ("if(indexOf(JSONExtract(ifNull(output_str_list, '[]'), 'Array(String)'), {choice:String}) > 0, 1.0, 0.0)", "1 = 1"),
        }[output]
        if output == CHOICES:
            params["choice"] = choice
        at = f"{bucket.format(column='created_ns')} AS bucket, " if bucket else ""
        rows = project_evals_sql(eval_rows_sql(eval_window_sql()), self.project_predicate())
        return f"(SELECT {at}{value} AS unit FROM {rows} AS scored WHERE row_completed AND {counted}) AS units"

    # -- statements ---------------------------------------------------------------

    def build_metric_value_query(self, metric_type: str, start_time: datetime, end_time: datetime) -> tuple[str, dict[str, Any]]:
        """One row with ``value``."""
        params, metric = dict(self.params), str(metric_type).lower()
        if metric in _TOTALS:
            return f"SELECT {_no_spend_is_null(metric)} AS value {self._spans(params, start_time, end_time)}", params
        units = self._units(metric, params, start_time, end_time)
        return (f"SELECT avg(unit) AS value FROM {units}", params) if units else (_NO_VALUE, dict(self.params))

    def build_historical_stats_query(self, metric_type: str, start_time: datetime, end_time: datetime, interval_kind: str | None = None, bucket_seconds: int | None = None) -> tuple[str, dict[str, Any]]:
        """One row with ``mean`` and ``stddev``, the baseline of an anomaly alert.

        A rate, a latency or an eval: over its units (population deviation). A
        total: over the totals of the buckets (sample deviation, 0 and 0 without
        any). Those are calendar buckets of ``interval_kind``, or, with
        ``bucket_seconds``, whole windows that end at ``end_time`` like the
        window the monitor evaluates; a range shorter than one is widened to it.
        """
        params, metric = dict(self.params), str(metric_type).lower()
        if metric not in _TOTALS:
            units = self._units(metric, params, start_time, end_time)
            if not units:
                return _NO_STATS, dict(self.params)
            return f"SELECT avg(unit) AS mean, stddevPop(unit) AS stddev FROM {units}", params
        if bucket_seconds:
            seconds = int(bucket_seconds)
            end_time = end_time.replace(microsecond=0)
            windows = max(1, int((end_time - start_time).total_seconds()) // seconds)
            start_time = end_time - timedelta(seconds=windows * seconds)
            bucket = f"intDiv({{monitor_end_ns:Int64}} - 1 - start_ns, {seconds * _SECOND_NS})"
        else:
            bucket = self.time_bucket_expr(interval_kind or "hour")
        return f"""SELECT ifNull(avg(bucket_value), 0) AS mean,
            ifNull(stddevSamp(bucket_value), 0) AS stddev
        FROM (
            SELECT {bucket} AS bucket, {_no_spend_is_null(metric)} AS bucket_value
            {self._spans(params, start_time, end_time)} GROUP BY bucket
        ) AS buckets""", params

    def build_time_series_query(self, metric_type: str, start_time: datetime, end_time: datetime, frequency_seconds: int, *, null_on_no_spend: bool = False) -> tuple[str, dict[str, Any]]:
        """``timestamp`` (epoch nanoseconds, start of the bucket) and ``value``."""
        params, metric = dict(self.params), str(metric_type).lower()
        step = max(1, int(frequency_seconds)) * _SECOND_NS
        bucket = f"intDiv({{column}}, {step}) * {step}"
        if metric in _TOTALS:
            value = _no_spend_is_null(metric) if null_on_no_spend else _TOTALS[metric]
            at = bucket.format(column="start_ns")
            return f"SELECT {at} AS timestamp, {value} AS value {self._spans(params, start_time, end_time)} GROUP BY timestamp ORDER BY timestamp", params
        units = self._units(metric, params, start_time, end_time, bucket)
        if not units:
            return "SELECT NULL AS timestamp, NULL AS value FROM system.one WHERE 0 = 1", dict(self.params)
        return f"SELECT bucket AS timestamp, avg(unit) AS value FROM {units} GROUP BY timestamp ORDER BY timestamp", params


MonitorMetricsQueryBuilderV2 = MonitorMetricsQueryBuilder

__all__ = ["MonitorMetricsQueryBuilder", "MonitorMetricsQueryBuilderV2"]
