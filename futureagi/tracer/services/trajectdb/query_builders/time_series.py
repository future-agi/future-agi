"""Trace and span time-series metrics on native TrajectDB spans."""
from __future__ import annotations

from datetime import datetime
from typing import Any, TypedDict

from .base import BaseQueryBuilder, COST_SUM, datetime_to_ns
from .dashboard_base import bucket_sql
from .filters import span_filters


class GraphCostCoverage(TypedDict):
    status: str
    known_subtotal: float
    known_fact_count: int
    unknown_fact_count: int


class GraphCostCoverageBucket(GraphCostCoverage):
    timestamp: str


def graph_cost_flags_sql(*, prefix: str = "") -> str:
    p = prefix
    return f"tuple(toUInt8(ifNull({p}cost_unknown, 0) = 0), toUInt8(ifNull({p}cost_unknown, 0) != 0))"


def graph_cost_coverage(*, subtotal: float, known: int, unknown: int) -> GraphCostCoverage:
    if not all(isinstance(x, (int, float)) for x in (subtotal, known, unknown)) or subtotal < 0 or known < 0 or unknown < 0:
        raise ValueError("Invalid monetary coverage counters")
    return {"status": "partial" if known and unknown else "unknown" if unknown else "complete", "known_subtotal": float(subtotal), "known_fact_count": int(known), "unknown_fact_count": int(unknown)}


def graph_cost_coverage_series(*, builder: BaseQueryBuilder, rows: list[Any], columns: list[str], interval: str, start_date: datetime, end_date: datetime) -> list[GraphCostCoverageBucket]:
    """One entry for every bucket of the window, as the graph has points. None
    when the rows do not count what is known."""
    names = ("cost_known_subtotal", "known_cost_fact_count", "unknown_cost_fact_count")
    held = set(columns).union(*(row for row in rows[:1] if isinstance(row, dict)))
    if not held.issuperset(names):
        return []
    counted = [row if isinstance(row, dict) else dict(zip(columns, row, strict=False)) for row in rows]
    return [
        {"timestamp": point["timestamp"], **graph_cost_coverage(**{key: point[name] for key, name in zip(("subtotal", "known", "unknown"), names, strict=True)})}
        for point in builder.format_time_series(counted, ["time_bucket", *names], interval, start_date, end_date)
    ]


class TimeSeriesQueryBuilder(BaseQueryBuilder):
    """Build one grouped statement with all common graph measures."""
    def __init__(self, project_id: str | None = None, filters: list[dict[str, Any]] | None = None, interval: str = "day", **kwargs: Any) -> None:
        super().__init__(project_id=project_id, filters=filters, **kwargs)
        self.interval = interval if interval in {"minute", "hour", "day", "week", "month", "year"} else "day"

    def build(self) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        where = f"{self.span_scope(params)} AND ({span_filters(self.filters, params)})"
        sql = f"""SELECT {bucket_sql(self.interval)} AS time_bucket,
            avg(duration_ms) AS avg_latency,
            quantileExact(0.50)(duration_ms) AS p50_latency,
            quantileExact(0.95)(duration_ms) AS p95_latency,
            quantileExact(0.99)(duration_ms) AS p99_latency,
            sum(total_tokens) AS total_tokens,
            sum(input_tokens) AS input_tokens,
            sum(output_tokens) AS output_tokens,
            {COST_SUM} AS total_cost,
            count() AS traffic_count,
            uniqExact(trace_id) AS trace_count,
            countIf(status IN ('ERROR', 'error')) * 100.0 / greatest(count(), 1) AS error_rate,
            countIf(attributes['cost_unknown'] = 1) AS unknown_cost_count
        FROM spans WHERE {where}
        GROUP BY time_bucket ORDER BY time_bucket"""
        return sql, params

    def format_result(self, rows: list[tuple] | list[dict[str, Any]], columns: list[str], **_: Any) -> dict[str, list[dict[str, Any]]]:
        values = [r if isinstance(r, dict) else dict(zip(columns, r, strict=False)) for r in rows]
        def series(key: str, alias: str | None = None) -> list[dict[str, Any]]:
            return [{"timestamp": row.get("time_bucket"), "value": row.get(key, 0), **({alias: row.get(key, 0)} if alias else {})} for row in values]
        return {"latency": series("avg_latency", "latency"), "p50_latency": series("p50_latency"), "p95_latency": series("p95_latency"), "p99_latency": series("p99_latency"), "tokens": series("total_tokens", "tokens"), "cost": series("total_cost", "cost"), "traffic": series("traffic_count", "traffic"), "trace_count": series("trace_count"), "error_rate": series("error_rate"), "input_tokens": series("input_tokens"), "output_tokens": series("output_tokens")}

    def build_skill_cohort_query(self, *, dimension: str) -> tuple[str, dict[str, Any]]:
        if dimension not in {"skill", "skill_version", "skill_agent", "skill_file"}:
            raise ValueError("unsupported skill dimension")
        return self.build()

    def build_deleted_hours_query(self) -> tuple[str, dict[str, Any]]:
        return "SELECT toStartOfHour(start_ns) AS hour, count() AS deleted_count FROM spans WHERE project_id = {project_id:String} AND is_deleted = 1 GROUP BY hour ORDER BY hour", {"project_id": self.project_id}

    def build_exact_trace_contribution_batch(self, trace_ids: list[str] | tuple[str, ...]) -> tuple[str, dict[str, Any]]:
        return f"SELECT trace_id, {COST_SUM} AS total_cost, sum(total_tokens) AS total_tokens FROM spans WHERE project_id = {{project_id:String}} AND trace_id IN {{trace_ids:Array(String)}} AND is_deleted = 0 GROUP BY trace_id", {"project_id": self.project_id, "trace_ids": tuple(trace_ids)}

    def build_exact_span_partition(self, *, partition_start: datetime, partition_end: datetime, exact_filter_plan: Any | None = None) -> tuple[str, dict[str, Any]]:
        del exact_filter_plan
        return "SELECT * FROM spans WHERE project_id = {project_id:String} AND is_deleted = 0 AND start_ns >= {partition_start:Int64} AND start_ns < {partition_end:Int64} ORDER BY start_ns, span_id", {"project_id": self.project_id, "partition_start": datetime_to_ns(partition_start), "partition_end": datetime_to_ns(partition_end)}


__all__ = ["GraphCostCoverage", "GraphCostCoverageBucket", "TimeSeriesQueryBuilder", "graph_cost_coverage", "graph_cost_coverage_series", "graph_cost_flags_sql"]
