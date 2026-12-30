"""Simulation dashboard analytics over the mirrored simulation calls.

A call names no tenant. Its test run does: call -> test execution -> run test.
Every read goes through that, and is refused without an organization or a
workspace.
"""

from __future__ import annotations

from typing import Any

from .dashboard_base import DashboardQueryBuilderBase, bucket_sql
from .dataset_dashboard import tenant_predicate
from .why_events import _eval_time_sql

_METRICS = {
    "call_count": "count()",
    "success_rate": "countIf(status = 'completed') * 100.0 / count()",
    "failure_rate": "countIf(status IN ('failed', 'cancelled')) * 100.0 / count()",
    "duration": "avg(duration_seconds)",
    "response_time": "avg(response_time_ms)",
    "cost": "sum(cost_cents) / 100.0",
    "overall_score": "avg(overall_score)",
}
_ALIASES = {"pass_rate": "success_rate", "latency": "response_time", "score": "overall_score"}


class SimulationQueryBuilder(DashboardQueryBuilderBase):
    def build_metric_query(self, metric: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        name = str(metric.get("id") or metric.get("name") or "call_count").lower()
        value = _METRICS.get(_ALIASES.get(name, name))
        if value is None:
            raise ValueError(f"unknown simulation metric {name!r}")
        params = self.window_params()
        return f"""SELECT {bucket_sql(self.granularity, "created_ns")} AS time_bucket,
            {value} AS value, count() AS call_count
        FROM (
            SELECT status, duration_seconds, response_time_ms, cost_cents, overall_score,
                {_eval_time_sql("created_at")} AS created_ns
            FROM simulate_calls
            INNER JOIN (
                SELECT id AS own_run FROM pg_simulate_test_execution
                INNER JOIN (
                    SELECT id AS own_test FROM pg_simulate_run_test
                    WHERE {tenant_predicate(self, params)}
                ) AS own_tests ON own_tests.own_test = run_test_id
            ) AS own_runs ON own_runs.own_run = test_execution_id
        ) AS calls
        WHERE created_ns >= {{window_start_ns:Int64}} AND created_ns < {{window_end_ns:Int64}}
        GROUP BY time_bucket ORDER BY time_bucket""", params

    def format_results(self, metric_results: list[tuple[dict, list[dict]]], *_: Any, **__: Any) -> list[dict]:
        return [{**info, "data": rows} for info, rows in metric_results]


SimulationDashboardQueryBuilder = SimulationQueryBuilder

__all__ = ["SimulationDashboardQueryBuilder", "SimulationQueryBuilder"]
