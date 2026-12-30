"""Dataset dashboard analytics over the mirrored dataset cells.

A dataset id comes from a request, so a read is always limited to the datasets
of an organization or a workspace as well. Without either it is refused.
"""

from __future__ import annotations

from typing import Any

from .dashboard_base import DashboardQueryBuilderBase, bucket_sql
from .evals import id_list
from .why_events import _eval_time_sql

_NUMBER = "toFloat64OrNull(value)"
_METRICS = {
    "cell_count": "count()",
    "row_count": "uniqExact(row_id)",
    "pass_rate": "countIf(lower(ifNull(value, '')) IN ('true', '1', 'pass', 'passed')) * 100.0 / count()",
    "numeric_avg": f"avg({_NUMBER})",
    "numeric_p95": f"quantileExact(0.95)({_NUMBER})",
}
_ALIASES = {"eval_pass_rate": "pass_rate", "avg": "numeric_avg", "mean": "numeric_avg", "p95": "numeric_p95"}


def tenant_predicate(builder: DashboardQueryBuilderBase, params: dict[str, Any]) -> str:
    """The rows of the builder's organization and workspace. Raises without one."""
    clauses = []
    for name in ("organization_id", "workspace_id"):
        if value := getattr(builder, name):
            params[name] = value
            clauses.append(f"{name} = {{{name}:String}}")
    if not clauses:
        raise ValueError("this metric needs an organization or a workspace")
    return " AND ".join(clauses)


class DatasetQueryBuilder(DashboardQueryBuilderBase):
    def __init__(self, query_config: dict | None = None, **kwargs: Any) -> None:
        super().__init__(query_config, **kwargs)
        one = self.config.get("dataset_id") or self.config.get("datasetId")
        self.dataset_ids = id_list(self.config.get("dataset_ids") or self.config.get("datasetIds") or [one])
        self.dataset_id = self.dataset_ids[0] if self.dataset_ids else ""

    def build_metric_query(self, metric: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        name = str(metric.get("id") or metric.get("name") or "cell_count").lower()
        value = _METRICS.get(_ALIASES.get(name, name))
        if value is None:
            raise ValueError(f"unknown dataset metric {name!r}")
        params = self.window_params()
        params["dataset_ids"] = self.dataset_ids
        # Grouped by bucket, so a dataset without a cell in the window has no row.
        return f"""SELECT {bucket_sql(self.granularity, "created_ns")} AS time_bucket,
            {value} AS value, count() AS cell_count
        FROM (
            SELECT row_id, value, {_eval_time_sql("created_at")} AS created_ns
            FROM dataset_cells
            WHERE dataset_id IN {{dataset_ids:Array(String)}} AND dataset_id IN (
                SELECT id FROM pg_model_hub_dataset
                WHERE id IN {{dataset_ids:Array(String)}} AND {tenant_predicate(self, params)} AND NOT ifNull(deleted, false))
        ) AS cells
        WHERE created_ns >= {{window_start_ns:Int64}} AND created_ns < {{window_end_ns:Int64}}
        GROUP BY time_bucket ORDER BY time_bucket""", params

    def format_results(self, metric_results: list[tuple[dict, list[dict]]], dataset_name_map: dict | None = None) -> list[dict]:
        return [{**info, "data": rows} for info, rows in metric_results]


DatasetDashboardQueryBuilder = DatasetQueryBuilder

__all__ = ["DatasetDashboardQueryBuilder", "DatasetQueryBuilder", "tenant_predicate"]
