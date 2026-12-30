"""Usage over time: of all users of a project, and of one user."""

from __future__ import annotations

from typing import Any

from .base import BaseQueryBuilder
from .dashboard_base import bucket_sql
from .filters import span_filters
from .merged_ids import (
    NIL_ID,
    SESSION_REMAP,
    USER_REMAP,
    has_id_sql,
    stored_id,
    survivor_map_sql,
)
from .time_series import graph_cost_coverage_series
from .user_usage import one_user_sql, user_usage_ctes


# A chart -> its column, and whether a bucket without users has no value.
_USER_CHARTS = {
    "active_users": ("active_users", 0),
    "traffic": ("traffic_count", 0),
    "latency": ("avg_latency", None),
    "tokens": ("total_tokens", 0),
    "total_tokens": ("total_tokens", 0),
    "prompt_tokens": ("prompt_tokens", 0),
    "input_tokens": ("prompt_tokens", 0),
    "completion_tokens": ("completion_tokens", 0),
    "output_tokens": ("completion_tokens", 0),
    "cost": ("avg_cost", None),
    "total_cost": ("total_cost", 0),
    "avg_cost_per_user": ("avg_cost", None),
    "avg_traces_per_user": ("avg_traces_per_user", None),
    "error_rate": ("error_rate", None),
}
_COST_CHARTS = frozenset({"cost", "total_cost", "avg_cost_per_user"})


class UserTimeSeriesQueryBuilder(BaseQueryBuilder):
    """The live users of the project together. A trace counts where it starts.

    ``users`` is a statement of the ids to keep to, with its parameters:
    a filter on a user's own totals is one on the Users list."""

    def __init__(self, project_id: str, filters: list[dict[str, Any]] | None = None, interval: str = "day", users: tuple[str, dict[str, Any]] | None = None, **kwargs: Any) -> None:
        super().__init__(project_id, filters=filters, **kwargs)
        self.interval = str(interval or "day").lower()
        self.users = users

    def build(self) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        project = self.project_predicate()
        filters, only = self.filters, ""
        if self.users is not None:
            sql, values = self.users
            params.update(values)
            only = f" AND k IN ({sql})"
            filters = [item for item in self.filters if self.is_datetime_filter(item)]
        ctes = user_usage_ctes(self.span_scope(params), has_id_sql("user_id"), span_filters(filters, params), "toStartOfDay(start_ns)")
        merged = survivor_map_sql(USER_REMAP, project)
        sql = f"""WITH {ctes}, by_trace AS (
            SELECT ifNull(users.survivor, used.owner) AS k, used.trace_id AS trace_id,
                min(used.first_ns) AS began, sum(used.latency_ms) AS latency, sum(used.spans_count) AS n,
                sum(used.input_tokens) AS prompt, sum(used.output_tokens) AS completion,
                sum(used.cost) AS cost, sum(used.priced) AS priced, sum(used.unpriced) AS unpriced,
                sum(used.errors) AS errors
            FROM used LEFT JOIN {merged} AS users ON users.any_id = used.owner GROUP BY k, trace_id
        ), known AS (
            SELECT ifNull(users.survivor, live_users.end_user_id) AS known_user
            FROM (SELECT end_user_id FROM curated_end_users WHERE {project} AND is_deleted = 0) AS live_users
            LEFT JOIN {merged} AS users ON users.any_id = live_users.end_user_id GROUP BY known_user
        ), by_user AS (
            SELECT {bucket_sql(self.interval, "began")} AS user_bucket, k, count() AS traces,
                sum(latency) AS user_latency, sum(n) AS user_spans, sum(prompt) AS user_prompt,
                sum(completion) AS user_completion, sum(cost) AS user_cost, sum(priced) AS user_priced,
                sum(unpriced) AS user_unpriced, max(errors) AS user_errors
            FROM by_trace WHERE k IN (SELECT known_user FROM known){only} GROUP BY user_bucket, k
        )
        SELECT user_bucket AS time_bucket, count() AS active_users, count() AS traffic_count,
            sum(user_latency) / greatest(sum(user_spans), 1) AS avg_latency,
            sum(user_prompt) AS prompt_tokens, sum(user_completion) AS completion_tokens,
            sum(user_prompt) + sum(user_completion) AS total_tokens,
            round(sum(user_cost), 12) AS total_cost, round(avg(user_cost), 12) AS avg_cost,
            avg(traces) AS avg_traces_per_user,
            countIf(user_errors > 0) * 100.0 / greatest(count(), 1) AS error_rate,
            round(sum(user_cost), 12) AS cost_known_subtotal,
            sum(user_priced) AS known_cost_fact_count, sum(user_unpriced) AS unknown_cost_fact_count
        FROM by_user GROUP BY time_bucket ORDER BY time_bucket"""
        return sql, params

    def format_result(self, rows: list[Any], columns: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Every chart's points, one for each bucket of the window."""
        data = [row if isinstance(row, dict) else dict(zip(columns, row, strict=False)) for row in rows]
        window = (self.interval, self.start_date, self.end_date)
        coverage = graph_cost_coverage_series(builder=self, rows=data, columns=columns, interval=self.interval, start_date=self.start_date, end_date=self.end_date)
        charts = {}
        for chart, (column, fill) in _USER_CHARTS.items():
            points = self.format_time_series([{"time_bucket": row["time_bucket"], "value": row[column]} for row in data], ["time_bucket", "value"], *window, fill=fill)
            if chart in _COST_CHARTS and coverage:
                points = [{**point, "cost_coverage": {k: v for k, v in known.items() if k != "timestamp"}} for point, known in zip(points, coverage, strict=True)]
            charts[chart] = points
        return charts


class UserDetailTimeSeriesQueryBuilder(BaseQueryBuilder):
    """One user over time, by any of the user's ids.

    A bucket has ``session_count``, ``trace_count``, ``cost``, the tokens, and
    the counts ``graph_cost_coverage_series`` reads. The user must be a live one
    of the project and the organization; otherwise there are no rows.
    """

    def __init__(self, *, project_id: str, organization_id: str, end_user_id: str, filters: list[dict[str, Any]] | None = None, interval: str = "day") -> None:
        super().__init__(project_id, filters=filters)
        self.organization_id = str(organization_id)
        self.end_user_id = stored_id(end_user_id)
        self.interval = interval

    def build(self) -> tuple[str, dict[str, Any]]:
        params = {**self.params, "end_user_ids": [self.end_user_id], "organization_id": self.organization_id}
        owned = one_user_sql("{end_user_ids:Array(String)}", self.project_predicate())
        ctes = user_usage_ctes(self.span_scope(params), owned, span_filters(self.filters, params), bucket_sql(self.interval))
        sessions = survivor_map_sql(SESSION_REMAP, self.project_predicate())
        sql = f"""WITH {ctes}
        SELECT used.bucket AS time_bucket,
            uniqExactIf(ifNull(sessions.survivor, used.session), used.session != '' AND used.session != '{NIL_ID}') AS session_count,
            uniqExact(used.trace_id) AS trace_count,
            round(sum(used.cost), 12) AS cost, round(sum(used.cost), 12) AS cost_known_subtotal,
            sum(used.priced) AS known_cost_fact_count,
            sum(used.unpriced) AS unknown_cost_fact_count,
            sum(used.input_tokens) AS input_tokens,
            sum(used.output_tokens) AS output_tokens
        FROM used LEFT JOIN {sessions} AS sessions ON sessions.any_id = used.session
        GROUP BY time_bucket ORDER BY time_bucket"""
        return sql, params


UserTimeSeriesQueryBuilderV2 = UserTimeSeriesQueryBuilder
UserDetailTimeSeriesQueryBuilderV2 = UserDetailTimeSeriesQueryBuilder

__all__ = ["UserDetailTimeSeriesQueryBuilder", "UserDetailTimeSeriesQueryBuilderV2", "UserTimeSeriesQueryBuilder", "UserTimeSeriesQueryBuilderV2"]
