"""Exact direct-write session/user analytics over CH25 ``spans``."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from tracer.services.clickhouse.query_builders.base import NIL_UUID, BaseQueryBuilder
from tracer.services.clickhouse.query_builders.trace_usage import (
    SUMMARY_NAME,
    usage_aggregate_sql,
    usage_coverage_sql,
)
from tracer.services.clickhouse.v2.id_remap_sql import (
    resolved_id_expr,
    survivor_map_subquery,
)

_USAGE_COVERAGE = usage_coverage_sql(attrs="attrs_string", include_summary=True)


def _latest_usage_state_sql() -> str:
    """Latest-version span usage fields packed into one argMax state."""
    return f"""
                argMax(
                    tuple(
                        ifNull(parent_span_id, ''),
                        if(
                            ifNull(name, '') = '{SUMMARY_NAME}',
                            '{SUMMARY_NAME}',
                            ''
                        ),
                        ifNull(observation_type, ''),
                        ifNull(cost, 0),
                        ifNull(total_tokens, 0),
                        ifNull(prompt_tokens, 0),
                        ifNull(completion_tokens, 0),
                        {_USAGE_COVERAGE}
                    ),
                    _version
                ) AS latest_usage_state,
                tupleElement(latest_usage_state, 1) AS latest_parent_span_id,
                tupleElement(latest_usage_state, 2) AS latest_name,
                tupleElement(latest_usage_state, 3) AS latest_observation_type,
                tupleElement(latest_usage_state, 4) AS latest_cost,
                tupleElement(latest_usage_state, 5) AS latest_total_tokens,
                tupleElement(latest_usage_state, 6) AS latest_prompt_tokens,
                tupleElement(latest_usage_state, 7) AS latest_completion_tokens,
                tupleElement(latest_usage_state, 8) AS latest_usage_coverage"""


class SessionAnalyticsQueryBuilderV2(BaseQueryBuilder):
    """Build bounded, latest-live analytics without legacy routing or PG spans."""

    TABLE = "spans"

    def __init__(
        self,
        project_id: str,
        *,
        filters: list[dict] | None = None,
        end_user_ids: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id=project_id, **kwargs)
        self.filters = filters
        self.end_user_ids = tuple(str(value) for value in (end_user_ids or []))
        self.start_date: datetime | None = None
        self.end_date: datetime | None = None
        if filters is not None:
            self.start_date, self.end_date = self.parse_time_range(
                filters,
                strict=True,
            )

    def build(self) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError(
            "Use a specific session/user analytics query method instead."
        )

    def _time_scope(self, params: dict[str, Any]) -> str:
        if self.start_date is None or self.end_date is None:
            return ""
        params["window_start"] = self.start_date
        params["window_end"] = self.end_date
        return (
            "\n              AND start_time >= %(window_start)s"
            "\n              AND start_time < %(window_end)s"
        )

    def build_session_metrics_query(
        self,
        session_ids: list[str],
    ) -> tuple[str, dict[str, Any]]:
        ids = tuple(dict.fromkeys(str(value) for value in session_ids if value))
        if not ids:
            return "SELECT NULL WHERE 0", dict(self.params)

        params = {**self.params, "session_ids": ids}
        time_scope = self._time_scope(params)
        ts_map = survivor_map_subquery("trace_session_id_remap")
        resolved_session = resolved_id_expr("latest_trace_session_id", "ts_remap")
        usage_state = _latest_usage_state_sql()
        usage_agg = usage_aggregate_sql(coverage="usage_coverage", materialized=True)
        query = f"""
        WITH
        ts_survivor_map AS ({ts_map}),
        candidate_span_identities AS (
            SELECT DISTINCT project_id, trace_id, id, start_time
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{time_scope}
              AND (
                  trace_session_id IN %(session_ids)s
                  OR trace_session_id IN (
                      SELECT any_id FROM ts_survivor_map
                      WHERE survivor_id IN %(session_ids)s
                  )
              )
        ),
        latest_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                start_time,
                argMax(tuple(trace_session_id), _version).1
                    AS latest_trace_session_id,
                argMax(tuple(end_time), _version).1 AS latest_end_time,{usage_state},
                argMax(is_deleted, _version) AS latest_is_deleted
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{time_scope}
              AND (project_id, trace_id, id, start_time) IN (
                  SELECT project_id, trace_id, id, start_time
                  FROM candidate_span_identities
              )
            GROUP BY project_id, trace_id, id, start_time
        ),
        resolved_spans AS (
            SELECT
                {resolved_session} AS trace_session_id,
                project_id,
                trace_id,
                id,
                start_time,
                latest_end_time AS end_time,
                latest_parent_span_id AS parent_span_id,
                latest_name AS name,
                latest_observation_type AS observation_type,
                latest_cost AS cost,
                latest_total_tokens AS total_tokens,
                latest_prompt_tokens AS prompt_tokens,
                latest_completion_tokens AS completion_tokens,
                latest_usage_coverage AS usage_coverage
            FROM latest_spans
            LEFT JOIN ts_survivor_map AS ts_remap
                ON latest_trace_session_id = ts_remap.any_id
            WHERE latest_is_deleted = 0
              AND {resolved_session} IN %(session_ids)s
        ),
        trace_usage AS (
            SELECT
                trace_session_id,
                project_id,
                trace_id,
                min(start_time) AS trace_start_time,
                max(start_time) AS trace_last_start_time,
                max(coalesce(end_time, start_time)) AS trace_end_time,
                {usage_agg}
            FROM resolved_spans
            GROUP BY trace_session_id, project_id, trace_id
        ),
        trace_metrics AS (
            SELECT
                trace_session_id,
                trace_id,
                trace_start_time,
                trace_last_start_time,
                trace_end_time,
                usage_metrics.2 AS usage_cost,
                usage_metrics.3 AS usage_total_tokens
            FROM trace_usage
            ARRAY JOIN trace_usage_metrics AS usage_metrics
        )
        SELECT
            trace_session_id,
            min(trace_start_time) AS first_trace_time,
            max(trace_last_start_time) AS last_trace_time,
            uniqExact(trace_id) AS trace_count,
            sum(usage_total_tokens) AS total_tokens,
            if(
                countIf(isNull(usage_cost)) > 0,
                CAST(NULL, 'Nullable(Float64)'),
                coalesce(sum(usage_cost), 0)
            ) AS total_cost,
            min(trace_start_time) AS started_at,
            max(trace_end_time) AS ended_at
        FROM trace_metrics
        GROUP BY trace_session_id
        """
        return query, params

    def build_user_stats_query(self, user_id: str) -> tuple[str, dict[str, Any]]:
        params = {**self.params, "user_id": str(user_id)}
        time_scope = self._time_scope(params)
        eu_map = survivor_map_subquery("end_user_id_remap")
        ts_map = survivor_map_subquery("trace_session_id_remap")
        resolved_user = resolved_id_expr("latest_end_user_id", "eu_remap")
        resolved_session = resolved_id_expr("latest_trace_session_id", "ts_remap")
        usage_state = _latest_usage_state_sql()
        usage_agg = usage_aggregate_sql(coverage="usage_coverage", materialized=True)
        query = f"""
        WITH
        eu_survivor_map AS ({eu_map}),
        ts_survivor_map AS ({ts_map}),
        candidate_span_identities AS (
            SELECT DISTINCT project_id, trace_id, id, start_time
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{time_scope}
              AND (
                  end_user_id = %(user_id)s
                  OR end_user_id IN (
                      SELECT any_id FROM eu_survivor_map
                      WHERE survivor_id = %(user_id)s
                  )
              )
        ),
        latest_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                start_time,
                argMax(tuple(end_user_id), _version).1 AS latest_end_user_id,
                argMax(tuple(trace_session_id), _version).1
                    AS latest_trace_session_id,{usage_state},
                argMax(is_deleted, _version) AS latest_is_deleted
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{time_scope}
              AND (project_id, trace_id, id, start_time) IN (
                  SELECT project_id, trace_id, id, start_time
                  FROM candidate_span_identities
              )
            GROUP BY project_id, trace_id, id, start_time
        ),
        resolved_spans AS (
            SELECT
                {resolved_user} AS end_user_id,
                {resolved_session} AS trace_session_id,
                project_id,
                trace_id,
                id,
                start_time,
                latest_parent_span_id AS parent_span_id,
                latest_name AS name,
                latest_observation_type AS observation_type,
                latest_cost AS cost,
                latest_total_tokens AS total_tokens,
                latest_prompt_tokens AS prompt_tokens,
                latest_completion_tokens AS completion_tokens,
                latest_usage_coverage AS usage_coverage
            FROM latest_spans
            LEFT JOIN eu_survivor_map AS eu_remap
                ON latest_end_user_id = eu_remap.any_id
            LEFT JOIN ts_survivor_map AS ts_remap
                ON latest_trace_session_id = ts_remap.any_id
            WHERE latest_is_deleted = 0
              AND {resolved_user} = %(user_id)s
        ),
        trace_usage AS (
            SELECT
                project_id,
                trace_id,
                min(start_time) AS trace_first_seen,
                max(start_time) AS trace_last_seen,
                uniqExactIfState(
                    trace_session_id,
                    isNotNull(trace_session_id)
                    AND trace_session_id != toUUID('{NIL_UUID}')
                ) AS session_count_state,
                {usage_agg}
            FROM resolved_spans
            GROUP BY project_id, trace_id
        ),
        trace_metrics AS (
            SELECT
                trace_first_seen,
                trace_last_seen,
                session_count_state,
                usage_metrics.2 AS usage_cost,
                usage_metrics.3 AS usage_total_tokens
            FROM trace_usage
            ARRAY JOIN trace_usage_metrics AS usage_metrics
        )
        SELECT
            uniqExactIfMerge(session_count_state) AS session_count,
            sum(usage_total_tokens) AS total_tokens,
            if(
                countIf(isNull(usage_cost)) > 0,
                CAST(NULL, 'Nullable(Float64)'),
                coalesce(sum(usage_cost), 0)
            ) AS total_cost,
            min(trace_first_seen) AS first_seen,
            max(trace_last_seen) AS last_seen
        FROM trace_metrics
        """
        return query, params

    def build_session_navigation_query(
        self, *, message_refs: bool = True
    ) -> tuple[str, dict[str, Any]]:
        """Return latest-live session aggregates and root messages in one read.

        ``message_refs=False`` (the navigation's filters and sorts read no
        message) keeps the stored column even while the store is readable:
        nothing reads the messages, so no row carries a content ref.
        """

        params = dict(self.params)
        time_scope = self._time_scope(params)
        ts_map = survivor_map_subquery("trace_session_id_remap")
        eu_map = survivor_map_subquery("end_user_id_remap")
        resolved_session = resolved_id_expr("latest_trace_session_id", "ts_remap")
        resolved_user = resolved_id_expr("latest_end_user_id", "eu_remap")
        usage_state = _latest_usage_state_sql()
        usage_agg = usage_aggregate_sql(coverage="usage_coverage", materialized=True)
        user_predicate = ""
        if self.end_user_ids:
            params["end_user_ids"] = self.end_user_ids
            user_predicate = f"AND {resolved_user} IN %(end_user_ids)s"
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            trajectory_read_state,
        )

        # While the store is readable, each root's message is a content ref
        # (``trajectory_refs``): the caller hydrates the ones it reads under
        # the read state this SQL was built with (one snapshot for both).
        message_value = "input"
        if message_refs and trajectory_read_state().projects_pointers:
            from tracer.services.clickhouse.v2.trajectory_refs import content_ref_sql

            message_value = content_ref_sql("input")

        query = f"""
        WITH
        ts_survivor_map AS ({ts_map}),
        eu_survivor_map AS ({eu_map}),
        candidate_span_identities AS (
            SELECT DISTINCT project_id, trace_id, id, start_time
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{time_scope}
              AND isNotNull(trace_session_id)
              AND trace_session_id != toUUID('{NIL_UUID}')
        ),
        latest_spans AS (
            SELECT
                project_id,
                trace_id,
                id,
                start_time,
                argMax(tuple(trace_session_id), _version).1
                    AS latest_trace_session_id,
                argMax(tuple(end_user_id), _version).1 AS latest_end_user_id,
                argMax(tuple(end_time), _version).1 AS latest_end_time,
                argMax(tuple({message_value}), _version).1 AS latest_input,{usage_state},
                argMax(is_deleted, _version) AS latest_is_deleted
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}{time_scope}
              AND (project_id, trace_id, id, start_time) IN (
                  SELECT project_id, trace_id, id, start_time
                  FROM candidate_span_identities
              )
            GROUP BY project_id, trace_id, id, start_time
        ),
        resolved_spans AS (
            SELECT
                {resolved_session} AS trace_session_id,
                {resolved_user} AS end_user_id,
                project_id,
                trace_id,
                id,
                start_time,
                latest_end_time AS end_time,
                latest_parent_span_id AS parent_span_id,
                latest_input AS input,
                latest_name AS name,
                latest_observation_type AS observation_type,
                latest_cost AS cost,
                latest_total_tokens AS total_tokens,
                latest_prompt_tokens AS prompt_tokens,
                latest_completion_tokens AS completion_tokens,
                latest_usage_coverage AS usage_coverage
            FROM latest_spans
            LEFT JOIN ts_survivor_map AS ts_remap
                ON latest_trace_session_id = ts_remap.any_id
            LEFT JOIN eu_survivor_map AS eu_remap
                ON latest_end_user_id = eu_remap.any_id
            WHERE latest_is_deleted = 0
              AND isNotNull({resolved_session})
              AND {resolved_session} != toUUID('{NIL_UUID}')
              {user_predicate}
        ),
        trace_usage AS (
            SELECT
                trace_session_id,
                project_id,
                trace_id,
                min(start_time) AS trace_start_time,
                max(coalesce(end_time, start_time)) AS trace_end_time,
                argMinIf(input, start_time, parent_span_id = '')
                    AS trace_first_message,
                minIf(start_time, parent_span_id = '') AS trace_first_root_time,
                argMaxIf(input, start_time, parent_span_id = '')
                    AS trace_last_message,
                maxIf(start_time, parent_span_id = '') AS trace_last_root_time,
                countIf(parent_span_id = '') > 0 AS has_root,
                {usage_agg}
            FROM resolved_spans
            GROUP BY trace_session_id, project_id, trace_id
        ),
        trace_metrics AS (
            SELECT
                trace_session_id,
                trace_id,
                trace_start_time,
                trace_end_time,
                trace_first_message,
                trace_first_root_time,
                trace_last_message,
                trace_last_root_time,
                has_root,
                usage_metrics.2 AS usage_cost,
                usage_metrics.3 AS usage_total_tokens
            FROM trace_usage
            ARRAY JOIN trace_usage_metrics AS usage_metrics
        )
        SELECT
            trace_session_id,
            min(trace_start_time) AS started_at,
            max(trace_end_time) AS ended_at,
            uniqExact(trace_id) AS trace_count,
            sum(usage_total_tokens) AS total_tokens,
            if(
                countIf(isNull(usage_cost)) > 0,
                CAST(NULL, 'Nullable(Float64)'),
                coalesce(sum(usage_cost), 0)
            ) AS total_cost,
            argMinIf(trace_first_message, trace_first_root_time, has_root)
                AS first_message,
            argMaxIf(trace_last_message, trace_last_root_time, has_root)
                AS last_message
        FROM trace_metrics
        GROUP BY trace_session_id
        ORDER BY started_at DESC, trace_session_id DESC
        """
        return query, params


__all__ = ["SessionAnalyticsQueryBuilderV2"]
