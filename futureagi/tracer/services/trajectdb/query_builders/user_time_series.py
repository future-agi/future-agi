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
from .user_usage import (
    _ADDS,
    _BILLABLE,
    _NO_PRICE,
    _WRAPPER,
    PRICED_SQL,
    one_user_sql,
    repeating_ctes,
    user_usage_ctes,
)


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

    ``users`` is a statement of the ids to keep to, as ``asked_id``, with its
    parameters: a filter on a user's own totals is one on the Users list."""

    def __init__(self, project_id: str, filters: list[dict[str, Any]] | None = None, interval: str = "day", users: tuple[str, dict[str, Any]] | None = None, **kwargs: Any) -> None:
        super().__init__(project_id, filters=filters, **kwargs)
        self.interval = str(interval or "day").lower()
        self.users = users

    def build(self) -> tuple[str, dict[str, Any]]:
        params = dict(self.params)
        project = self.project_predicate()
        filters = self.filters
        kept, normal_only, special_only, deduct_only = "", "", "", ""
        if self.users is not None:
            user_sql, values = self.users
            params.update(values)
            # Written once and named: TrajectDB 1.14.8 refuses a statement with
            # more than 32 set operations. Outer chart (4) + repeated usage (7) +
            # owner base (5) = 16; optional user metrics add latency (6),
            # sessions (1) and active days (1) = max 24. Annotation, eval and
            # attribute leaves add 0 set operations each.
            kept = f"kept_users AS ({user_sql}), "
            kept_ids = "SELECT asked_id FROM kept_users"
            normal_only = f" AND user_id IN ({kept_ids})"
            special_only = f" WHERE k IN ({kept_ids})"
            deduct_only = f" AND ifNull(au.survivor, again.user_id) IN ({kept_ids})"
            filters = [item for item in self.filters if self.is_datetime_filter(item)]
        scope = self.span_scope(params)
        matching = span_filters(filters, params)
        where = f"{scope} AND {has_id_sql('user_id')} AND ({matching})"
        merged = survivor_map_sql(USER_REMAP, project)
        bucket_span = bucket_sql(self.interval, "start_ns")
        bucket_min = bucket_sql(self.interval, "min(start_ns)")
        bucket_max = bucket_sql(self.interval, "max(start_ns)")
        bucket_began = bucket_sql(self.interval, "began")
        bucket_tb = bucket_sql(self.interval, "tb.began")
        normal_where = (
            f"{where} "
            "AND user_id IN (SELECT id FROM live_users) "
            f"AND user_id NOT IN (SELECT id FROM special_users UNION ALL SELECT '' AS id){normal_only}"
        )
        core_priced = "(kind = 'LLM' OR input_tokens > 0 OR output_tokens > 0 OR cost_usd != 0)"
        sparse_usage = (
            "(attributes['fi.usage.contribution'] = 'none' "
            "OR attributes['cost_unknown'] != 0 "
            "OR attributes['fi.usage.scope'] = 'turn' "
            "OR attributes['fi.cost.kind'] IN ('provider_reported', 'estimated'))"
        )
        # Users whose traces all stay inside one bucket and who have no merged ids
        # aggregate directly on ``spans`` in one columnar pass using core columns
        # only; rare attribute-driven usage adjustments fold at the bucket level.
        # ``crossing_traces`` groups by ``trace_id`` alone (Path 4.6) filtered by
        # ``live_users`` rather than a 2-key Path 5 scan over all spans.
        sql = f"""WITH {kept}{repeating_ctes(scope)},
        umap AS (
            SELECT any_id, survivor FROM {merged} AS u
        ), live_users AS (
            SELECT end_user_id AS id FROM curated_end_users WHERE {project} AND is_deleted = 0
        ), crossing_traces AS (
            SELECT trace_id AS t FROM spans
            WHERE {where} AND user_id IN (SELECT id FROM live_users){normal_only}
            GROUP BY trace_id
            HAVING {bucket_min} != {bucket_max}
        ), cross_users AS (
            SELECT user_id AS id FROM spans
            WHERE (SELECT count() FROM crossing_traces) > 0
              AND {where} AND user_id IN (SELECT id FROM live_users){normal_only}
              AND trace_id IN (SELECT t FROM crossing_traces)
            GROUP BY user_id
        ), special_users AS (
            SELECT id FROM cross_users
            UNION ALL
            SELECT any_id AS id FROM umap WHERE any_id != ''
        ), normal_by_user AS (
            SELECT {bucket_span} AS user_bucket, user_id AS k,
                uniqExact(trace_id) AS traces,
                sum(duration_ms) AS user_latency, count() AS user_spans,
                sum(input_tokens) AS user_prompt,
                sum(output_tokens) AS user_completion,
                sum(cost_usd) AS user_cost,
                countIf({core_priced}) AS user_priced,
                countIf(status = 'ERROR') AS user_errors
            FROM spans
            WHERE {normal_where}
            GROUP BY user_bucket, k
        ), normal_deltas AS (
            SELECT {bucket_span} AS time_bucket,
                sumIf(input_tokens, attributes['fi.usage.contribution'] = 'none') AS drop_input,
                sumIf(output_tokens, attributes['fi.usage.contribution'] = 'none') AS drop_output,
                sumIf(cost_usd, attributes['fi.usage.contribution'] = 'none') AS drop_cost,
                toInt64(countIf({PRICED_SQL})) - toInt64(countIf({core_priced})) AS delta_priced,
                countIf({_ADDS} AND {_NO_PRICE} AND {_BILLABLE}) AS add_unpriced
            FROM spans
            WHERE {normal_where} AND {sparse_usage}
            GROUP BY time_bucket
        ), special_by_user AS (
            SELECT {bucket_began} AS user_bucket, k, count() AS traces,
                sum(latency) AS user_latency, sum(n) AS user_spans,
                sum(prompt) AS user_prompt, sum(completion) AS user_completion,
                sum(cost) AS user_cost, sum(priced) AS user_priced,
                sum(unpriced) AS user_unpriced, max(errors) AS user_errors
            FROM (
                SELECT ifNull(u.survivor, m.owner) AS k, m.trace AS trace,
                    min(m.first_ns) AS began, sum(m.latency_ms) AS latency, sum(m.spans_count) AS n,
                    sum(m.input_tokens) AS prompt, sum(m.output_tokens) AS completion,
                    sum(m.cost) AS cost, sum(m.priced) AS priced, sum(m.unpriced) AS unpriced,
                    sum(m.errors) AS errors
                FROM (
                    SELECT user_id AS owner, trace_id AS trace,
                        count() AS spans_count, min(start_ns) AS first_ns,
                        sumIf(cost_usd, {_ADDS}) AS cost,
                        sumIf(input_tokens, {_ADDS}) AS input_tokens,
                        sumIf(output_tokens, {_ADDS}) AS output_tokens,
                        countIf({PRICED_SQL}) AS priced,
                        countIf({_ADDS} AND {_NO_PRICE} AND {_BILLABLE}) AS unpriced,
                        sum(duration_ms) AS latency_ms,
                        countIf(status = 'ERROR') AS errors
                    FROM spans
                    WHERE (SELECT count() FROM special_users) > 0 AND {where}
                      AND user_id IN (SELECT id FROM special_users)
                    GROUP BY owner, trace
                ) AS m LEFT JOIN umap AS u ON u.any_id = m.owner
                WHERE ifNull(u.survivor, m.owner) IN (
                    SELECT ifNull(u2.survivor, lu.id)
                    FROM live_users AS lu LEFT JOIN umap AS u2 ON u2.any_id = lu.id
                )
                GROUP BY k, trace
            ) AS special_bt{special_only} GROUP BY user_bucket, k
        ), base_buckets AS (
            SELECT user_bucket AS time_bucket, count() AS active_users,
                sum(user_latency) / greatest(sum(user_spans), 1) AS avg_latency,
                sum(user_prompt) AS prompt_tokens, sum(user_completion) AS completion_tokens,
                sum(user_cost) AS raw_cost, avg(traces) AS avg_traces_per_user,
                countIf(user_errors > 0) * 100.0 / greatest(count(), 1) AS error_rate,
                sum(user_priced) AS known_cost_fact_count, sum(user_unpriced) AS unknown_cost_fact_count
            FROM (
                SELECT user_bucket, k, traces, user_latency, user_spans,
                    user_prompt, user_completion, user_cost, user_priced,
                    toUInt64(0) AS user_unpriced, user_errors
                FROM normal_by_user
                UNION ALL
                SELECT * FROM special_by_user
            ) AS all_u
            GROUP BY time_bucket
        ), unpriced_rep AS (
            SELECT trace_id AS t, span_id AS s FROM spans
            WHERE (SELECT count() FROM repeating) > 0 AND {where} AND {_WRAPPER} AND {_NO_PRICE}
              AND trace_id IN (SELECT repeat_trace FROM repeating)
        ), deduct_buckets AS (
            SELECT {bucket_tb} AS time_bucket,
                sum(again.cost_usd) AS cost, sum(again.input_tokens) AS input_tokens,
                sum(again.output_tokens) AS output_tokens,
                sum(if(ur.s IS NOT NULL, 0, 1)) AS priced,
                sum(if(ur.s IS NOT NULL AND again.input_tokens + again.output_tokens > 0, 1, 0)) AS unpriced
            FROM (
                SELECT user_id, trace_id AS trace, span_id AS span, cost_usd, input_tokens, output_tokens
                FROM spans WHERE (SELECT count() FROM repeating) > 0 AND {where} AND {_WRAPPER}
                  AND trace_id IN (SELECT repeat_trace FROM repeating)
            ) AS again
            INNER JOIN (
                SELECT repeat_trace, repeat_span FROM repeating GROUP BY repeat_trace, repeat_span
            ) AS proven ON proven.repeat_trace = again.trace AND proven.repeat_span = again.span
            LEFT JOIN unpriced_rep AS ur ON ur.t = again.trace AND ur.s = again.span
            LEFT JOIN umap AS au ON au.any_id = again.user_id
            INNER JOIN (
                SELECT ifNull(u.survivor, r.owner) AS k, r.trace AS trace, min(r.began) AS began
                FROM (
                    SELECT user_id AS owner, trace_id AS trace, min(start_ns) AS began
                    FROM spans WHERE (SELECT count() FROM repeating) > 0 AND {where}
                      AND trace_id IN (SELECT repeat_trace FROM repeating)
                    GROUP BY owner, trace
                ) AS r LEFT JOIN umap AS u ON u.any_id = r.owner
                GROUP BY k, trace
            ) AS tb ON tb.trace = again.trace AND tb.k = ifNull(au.survivor, again.user_id)
            WHERE (again.user_id IN (SELECT id FROM live_users)
                OR ((SELECT count() FROM umap) > 0 AND ifNull(au.survivor, again.user_id) IN (
                    SELECT ifNull(u2.survivor, lu.id)
                    FROM live_users AS lu LEFT JOIN umap AS u2 ON u2.any_id = lu.id))){deduct_only}
            GROUP BY time_bucket
        )
        SELECT b.time_bucket AS time_bucket, b.active_users AS active_users,
            b.active_users AS traffic_count, b.avg_latency AS avg_latency,
            b.prompt_tokens - ifNull(nd.drop_input, 0) - ifNull(d.input_tokens, 0) AS prompt_tokens,
            b.completion_tokens - ifNull(nd.drop_output, 0) - ifNull(d.output_tokens, 0) AS completion_tokens,
            (b.prompt_tokens - ifNull(nd.drop_input, 0) - ifNull(d.input_tokens, 0))
                + (b.completion_tokens - ifNull(nd.drop_output, 0) - ifNull(d.output_tokens, 0)) AS total_tokens,
            round(b.raw_cost - ifNull(nd.drop_cost, 0) - ifNull(d.cost, 0), 12) AS total_cost,
            round((b.raw_cost - ifNull(nd.drop_cost, 0) - ifNull(d.cost, 0)) / greatest(b.active_users, 1), 12) AS avg_cost,
            b.avg_traces_per_user AS avg_traces_per_user,
            b.error_rate AS error_rate,
            round(b.raw_cost - ifNull(nd.drop_cost, 0) - ifNull(d.cost, 0), 12) AS cost_known_subtotal,
            toInt64(b.known_cost_fact_count) + ifNull(nd.delta_priced, 0) - toInt64(ifNull(d.priced, 0)) AS known_cost_fact_count,
            toInt64(b.unknown_cost_fact_count) + toInt64(ifNull(nd.add_unpriced, 0)) - toInt64(ifNull(d.unpriced, 0)) AS unknown_cost_fact_count
        FROM base_buckets AS b
        LEFT JOIN normal_deltas AS nd ON nd.time_bucket = b.time_bucket
        LEFT JOIN deduct_buckets AS d ON d.time_bucket = b.time_bucket
        ORDER BY time_bucket"""  # noqa: S608 - fragments built in code; values are bound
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
            uniqExact(used.trace) AS trace_count,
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
