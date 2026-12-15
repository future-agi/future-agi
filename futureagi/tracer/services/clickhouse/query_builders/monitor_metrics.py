"""
Monitor Metrics Query Builder for ClickHouse.

Replaces the PostgreSQL ORM queries in ``tracer.utils.monitor`` and
``tracer.utils.monitor_graphs`` with ClickHouse-native SQL.

Supports all metric types defined in ``MonitorMetricTypeChoices``:
- COUNT_OF_ERRORS
- ERROR_RATES_FOR_FUNCTION_CALLING
- ERROR_FREE_SESSION_RATES
- SERVICE_PROVIDER_ERROR_RATES
- LLM_API_FAILURE_RATES
- SPAN_RESPONSE_TIME
- LLM_RESPONSE_TIME
- TOKEN_USAGE
- DAILY_TOKENS_SPENT
- MONTHLY_TOKENS_SPENT
- DAILY_COST
- EVALUATION_METRICS

Three query modes:
- ``build_metric_value_query`` -- returns a single scalar value
- ``build_historical_stats_query`` -- returns mean/stddev for a window
- ``build_time_series_query`` -- returns time-bucketed series
"""

from datetime import UTC, datetime
from typing import Any

import structlog

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.models.observation_span import EvalEntryStatus
from tracer.services.clickhouse.eval_logger_table import (
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder, _parse_dt
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.v2.id_remap_sql import (
    remap_left_join,
    resolved_id_expr,
)

logger = structlog.get_logger(__name__)

SPANS_TABLE = "spans"
SESSION_REMAP_TABLE = "trace_session_id_remap"
_HOUR_SECONDS = 3_600
_DAY_SECONDS = 86_400
_ROLLING_DAILY_METRICS = (
    MonitorMetricTypeChoices.DAILY_COST,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
)

# Time-series buckets: to epoch seconds, integer-divide by the frequency to
# floor to the bucket boundary, back to DateTime (300s: 12:07:43 -> 12:05:00).
# Both bucket on span ``start_time`` (event time — when it happened in the
# user's system); the eval table has no span-time column, so its series joins
# spans. The latest-live eval subquery projects that time as
# ``span_start_time`` so the outer aggregation never relies on a hidden JOIN
# alias.
_TIME_BUCKET_EXPR = (
    "toDateTime(intDiv(toUInt32(start_time), %(freq_seconds)s) * %(freq_seconds)s)"
)
_EVAL_SPAN_BUCKET_EXPR = (
    "toDateTime(intDiv(toUInt32(span_start_time), %(freq_seconds)s) * %(freq_seconds)s)"
)

# Statuses whose rows carry no real value (NULL outputs). NOT IN keeps legacy
# empty/NULL-status rows counted as completed (mirrors span_list.py).
_EVAL_NON_VALUE_STATUSES = ", ".join(
    f"'{s.value}'" for s in EvalEntryStatus if s is not EvalEntryStatus.COMPLETED
)


def _to_utc_ts(val: datetime) -> int:
    """Convert a datetime into UTC Unix epoch seconds."""
    parsed = _parse_dt(val)
    if parsed is None:
        raise ValueError(f"Invalid datetime value: {val!r}")
    return int(parsed.replace(tzinfo=UTC).timestamp())


def _pruned_window(start_param: str, end_param: str) -> str:
    """Half-open exact start_time window ``[start, end)`` + padded created_at guard.

    Event-time semantics: alerts, graphs and baselines all measure when the
    activity happened in the user's system (``start_time`` — also the partition
    key, so the exact window prunes directly), never ingest time. Half-open
    (``>= start AND < end``) so a span on the boundary is never claimed by two
    adjacent windows (matters for trailing spend sums; harmless elsewhere).
    The padded ``created_at`` lower bound only guards against clock-skewed
    producers reporting future ``start_time``. Blind spot: a span ingested
    after its window was evaluated is never counted.
    TODO: offset evaluation windows by ingest lag.
    """
    return (
        f"start_time >= %({start_param})s AND start_time < %({end_param})s "
        f"AND created_at >= %({start_param})s - INTERVAL 1 DAY"
    )


class MonitorMetricsQueryBuilder(BaseQueryBuilder):
    """Build ClickHouse queries for monitor metric evaluation and graphing.

    Args:
        project_id: Project UUID string.
        filters: Raw monitor filters dict (the same JSON stored on the
            ``UserAlertMonitor.filters`` field).  These are translated to
            ClickHouse WHERE clauses via :class:`ClickHouseFilterBuilder`.
        eval_config_id: UUID string of the eval config (only needed for
            ``EVALUATION_METRICS``).
        eval_output_type: One of ``"SCORE"``, ``"PASS_FAIL"``, ``"CHOICES"``
            (only needed for ``EVALUATION_METRICS``).
        threshold_metric_value: The threshold metric value from the monitor
            (used for PASS_FAIL and CHOICES eval types).
    """

    def __init__(
        self,
        project_id: str,
        filters: dict | None = None,
        eval_config_id: str | None = None,
        eval_output_type: str | None = None,
        threshold_metric_value: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id, **kwargs)
        self.raw_filters = filters or {}
        self.eval_config_id = eval_config_id
        self.eval_output_type = eval_output_type
        self.threshold_metric_value = threshold_metric_value

        # Translate monitor filters to CH WHERE fragments
        self._filter_clause = ""
        self._filter_params: dict[str, Any] = {}
        self._translate_filters()

    @staticmethod
    def _eval_choice_match_expr(param_name: str = "choice_val") -> str:
        """Choice membership in the JSON list (PG parity: list containment only)."""
        return f"has(JSONExtract(output_str_list, 'Array(String)'), %({param_name})s)"

    def _translate_filters(self) -> None:
        """Translate raw monitor filter JSON into CH WHERE clause fragments."""
        ch_conditions: list[str] = []
        params: dict[str, Any] = {}

        if not self.raw_filters:
            self._filter_clause = ""
            self._filter_params = {}
            return

        # QUERY_MODE_SPAN: attr filters apply to the span row itself (PG
        # parity; alerts count only matching spans) as inline predicates —
        # unlike the dashboard's trace-scoped membership subquery. The
        # date-scope seams stay on for the subqueries some filter types
        # (end-user, score) still emit; %(start_date)s is bound per build.
        fb = ClickHouseFilterBuilder(
            table=SPANS_TABLE,
            score_date_scope=True,
            span_date_scope=True,
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN,
            project_id=self.project_id,
            project_ids=self.project_ids,
        )

        for key, value in self.raw_filters.items():
            if key == "span_attributes_filters" and isinstance(value, list):
                clause, p = fb.translate(value)
                if clause:
                    ch_conditions.append(clause)
                    params.update(p)
            elif key == "observation_type":
                pname = "mf_obs_type"
                if isinstance(value, list):
                    if value:
                        params[pname] = tuple(value)
                        ch_conditions.append(f"observation_type IN %({pname})s")
                    else:
                        # PG Q(observation_type__in=[]) was always-false.
                        ch_conditions.append("1 = 0")
                elif isinstance(value, str):
                    params[pname] = value
                    ch_conditions.append(f"observation_type = %({pname})s")
                else:
                    raise ValueError(
                        f"Invalid value for observation_type filter: {value!r}"
                    )
            elif key == "project_id":
                # Already handled by project_where()
                pass
            else:
                logger.info("monitor_filter_key_ignored", key=key)

        self._filter_clause = " AND ".join(ch_conditions) if ch_conditions else ""
        self._filter_params = params

    def build(self) -> tuple[str, dict[str, Any]]:
        """Not used directly -- use build_metric_value_query or build_time_series_query."""
        raise NotImplementedError(
            "Use build_metric_value_query() or build_time_series_query() instead."
        )

    # ------------------------------------------------------------------
    # Metric value query (single scalar)
    # ------------------------------------------------------------------

    def build_metric_value_query(
        self,
        metric_type: str,
        start_time: datetime,
        end_time: datetime,
    ) -> tuple[str, dict[str, Any]]:
        """Build a query that returns a single metric value for the time window.

        Returns:
            A ``(query_string, params_dict)`` tuple. The query returns a single
            row with a ``value`` column.
        """
        params = dict(self.params)
        params.update(self._filter_params)
        params["start_time"] = _parse_dt(start_time)
        params["end_time"] = _parse_dt(end_time)
        # Bound for the filter builder's date-scoped subqueries (span/score
        # membership) — see _translate_filters.
        params["start_date"] = params["start_time"]

        base_where = self._spans_base_where()
        time_win = f"AND {_pruned_window('start_time', 'end_time')}"

        if metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS:
            query = f"""
                SELECT count() AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
                  AND status = 'ERROR'
            """

        elif metric_type == MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING:
            query = f"""
                SELECT
                    CASE WHEN count() = 0 THEN NULL
                         ELSE countIf(status = 'ERROR') / count()
                    END AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
                  AND observation_type = 'tool'
            """

        elif metric_type == MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES:
            # Resolve session ids through the remap before grouping so old/new
            # aliases of one logical session count once (see session_analytics).
            remap_join = remap_left_join("rs.trace_session_id", SESSION_REMAP_TABLE)
            resolved_ts = resolved_id_expr("rs.trace_session_id")
            query = f"""
                SELECT
                    CASE WHEN uniq(trace_session_id) = 0 THEN NULL
                         ELSE uniqIf(trace_session_id, error_count = 0) / uniq(trace_session_id)
                    END AS value
                FROM (
                    SELECT
                        {resolved_ts} AS trace_session_id,
                        countIf(rs.status = 'ERROR') AS error_count
                    FROM (
                        SELECT trace_session_id, status
                        FROM {SPANS_TABLE}
                        {base_where}
                          {time_win}
                          AND trace_session_id IS NOT NULL
                    ) AS rs
                    {remap_join}
                    GROUP BY {resolved_ts}
                )
            """

        elif metric_type == MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES:
            query = f"""
                SELECT
                    CASE WHEN uniq(provider) = 0 THEN NULL
                         ELSE uniqIf(provider, error_count = 0) / uniq(provider)
                    END AS value
                FROM (
                    SELECT
                        provider,
                        countIf(status = 'ERROR') AS error_count
                    FROM {SPANS_TABLE}
                    {base_where}
                      {time_win}
                      AND provider != ''
                    GROUP BY provider
                )
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_API_FAILURE_RATES:
            query = f"""
                SELECT
                    CASE WHEN count() = 0 THEN NULL
                         ELSE countIf(status = 'ERROR') / count()
                    END AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
                  AND observation_type = 'llm'
            """

        elif metric_type == MonitorMetricTypeChoices.SPAN_RESPONSE_TIME:
            query = f"""
                SELECT ifNotFinite(avg(latency_ms), NULL) AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_RESPONSE_TIME:
            query = f"""
                SELECT ifNotFinite(avg(latency_ms), NULL) AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
                  AND observation_type = 'llm'
            """

        elif metric_type in (
            MonitorMetricTypeChoices.TOKEN_USAGE,
            MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
            MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
        ):
            # No token data must yield NULL (PG Sum parity), not 0 — a 0 would
            # falsely fire LESS_THAN spend monitors. v2 total_tokens is
            # non-Nullable (PG NULL → 0), so "no data" = no nonzero rows.
            # DAILY/MONTHLY differ only by the trailing window (ch_start override
            # in the evaluator), not the SQL.
            query = f"""
                SELECT
                    CASE WHEN countIf(total_tokens != 0) = 0 THEN NULL
                         ELSE sum(total_tokens)
                    END AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
            """

        elif metric_type == MonitorMetricTypeChoices.DAILY_COST:
            query = f"""
                SELECT
                    CASE WHEN countIf(cost != 0) = 0 THEN NULL
                         ELSE sum(toFloat64(cost))
                    END AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
            """

        elif metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
            query, params = self._build_eval_metric_value_query(params)

        else:
            query = "SELECT NULL AS value"

        return query, params

    # Eval SQL reads the eval-logger table AND embeds a spans membership
    # subquery whose monitor-filter fragment carries v1 map tokens (span_attr_*),
    # so it must go THROUGH the v2 rewrite; the not-deleted predicate uses the
    # rewrite-safe (deleted-based) form, so no exclusion is needed. These are
    # reached via the EVALUATION_METRICS branch of the public build_* dispatch.

    def _build_eval_metric_value_query(
        self, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Build the eval metric value query against the configured eval-logger table."""
        if not self.eval_config_id:
            return "SELECT NULL AS value", params

        params["eval_config_id"] = self.eval_config_id

        eval_rows = self._eval_rows_source()

        if self.eval_output_type == "SCORE":
            query = f"""
                SELECT ifNotFinite(avg(output_float), NULL) AS value
                FROM {eval_rows}
            """
        elif self.eval_output_type == "PASS_FAIL":
            output_bool_val = 1 if self.threshold_metric_value == "Passed" else 0
            params["output_bool_val"] = output_bool_val
            # Only rows with a verdict count. A window with none yields NULL
            # (no data), so a threshold monitor does not fire on it.
            query = f"""
                SELECT ifNotFinite(avgIf(
                    CASE WHEN output_bool = %(output_bool_val)s THEN 1.0 ELSE 0.0 END,
                    output_bool IS NOT NULL
                ), NULL) AS value
                FROM {eval_rows}
            """
        elif self.eval_output_type == "CHOICES":
            if not self.threshold_metric_value:
                return "SELECT NULL AS value", params
            params["choice_val"] = self.threshold_metric_value
            choice_match = self._eval_choice_match_expr()
            query = f"""
                SELECT ifNotFinite(avg(
                    CASE WHEN {choice_match} THEN 1.0 ELSE 0.0 END
                ), NULL) AS value
                FROM {eval_rows}
            """
        else:
            query = "SELECT NULL AS value"

        return query, params

    # ------------------------------------------------------------------
    # Historical stats query (mean + stddev)
    # ------------------------------------------------------------------

    def build_historical_stats_query(
        self,
        metric_type: str,
        start_time: datetime,
        end_time: datetime,
        interval_kind: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Build a query that returns mean and stddev for historical analysis.

        Per-row stats for rate/latency metrics (population stddev, PG parity);
        calendar-bucketed stats for count/token metrics (``interval_kind`` =
        minute/hour/day/month, sample stddev — parity with the old
        ``Trunc`` + ``statistics.stdev`` path).

        Returns:
            A ``(query_string, params_dict)`` tuple with ``mean`` and ``stddev`` columns.
        """
        params = dict(self.params)
        params.update(self._filter_params)
        params["start_time"] = _parse_dt(start_time)
        params["end_time"] = _parse_dt(end_time)
        # Bound for the filter builder's date-scoped subqueries (span/score
        # membership) — see _translate_filters.
        params["start_date"] = params["start_time"]

        base_where = self._spans_base_where()
        time_win = f"AND {_pruned_window('start_time', 'end_time')}"

        if metric_type == MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING:
            query = f"""
                SELECT
                    ifNotFinite(avg(is_error), NULL) AS mean,
                    ifNotFinite(stddevPop(is_error), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN status = 'ERROR' THEN 1.0 ELSE 0.0 END AS is_error
                    FROM {SPANS_TABLE}
                    {base_where}
                      {time_win}
                      AND observation_type = 'tool'
                )
            """

        elif metric_type == MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES:
            remap_join = remap_left_join("rs.trace_session_id", SESSION_REMAP_TABLE)
            resolved_ts = resolved_id_expr("rs.trace_session_id")
            query = f"""
                SELECT
                    ifNotFinite(avg(is_error_free), NULL) AS mean,
                    ifNotFinite(stddevPop(is_error_free), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN countIf(rs.status = 'ERROR') > 0 THEN 0.0 ELSE 1.0 END AS is_error_free
                    FROM (
                        SELECT trace_session_id, status
                        FROM {SPANS_TABLE}
                        {base_where}
                          {time_win}
                          AND trace_session_id IS NOT NULL
                    ) AS rs
                    {remap_join}
                    GROUP BY {resolved_ts}
                )
            """

        elif metric_type == MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES:
            query = f"""
                SELECT
                    ifNotFinite(avg(is_error_free), NULL) AS mean,
                    ifNotFinite(stddevPop(is_error_free), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN countIf(status = 'ERROR') > 0 THEN 0.0 ELSE 1.0 END AS is_error_free
                    FROM {SPANS_TABLE}
                    {base_where}
                      {time_win}
                      AND provider != ''
                    GROUP BY provider
                )
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_API_FAILURE_RATES:
            query = f"""
                SELECT
                    ifNotFinite(avg(is_error), NULL) AS mean,
                    ifNotFinite(stddevPop(is_error), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN status = 'ERROR' THEN 1.0 ELSE 0.0 END AS is_error
                    FROM {SPANS_TABLE}
                    {base_where}
                      {time_win}
                      AND observation_type = 'llm'
                )
            """

        elif metric_type == MonitorMetricTypeChoices.SPAN_RESPONSE_TIME:
            query = f"""
                SELECT
                    ifNotFinite(avg(latency_ms), NULL) AS mean,
                    ifNotFinite(stddevPop(latency_ms), NULL) AS stddev
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_RESPONSE_TIME:
            query = f"""
                SELECT
                    ifNotFinite(avg(latency_ms), NULL) AS mean,
                    ifNotFinite(stddevPop(latency_ms), NULL) AS stddev
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
                  AND observation_type = 'llm'
            """

        elif metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
            query, params = self._build_eval_stats_query(params)

        elif metric_type in (
            MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            MonitorMetricTypeChoices.TOKEN_USAGE,
            MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
            MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
            MonitorMetricTypeChoices.DAILY_COST,
        ):
            # Stats over calendar-aligned buckets. Empty result collapses to
            # (0, 0), a single bucket to (value, 0), and no-token / no-cost
            # buckets are skipped (v2 total_tokens and cost are non-Nullable) —
            # matching the old Python path. Buckets are on start_time (event
            # time), the same axis as the window — no out-of-window trailing
            # bucket.
            bucket_fn = self.time_bucket_expr(interval_kind or "hour")
            if metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS:
                agg = "countIf(status = 'ERROR')"
            elif metric_type == MonitorMetricTypeChoices.DAILY_COST:
                agg = (
                    "CASE WHEN countIf(cost != 0) = 0 THEN NULL "
                    "ELSE sum(toFloat64(cost)) END"
                )
            else:
                agg = "nullIf(sum(total_tokens), 0)"
            query = f"""
                SELECT
                    coalesce(ifNotFinite(avg(bucket_value), 0), 0) AS mean,
                    coalesce(ifNotFinite(stddevSamp(bucket_value), 0), 0) AS stddev
                FROM (
                    SELECT
                        {bucket_fn}(start_time) AS bucket_ts,
                        {agg} AS bucket_value
                    FROM {SPANS_TABLE}
                    {base_where}
                      {time_win}
                    GROUP BY bucket_ts
                )
            """

        else:
            query = "SELECT NULL AS mean, NULL AS stddev"

        return query, params

    def _build_eval_stats_query(
        self, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Build eval metric stats (mean/stddev) query."""
        if not self.eval_config_id:
            return "SELECT NULL AS mean, NULL AS stddev", params

        params["eval_config_id"] = self.eval_config_id
        eval_rows = self._eval_rows_source()

        if self.eval_output_type == "SCORE":
            query = f"""
                SELECT
                    ifNotFinite(avg(output_float), NULL) AS mean,
                    ifNotFinite(stddevPop(output_float), NULL) AS stddev
                FROM {eval_rows}
            """
        elif self.eval_output_type == "PASS_FAIL":
            output_bool_val = 1 if self.threshold_metric_value == "Passed" else 0
            params["output_bool_val"] = output_bool_val
            query = f"""
                SELECT
                    ifNotFinite(avg(pass_value), NULL) AS mean,
                    ifNotFinite(stddevPop(pass_value), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN output_bool = %(output_bool_val)s THEN 1.0 ELSE 0.0 END AS pass_value
                    FROM {eval_rows}
                    WHERE output_bool IS NOT NULL
                )
            """
        elif self.eval_output_type == "CHOICES":
            if not self.threshold_metric_value:
                return "SELECT NULL AS mean, NULL AS stddev", params
            params["choice_val"] = self.threshold_metric_value
            choice_match = self._eval_choice_match_expr()
            query = f"""
                SELECT
                    ifNotFinite(avg(choice_value), NULL) AS mean,
                    ifNotFinite(stddevPop(choice_value), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN {choice_match} THEN 1.0 ELSE 0.0 END AS choice_value
                    FROM {eval_rows}
                )
            """
        else:
            query = "SELECT NULL AS mean, NULL AS stddev"

        return query, params

    # ------------------------------------------------------------------
    # Time series query (bucketed)
    # ------------------------------------------------------------------

    def build_time_series_query(
        self,
        metric_type: str,
        start_time: datetime,
        end_time: datetime,
        frequency_seconds: int,
    ) -> tuple[str, dict[str, Any]]:
        """Build a time-bucketed query for graph data.

        Returns:
            A ``(query_string, params_dict)`` tuple. The query returns rows with
            ``timestamp`` and ``value`` columns, ordered by timestamp.
        """
        params = dict(self.params)
        params.update(self._filter_params)
        params["start_time"] = _parse_dt(start_time)
        params["end_time"] = _parse_dt(end_time)
        # Bound for the filter builder's date-scoped subqueries (span/score
        # membership) — see _translate_filters.
        params["start_date"] = params["start_time"]
        params["freq_seconds"] = frequency_seconds

        bucket_expr = _TIME_BUCKET_EXPR

        base_where = self._spans_base_where()
        time_filter = f"AND {_pruned_window('start_time', 'end_time')}"

        if metric_type in (
            MonitorMetricTypeChoices.TOKEN_USAGE,
            MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
            MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
        ):
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    sum(total_tokens) AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_filter}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS:
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    countIf(status = 'ERROR') AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_filter}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.SPAN_RESPONSE_TIME:
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    avg(latency_ms) AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_filter}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_RESPONSE_TIME:
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    avg(latency_ms) AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_filter}
                  AND observation_type = 'llm'
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type in (
            MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING,
            MonitorMetricTypeChoices.LLM_API_FAILURE_RATES,
        ):
            obs_type = (
                "tool"
                if metric_type
                == MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING
                else "llm"
            )
            params["obs_type_ts"] = obs_type
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    CASE WHEN count() = 0 THEN 0
                         ELSE countIf(status = 'ERROR') / count()
                    END AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_filter}
                  AND observation_type = %(obs_type_ts)s
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES:
            remap_join = remap_left_join("rs.trace_session_id", SESSION_REMAP_TABLE)
            resolved_ts = resolved_id_expr("rs.trace_session_id")
            query = f"""
                SELECT
                    timestamp,
                    CASE WHEN uniq(trace_session_id) = 0 THEN 0
                         ELSE uniqIf(trace_session_id, error_count = 0) / uniq(trace_session_id)
                    END AS value
                FROM (
                    SELECT
                        {bucket_expr} AS timestamp,
                        {resolved_ts} AS trace_session_id,
                        countIf(rs.status = 'ERROR') AS error_count
                    FROM (
                        SELECT trace_session_id, status, start_time
                        FROM {SPANS_TABLE}
                        {base_where}
                          {time_filter}
                          AND trace_session_id IS NOT NULL
                    ) AS rs
                    {remap_join}
                    GROUP BY timestamp, {resolved_ts}
                )
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES:
            query = f"""
                SELECT
                    timestamp,
                    CASE WHEN uniq(provider) = 0 THEN 0
                         ELSE uniqIf(provider, error_count = 0) / uniq(provider)
                    END AS value
                FROM (
                    SELECT
                        {bucket_expr} AS timestamp,
                        provider,
                        countIf(status = 'ERROR') AS error_count
                    FROM {SPANS_TABLE}
                    {base_where}
                      {time_filter}
                      AND provider != ''
                    GROUP BY timestamp, provider
                )
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.DAILY_COST:
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    sum(toFloat64(cost)) AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_filter}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
            query, params = self._build_eval_time_series_query(params)

        else:
            query = "SELECT NULL AS timestamp, NULL AS value WHERE 1 = 0"

        return query, params

    @staticmethod
    def supports_rolling_daily_frequency(frequency_seconds: int) -> bool:
        """Return True when *frequency_seconds* aligns with one rolling-24h query."""
        return (
            isinstance(frequency_seconds, int)
            and not isinstance(frequency_seconds, bool)
            and frequency_seconds > 0
            and (
                frequency_seconds % _HOUR_SECONDS == 0
                or _DAY_SECONDS % frequency_seconds == 0
            )
        )

    def build_rolling_daily_time_series_query(
        self,
        metric_type: str,
        scan_start: datetime,
        end_time: datetime,
        *,
        first_bucket_start: datetime,
        frequency_seconds: int,
    ) -> tuple[str, dict[str, Any]]:
        """Build a single query returning trailing-24h daily spend per bucket.

        Aggregates spans once per aligned step across ``[scan_start, end_time)``,
        fills empty steps so rolling totals carry across gaps, and computes each
        bucket's trailing 24-hour sum with a ClickHouse ``RANGE`` window frame.
        """
        if metric_type not in _ROLLING_DAILY_METRICS:
            raise ValueError(f"Unsupported rolling daily metric_type: {metric_type!r}")
        if not self.supports_rolling_daily_frequency(frequency_seconds):
            raise ValueError(
                f"Unsupported rolling daily frequency_seconds: {frequency_seconds!r}"
            )

        params = dict(self.params)
        params.update(self._filter_params)
        params["start_time"] = _parse_dt(scan_start)
        params["end_time"] = _parse_dt(end_time)
        params["start_date"] = params["start_time"]

        fill_start_ts = _to_utc_ts(scan_start)
        fill_end_ts = _to_utc_ts(end_time)
        first_bucket_ts = _to_utc_ts(first_bucket_start)
        if fill_start_ts >= fill_end_ts:
            return "SELECT NULL AS timestamp, NULL AS value WHERE 1 = 0", params

        if metric_type == MonitorMetricTypeChoices.DAILY_COST:
            sum_expr = "sum(toFloat64(cost))"
            nonzero_expr = "countIf(cost != 0)"
        else:
            sum_expr = "sum(total_tokens)"
            nonzero_expr = "countIf(total_tokens != 0)"

        base_where = self._spans_base_where()
        time_filter = f"AND {_pruned_window('start_time', 'end_time')}"
        params["fill_start_ts"] = fill_start_ts
        params["fill_end_ts"] = fill_end_ts

        if frequency_seconds % _HOUR_SECONDS == 0:
            step_seconds = _HOUR_SECONDS
            window_preceding = _DAY_SECONDS - _HOUR_SECONDS
            bucket_expr = "toDateTime(toStartOfHour(assumeNotNull(start_time)), 'UTC')"
            bucket_alias = "hour"
            bucket_offset = frequency_seconds - _HOUR_SECONDS
            first_last_hour_ts = first_bucket_ts + bucket_offset
            params["first_last_hour_ts"] = first_last_hour_ts
            if bucket_offset == 0:
                outer_select = "hour AS timestamp, value"
                outer_where = "hour >= toDateTime(%(first_last_hour_ts)s, 'UTC')"
            else:
                outer_select = (
                    f"toDateTime(toUnixTimestamp(hour) - {bucket_offset}, 'UTC') "
                    "AS timestamp, value"
                )
                outer_where = (
                    "hour >= toDateTime(%(first_last_hour_ts)s, 'UTC') "
                    f"AND modulo(toUnixTimestamp(hour) - %(first_last_hour_ts)s, "
                    f"{frequency_seconds}) = 0"
                )
        else:
            step_seconds = frequency_seconds
            window_preceding = _DAY_SECONDS - frequency_seconds
            bucket_expr = (
                f"toDateTime(intDiv(toUnixTimestamp(assumeNotNull(start_time)), "
                f"{step_seconds}) * {step_seconds}, 'UTC')"
            )
            bucket_alias = "bucket"
            params["first_output_ts"] = first_bucket_ts
            outer_select = "bucket AS timestamp, value"
            outer_where = "bucket >= toDateTime(%(first_output_ts)s, 'UTC')"

        query = f"""
            SELECT
                {outer_select}
            FROM (
                SELECT
                    {bucket_alias},
                    if(sum(nonzero_cnt) OVER w = 0, NULL, sum(bucket_sum) OVER w) AS value
                FROM (
                    SELECT
                        {bucket_expr} AS {bucket_alias},
                        {sum_expr} AS bucket_sum,
                        {nonzero_expr} AS nonzero_cnt
                    FROM {SPANS_TABLE}
                    {base_where}
                      {time_filter}
                    GROUP BY {bucket_alias}
                    ORDER BY {bucket_alias} WITH FILL
                        FROM toDateTime(%(fill_start_ts)s, 'UTC')
                        TO toDateTime(%(fill_end_ts)s, 'UTC')
                        STEP {step_seconds}
                )
                WINDOW w AS (ORDER BY toUnixTimestamp({bucket_alias}) RANGE BETWEEN {window_preceding} PRECEDING AND CURRENT ROW)
            )
            WHERE {outer_where}
            ORDER BY timestamp
        """
        return query, params

    def _build_eval_time_series_query(
        self,
        params: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        """Build eval metric time-series query.

        Buckets on the joined SPAN's ``start_time`` (the user's application
        timeline): a low score must chart when the activity happened, not
        when the eval was computed — and late-computed evals must not emit
        buckets past the requested window.
        """
        if not self.eval_config_id:
            return "SELECT NULL AS timestamp, NULL AS value WHERE 1 = 0", params

        params["eval_config_id"] = self.eval_config_id
        eval_rows = self._eval_rows_source(include_span_start_time=True)
        bucket_expr = _EVAL_SPAN_BUCKET_EXPR

        if self.eval_output_type == "SCORE":
            agg = "avg(output_float)"
        elif self.eval_output_type == "PASS_FAIL":
            output_bool_val = 1 if self.threshold_metric_value == "Passed" else 0
            params["output_bool_val"] = output_bool_val
            agg = (
                "avgIf(CASE WHEN output_bool = %(output_bool_val)s "
                "THEN 1.0 ELSE 0.0 END, output_bool IS NOT NULL)"
            )
        elif self.eval_output_type == "CHOICES":
            if not self.threshold_metric_value:
                return "SELECT NULL AS timestamp, NULL AS value WHERE 1 = 0", params
            params["choice_val"] = self.threshold_metric_value
            choice_match = self._eval_choice_match_expr()
            agg = f"avg(CASE WHEN {choice_match} THEN 1.0 ELSE 0.0 END)"
        else:
            return "SELECT NULL AS timestamp, NULL AS value WHERE 1 = 0", params

        query = f"""
            SELECT
                {bucket_expr} AS timestamp,
                ifNotFinite({agg}, NULL) AS value
            FROM {eval_rows}
            GROUP BY timestamp
            ORDER BY timestamp
        """

        return query, params

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _spans_base_where(self) -> str:
        """Return the base WHERE clause for spans table queries."""
        clause = self.project_where()
        if self._filter_clause:
            clause += f" AND {self._filter_clause}"
        return clause

    def _eval_rows_source(self, *, include_span_start_time: bool = False) -> str:
        """Return bounded, latest-live eval rows for the monitor's span window.

        The span JOIN preserves event-time semantics and avoids materialising a
        production-sized ``IN`` set. Physical eval versions are collapsed only
        after config, partition and project/window pruning. Live/error/status
        predicates are deliberately outside that collapse so a newer tombstone
        or failed row cannot resurrect an older successful value.
        """
        eval_table, _ = eval_logger_source()
        _, live_predicate = eval_logger_source(
            "latest_eval", include_cdc_tombstone_guard=True
        )
        version_column = eval_logger_version_column(eval_table)
        span_cols = "id, start_time" if include_span_start_time else "id"
        span_projection = (
            ", sp.start_time AS span_start_time" if include_span_start_time else ""
        )
        return f"""
            (
                SELECT *
                FROM (
                    SELECT eval_scan.*{span_projection}
                    FROM {eval_table} AS eval_scan
                    INNER JOIN ({self._bounded_spans_subquery(span_cols)}) AS sp
                        ON eval_scan.observation_span_id = sp.id
                    PREWHERE eval_scan.custom_eval_config_id =
                        toUUID(%(eval_config_id)s)
                      AND eval_scan.created_at >=
                        %(start_time)s - INTERVAL 1 DAY
                    ORDER BY eval_scan.{version_column} DESC
                    LIMIT 1 BY eval_scan.id
                ) AS latest_eval
                WHERE {live_predicate}
                  AND latest_eval.error = 0
                  AND ifNull(latest_eval.output_str, '') != 'ERROR'
                  AND latest_eval.status NOT IN ({_EVAL_NON_VALUE_STATUSES})
            ) AS monitor_eval_rows
        """

    def _bounded_spans_subquery(self, select_cols: str = "id") -> str:
        """Metric-window-bounded spans subquery for eval membership."""
        filter_extra = f" AND {self._filter_clause}" if self._filter_clause else ""
        return (
            f"SELECT {select_cols} FROM {SPANS_TABLE} "
            f"WHERE {self.project_filter_sql()} "
            f"AND is_deleted = 0 "
            f"AND {_pruned_window('start_time', 'end_time')}"
            f"{filter_extra}"
        )
