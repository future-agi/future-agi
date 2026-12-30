"""TrajectDB-native Observe dashboard metrics.

Each metric is a bounded read of ``spans`` or ``scores``.  Metric and breakdown
names are allow-listed before entering SQL, while values use TrajectDB typed
parameters.  Calendar bucketing is UTC and dashboard timezone conversion is
performed by :mod:`dashboard_base` before the query is built.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from .dashboard_base import DashboardQueryBuilderBase, bucket_sql, safe_identifier
from .filters import TrajectDbFilterCompiler


class InvalidMetricCombinationError(ValueError):
    pass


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
    "latency": "s.duration_ms", "latency_ms": "s.duration_ms", "duration": "s.duration_ms",
    "duration_ms": "s.duration_ms", "cost": "s.cost_usd", "cost_usd": "s.cost_usd",
    "total_cost": "s.cost_usd", "tokens": "s.total_tokens", "total_tokens": "s.total_tokens",
    "input_tokens": "s.input_tokens", "prompt_tokens": "s.input_tokens",
    "output_tokens": "s.output_tokens", "completion_tokens": "s.output_tokens",
    "trace_count": "s.trace_id", "traces": "s.trace_id", "span_count": "s.span_id", "spans": "s.span_id",
    "user_count": "s.user_id", "users": "s.user_id", "session_count": "s.session_id", "sessions": "s.session_id",
    "error_rate": "s.status", "errors": "s.status", "count": "s.span_id", "throughput": "s.span_id",
}
_BREAKDOWN_COLUMNS = {
    "project": "s.project_id", "project_id": "s.project_id", "environment": "s.environment", "release": "s.release",
    "model": "s.model", "provider": "s.provider", "name": "s.name", "span_name": "s.name", "kind": "s.kind",
    "observation_type": "ifNull(s.observation_type, s.kind)", "status": "s.status", "user": "s.user_id", "user_id": "s.user_id",
    "session": "s.session_id", "session_id": "s.session_id", "trace": "s.trace_id", "trace_id": "s.trace_id",
}


def _metric_aggregate(metric_name: str, aggregation: str, expr: str) -> str:
    name = metric_name.lower()
    agg = aggregation.lower()
    if name in {"trace_count", "traces", "user_count", "users", "session_count", "sessions", "span_count", "spans", "count", "throughput"}:
        distinct = name in {"trace_count", "traces", "user_count", "users", "session_count", "sessions"}
        return f"uniqExact({expr})" if distinct else "count()"
    if name in {"error_rate", "errors"}:
        return "countIf(s.status = 'ERROR' OR s.status = 'error') * 100.0 / greatest(count(), 1)"
    if agg in {"count", "count_distinct", "distinct"}:
        return f"uniqExact({expr})" if agg != "count" else "count()"
    if agg in {"sum", "total"}:
        return f"sumKahan(ifNull({expr}, 0))"
    if agg in {"p50", "median"}:
        return f"quantileExact(0.50)(ifNull({expr}, 0))"
    if agg in {"p95"}:
        return f"quantileExact(0.95)(ifNull({expr}, 0))"
    if agg in {"p99"}:
        return f"quantileExact(0.99)(ifNull({expr}, 0))"
    if agg in {"min", "max", "avg", "average"}:
        return f"{agg if agg != 'average' else 'avg'}(ifNull({expr}, 0))"
    return f"avg(ifNull({expr}, 0))"


class DashboardQueryBuilder(DashboardQueryBuilderBase):
    """Build one parameterized SQL statement per dashboard metric."""

    def _breakdown_expr(self, metric: dict[str, Any]) -> str:
        breakdowns = self.breakdowns or metric.get("breakdowns") or []
        if not breakdowns:
            return "'total'"
        item = breakdowns[0]
        name = str(item.get("name") or item.get("id") or item.get("column_id") or item.get("columnId") or "total").lower()
        if name in {"attribute", "custom_attribute", "span_attribute"}:
            key = str(item.get("key") or item.get("attribute_key") or item.get("attributeKey") or "")
            if not key or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-." for ch in key):
                return "''"
            return f"ifNull(s.attributes['{key.replace(chr(39), chr(39) * 2)}'], '')"
        return _BREAKDOWN_COLUMNS.get(name, "'total'")

    def _filter_fragment(self, filters: list[dict[str, Any]], params: dict[str, Any]) -> str:
        compiler = TrajectDbFilterCompiler(alias="s")
        fragment, bound = compiler.compile(filters)
        params.update(bound)
        return fragment

    def build_metric_query(self, metric: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        metric_name = str(metric.get("id") or metric.get("name") or "span_count").lower()
        metric_type = str(metric.get("type") or "system_metric").lower()
        aggregation = str(metric.get("aggregation") or "avg")
        params = self.base_params()
        filters = self.global_filters + list(metric.get("filters") or ())
        if metric_type in {"eval_metric", "annotation_metric", "score"}:
            score_name = str(metric.get("score_name") or metric.get("eval_name") or metric.get("id") or metric.get("name") or "")
            params["score_name"] = score_name
            params["score_start_ns"] = params["window_start_ns"]
            params["score_end_ns"] = params["window_end_ns"]
            value_expr = "if(q.pass, 1.0, 0.0)" if str(metric.get("output_type") or "SCORE").upper() in {"PASS_FAIL", "PASSFAIL"} else "q.value_num"
            aggregate = _metric_aggregate(metric_name, aggregation, value_expr)
            sql = f"SELECT toStartOfDay(toDateTime(q.created_ns / 1000000000, 'UTC')) AS time_bucket, 'total' AS breakdown_value, {aggregate} AS value FROM scores AS q WHERE q.project_id {'=' if len(self.project_ids) == 1 else 'IN'} {{project_id:String}} AND q.name = {{score_name:String}} AND q.created_ns >= {{score_start_ns:Int64}} AND q.created_ns < {{score_end_ns:Int64}} GROUP BY time_bucket, breakdown_value ORDER BY time_bucket"
            if len(self.project_ids) != 1:
                sql = sql.replace("q.project_id IN {project_id:String}", "q.project_id IN {project_ids:Array(String)}")
            return sql, params
        expr = _SYSTEM_COLUMNS.get(metric_name)
        if expr is None:
            if metric_type == "custom_attribute":
                key = str(metric.get("key") or metric.get("attribute_key") or metric_name)
                if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-." for ch in key):
                    raise ValueError("invalid dashboard attribute key")
                expr = f"ifNull(s.attributes['{key.replace(chr(39), chr(39) * 2)}'], '')"
            else:
                raise ValueError(f"unknown dashboard metric {metric_name!r}")
        aggregate = _metric_aggregate(metric_name, aggregation, expr)
        breakdown = self._breakdown_expr(metric)
        where = self.time_scope("s", params)
        extra = self._filter_fragment(filters, params)
        if extra and extra != "1 = 1":
            where += f" AND ({extra})"
        bucket = bucket_sql(self.granularity, "s.start_ns")
        sql = f"SELECT {bucket} AS time_bucket, {breakdown} AS breakdown_value, {aggregate} AS value FROM spans AS s WHERE {where} GROUP BY time_bucket, breakdown_value ORDER BY time_bucket, breakdown_value"
        return sql, params

    def build_all_queries(self) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        result = []
        for metric in self.metrics:
            sql, params = self.build_metric_query(metric)
            result.append((sql, params, self.metric_info(metric)))
        return result

    def format_results(self, metric_results: list[tuple[dict[str, Any], list[dict[str, Any]]]], project_name_map: dict[str, str] | None = None, **_: Any) -> list[dict[str, Any]]:
        output = []
        for info, rows in metric_results:
            series: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                key = str(row.get("breakdown_value") or "total")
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
