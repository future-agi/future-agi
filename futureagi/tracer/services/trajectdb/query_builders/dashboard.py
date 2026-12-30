"""TrajectDB-native Observe dashboard metrics.

Each metric is a bounded read of ``spans``, of the mirrored eval rows or of the
mirrored annotations.  Metric and breakdown names are allow-listed before
entering SQL, while values and attribute names use TrajectDB typed parameters.  Calendar bucketing is UTC and dashboard timezone conversion is
performed by :mod:`dashboard_base` before the query is built.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from .dashboard_base import DashboardQueryBuilderBase, bucket_sql
from .eval_metrics import normalize_eval_output_type
from .evals import ANNOTATION_TABLE, project_evals_sql
from .expressions import annotation_numeric_value_expr
from .filters import span_filters
from .why_events import EVAL_COUNTED, EVAL_ROW_VALUES, _eval_time_sql, eval_rows_sql, eval_window_sql


class InvalidMetricCombinationError(ValueError):
    pass


def _first(metric: dict[str, Any], *names: str) -> str:
    return str(next((metric[name] for name in names if metric.get(name)), ""))


def eval_pass_expr(score_col: str = "q.pass", output_str_col: str = "q.value_cat") -> str:
    del output_str_col
    return f"if({score_col}, 1, 0)"


def eval_pass_fail_label_expr(score_col: str = "q.pass", output_str_col: str = "q.value_cat") -> str:
    del output_str_col
    return f"if({score_col}, 'pass', 'fail')"


def eval_choice_label_expr(output_str_col: str = "q.value_cat") -> str:
    return f"ifNull({output_str_col}, '')"


def eval_fail_expr(score_col: str = "q.pass", output_str_col: str = "q.value_cat") -> str:
    del output_str_col
    return f"if({score_col}, 0, 1)"


def rescale_rate_to_percent(agg_expr: str, aggregation: str) -> str:
    return f"({agg_expr}) * 100.0" if aggregation.lower() in {"rate", "percentage", "percent", "avg"} else agg_expr


def calendar_preset_day(preset: str, tz_name: str | None, now: datetime) -> tuple[datetime, datetime]:
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(tz_name or "UTC")
    local = now.astimezone(zone)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(UTC), now.astimezone(UTC)


def resolve_calendar_preset(preset: str, tz_name: str | None, now: datetime) -> tuple[datetime, datetime]:
    if str(preset).lower() in {"today", "calendar_day"}:
        return calendar_preset_day(preset, tz_name, now)
    return now - timedelta(days=30), now


_SYSTEM_COLUMNS = {
    "latency": "duration_ms", "latency_ms": "duration_ms", "duration": "duration_ms",
    "duration_ms": "duration_ms", "cost": "cost_usd", "cost_usd": "cost_usd",
    "total_cost": "cost_usd", "tokens": "total_tokens", "total_tokens": "total_tokens",
    "input_tokens": "input_tokens", "prompt_tokens": "input_tokens",
    "output_tokens": "output_tokens", "completion_tokens": "output_tokens",
    "trace_count": "trace_id", "traces": "trace_id", "span_count": "span_id", "spans": "span_id",
    "user_count": "user_id", "users": "user_id", "session_count": "session_id", "sessions": "session_id",
    "error_rate": "status", "errors": "status", "count": "span_id", "throughput": "span_id",
}
_BREAKDOWN_COLUMNS = {
    "project": "project_id", "project_id": "project_id", "environment": "environment", "release": "release",
    "model": "model", "provider": "provider", "name": "name", "span_name": "name", "kind": "kind",
    "observation_type": "attributes['observation_type']", "status": "status", "user": "user_id", "user_id": "user_id",
    "session": "session_id", "session_id": "session_id", "trace": "trace_id", "trace_id": "trace_id",
}
_ATTRIBUTE_BREAKDOWNS = frozenset({"attribute", "custom_attribute", "span_attribute"})
_NOT_SET = "(not set)"


def _metric_aggregate(metric_name: str, aggregation: str, expr: str) -> str:
    """The aggregate of one metric. An absent value is NULL and left out."""
    name = metric_name.lower()
    agg = aggregation.lower()
    if name in {"trace_count", "traces", "user_count", "users", "session_count", "sessions", "span_count", "spans", "count", "throughput"}:
        distinct = name in {"trace_count", "traces", "user_count", "users", "session_count", "sessions"}
        return f"uniqExact({expr})" if distinct else "count()"
    if name in {"error_rate", "errors"}:
        return "countIf(status IN ('ERROR', 'error')) * 100.0 / greatest(count(), 1)"
    if agg in {"count_distinct", "distinct"}:
        return f"uniqExact({expr})"
    if agg == "count":
        return f"countIf({expr} IS NOT NULL)"
    if agg in {"sum", "total"}:
        return f"sum({expr})"
    quantile = {"p50": "0.50", "median": "0.50", "p95": "0.95", "p99": "0.99"}.get(agg)
    if quantile:
        return f"quantileExact({quantile})({expr})"
    return f"{agg if agg in {'min', 'max'} else 'avg'}({expr})"


class DashboardQueryBuilder(DashboardQueryBuilderBase):
    """Build one parameterized SQL statement per dashboard metric."""

    def _breakdown_expr(self, metric: dict[str, Any], params: dict[str, Any]) -> str:
        """The series a span belongs to. An unknown breakdown is refused: one
        line called "total" would pass for its answer."""
        breakdowns = self.breakdowns or metric.get("breakdowns") or []
        if not breakdowns:
            return "'total'"
        item = breakdowns[0]
        name = str(item.get("name") or item.get("id") or item.get("column_id") or item.get("columnId") or "").lower()
        if name in _ATTRIBUTE_BREAKDOWNS:
            key = str(item.get("key") or item.get("attribute_key") or item.get("attributeKey") or "")
            if not key:
                raise ValueError("an attribute breakdown needs a key")
            params["breakdown_key"] = key
            return "attributes[{breakdown_key:String}]"
        if name not in _BREAKDOWN_COLUMNS:
            raise ValueError(f"unknown dashboard breakdown {name!r}")
        return _BREAKDOWN_COLUMNS[name]

    def _refuse_breakdown(self, metric: dict[str, Any], kind: str) -> None:
        if self.breakdowns or metric.get("breakdowns"):
            raise InvalidMetricCombinationError(f"{kind} metrics have no breakdown")

    def _build_eval_query(self, metric: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """One eval config over the traces and sessions of the projects."""
        self._refuse_breakdown(metric, "eval")
        params = self.base_params()
        params["config_id"] = _first(metric, "custom_eval_config_id", "eval_config_id", "config_id", "score_name", "eval_name", "id", "name")
        output = normalize_eval_output_type(metric.get("output_type"))
        if output not in EVAL_COUNTED:
            raise InvalidMetricCombinationError("a choices eval has no single value")
        window = eval_window_sql("window_start_ns", "window_end_ns")
        rows = project_evals_sql(eval_rows_sql(window), self.project_predicate())
        aggregate = _metric_aggregate("", str(metric.get("aggregation") or "avg"), "item")
        return f"""SELECT {bucket_sql(self.granularity, "created_ns")} AS time_bucket, 'total' AS breakdown_value, {aggregate} AS value
        FROM (SELECT created_ns, {EVAL_ROW_VALUES[output]} AS item FROM {rows} AS scored WHERE {EVAL_COUNTED[output]}) AS items
        GROUP BY time_bucket, breakdown_value ORDER BY time_bucket""", params

    def _build_annotation_query(self, metric: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        self._refuse_breakdown(metric, "annotation")
        params = self.base_params()
        params["label_id"] = _first(metric, "label_id", "annotation_label_id", "score_name", "id", "name")
        project = self.project_predicate().replace("project_id", "tracer_project_id", 1)
        aggregate = _metric_aggregate("", str(metric.get("aggregation") or "avg"), "item")
        return f"""SELECT {bucket_sql(self.granularity, "created_ns")} AS time_bucket, 'total' AS breakdown_value, {aggregate} AS value
        FROM (
            SELECT {_eval_time_sql("created_at")} AS created_ns, {annotation_numeric_value_expr(nullable=True)} AS item
            FROM {ANNOTATION_TABLE} WHERE {project} AND NOT ifNull(deleted, false) AND label_id = {{label_id:String}}
        ) AS items
        WHERE created_ns >= {{window_start_ns:Int64}} AND created_ns < {{window_end_ns:Int64}}
        GROUP BY time_bucket, breakdown_value ORDER BY time_bucket""", params

    def build_metric_query(self, metric: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        metric_name = str(metric.get("id") or metric.get("name") or "span_count").lower()
        metric_type = str(metric.get("type") or "system_metric").lower()
        if metric_type in {"eval_metric", "score"}:
            return self._build_eval_query(metric)
        if metric_type == "annotation_metric":
            return self._build_annotation_query(metric)
        params = self.base_params()
        expr = _SYSTEM_COLUMNS.get(metric_name)
        if metric_type == "custom_attribute":
            params["metric_key"] = str(metric.get("key") or metric.get("attribute_key") or metric.get("id") or metric.get("name") or "")
            metric_name, expr = "", "attributes[{metric_key:String}]"
        if expr is None:
            raise ValueError(f"unknown dashboard metric {metric_name!r}")
        aggregate = _metric_aggregate(metric_name, str(metric.get("aggregation") or "avg"), expr)
        breakdown = self._breakdown_expr(metric, params)
        where = self.time_scope(params)
        extra = span_filters([*self.global_filters, *(metric.get("filters") or ())], params)
        if extra != "1 = 1":
            where += f" AND ({extra})"
        return f"SELECT {bucket_sql(self.granularity)} AS time_bucket, {breakdown} AS breakdown_value, {aggregate} AS value FROM spans WHERE {where} GROUP BY time_bucket, breakdown_value ORDER BY time_bucket, breakdown_value", params

    def format_results(self, metric_results: list[tuple[dict[str, Any], list[dict[str, Any]]]], project_name_map: dict[str, str] | None = None, **_: Any) -> list[dict[str, Any]]:
        output = []
        for info, rows in metric_results:
            series: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                value = row.get("breakdown_value")
                key = _NOT_SET if value is None or value == "" else str(value)
                if project_name_map and info.get("id") == "project":
                    key = project_name_map.get(key, key)
                series.setdefault(key, []).append({"timestamp": row.get("time_bucket"), "value": row.get("value")})
            output.append({**info, "series": series})
        return output

    @staticmethod
    def rank_series(series_data: dict[str, dict[str, Any]], period_values: dict[str, Any] | None = None, last: str | None = None) -> dict[str, dict[str, Any]]:
        del period_values, last
        return dict(sorted(series_data.items(), key=lambda item: (-sum(float(v or 0) for v in item[1].values()), item[0])))

    @staticmethod
    def rank_and_cap_series(series_data: dict[str, dict[str, Any]], period_values: dict[str, Any] | None = None) -> tuple[dict[str, dict[str, Any]], int]:
        ranked = DashboardQueryBuilder.rank_series(series_data, period_values)
        return dict(list(ranked.items())[:64]), len(ranked)


DashboardQueryBuilderV2 = DashboardQueryBuilder
DashboardQueryBuilderBase = DashboardQueryBuilderBase

__all__ = ["DashboardQueryBuilder", "DashboardQueryBuilderBase", "DashboardQueryBuilderV2", "InvalidMetricCombinationError", "calendar_preset_day", "eval_choice_label_expr", "eval_fail_expr", "eval_pass_expr", "eval_pass_fail_label_expr", "rank_and_cap_series", "rescale_rate_to_percent", "resolve_calendar_preset"]

rank_and_cap_series = DashboardQueryBuilder.rank_and_cap_series
