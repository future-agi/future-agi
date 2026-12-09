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
- DAILY_COST (USD, sum of span cost)
- MONTHLY_TOKENS_SPENT
- EVALUATION_METRICS
- ANNOTATION_SCORE (scores on one annotation label, from ``model_hub_score``)

Three query modes:
- ``build_metric_value_query`` -- returns a single scalar value
- ``build_historical_stats_query`` -- returns the previous-period baseline
- ``build_time_series_query`` -- returns time-bucketed series

``build_earlier_band_query`` returns the band that monitors saved before the
threshold update are still judged against (``tracer.utils.monitor_earlier_rule``).
"""

from datetime import datetime
from typing import Any

import structlog

from tracer.models.monitor import SCORE_SOURCE_FILTER_KEY, MonitorMetricTypeChoices
from tracer.models.observation_span import EvalEntryStatus
from tracer.services.clickhouse.eval_logger_table import (
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder, _parse_dt
from tracer.services.clickhouse.query_builders.expressions import (
    annotation_score_value_expr,
)
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.v2.id_remap_sql import (
    remap_left_join,
    resolved_id_expr,
)
from tracer.services.eval_quality import ch_scored_predicate

logger = structlog.get_logger(__name__)

SPANS_TABLE = "spans"
SESSION_REMAP_TABLE = "trace_session_id_remap"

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
# Feedback scores bucket on the score's own creation time: the feedback is the
# event, whenever the span it is about ran.
_SCORE_BUCKET_EXPR = "toDateTime(intDiv(toUInt32(score_created_at), %(freq_seconds)s) * %(freq_seconds)s)"

# Statuses whose rows carry no real value (NULL outputs). NOT IN keeps legacy
# empty/NULL-status rows counted as completed (mirrors span_list.py).
_EVAL_NON_VALUE_STATUSES = ", ".join(
    f"'{s.value}'" for s in EvalEntryStatus if s is not EvalEntryStatus.COMPLETED
)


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
            (used for PASS_FAIL and CHOICES eval types, and for the option a
            categorical ``ANNOTATION_SCORE`` monitor counts).
        annotation_label_id: UUID string of the annotation label (only needed
            for ``ANNOTATION_SCORE``).
        annotation_output_type: One of ``"float"``, ``"bool"``, ``"str_list"``,
            the label's value kind (only needed for ``ANNOTATION_SCORE``).
        provider_error_free: For SERVICE_PROVIDER_ERROR_RATES, measure the
            share of providers with no errors, the meaning the numbers of a
            monitor saved before the threshold update are in. By default the
            share of providers with at least one error.
    """

    def __init__(
        self,
        project_id: str,
        filters: dict | None = None,
        eval_config_id: str | None = None,
        eval_output_type: str | None = None,
        threshold_metric_value: str | None = None,
        provider_error_free: bool = False,
        annotation_label_id: str | None = None,
        annotation_output_type: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id, **kwargs)
        self.raw_filters = filters or {}
        self.eval_config_id = eval_config_id
        self.eval_output_type = eval_output_type
        self.threshold_metric_value = threshold_metric_value
        self.provider_error_free = provider_error_free
        self.annotation_label_id = annotation_label_id
        self.annotation_output_type = annotation_output_type
        source = self.raw_filters.get(SCORE_SOURCE_FILTER_KEY)
        self.score_source = str(source).lower() if source else None

        # Translate monitor filters to CH WHERE fragments
        self._filter_clause = ""
        self._filter_params: dict[str, Any] = {}
        self._translate_filters()

    def _counted_providers(self) -> str:
        """Which providers the service-provider error rate counts."""
        return "error_count = 0" if self.provider_error_free else "error_count > 0"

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
            elif key == SCORE_SOURCE_FILTER_KEY:
                # Narrows the feedback-score read only (_annotation_score_rows),
                # never the spans.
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
                         ELSE uniqIf(provider, {self._counted_providers()}) / uniq(provider)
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
            # No spans with a cost is no value (NULL), not a zero that would
            # fire LESS_THAN monitors. The trailing day is the evaluator's
            # window override, as for DAILY_TOKENS_SPENT.
            query = f"""
                SELECT
                    CASE WHEN countIf(cost != 0) = 0 THEN NULL
                         ELSE sum(cost)
                    END AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
            """

        elif metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
            query, params = self._build_eval_metric_value_query(params)

        elif metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
            query, params = self._build_annotation_score_value_query(params)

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

        eval_rows = self._eval_rows_source(params)

        if self.eval_output_type == "SCORE":
            query = f"""
                SELECT ifNotFinite(avg(output_float), NULL) AS value
                FROM {eval_rows}
            """
        elif self.eval_output_type == "PASS_FAIL":
            output_bool_val = 1 if self.threshold_metric_value == "Passed" else 0
            params["output_bool_val"] = output_bool_val
            query = f"""
                SELECT ifNotFinite(avg(
                    CASE WHEN output_bool = %(output_bool_val)s THEN 1.0 ELSE 0.0 END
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
        periods: float = 1.0,
    ) -> tuple[str, dict[str, Any]]:
        """Build a query that returns the previous-period baseline for the window.

        Rate, latency and eval metrics: the metric pooled over every row in the
        window, as the metric-value query computes it (population stddev, PG
        parity). Count and token metrics: the window's total divided by
        ``periods``, the number of evaluation periods in the window, so empty
        periods count as 0 and a rolling window is never split into partial
        calendar buckets. A window with no data gives a NULL ``mean``.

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
            if self.provider_error_free:
                indicator, with_errors, without = "is_error_free", "0.0", "1.0"
            else:
                indicator, with_errors, without = "is_error", "1.0", "0.0"
            query = f"""
                SELECT
                    ifNotFinite(avg({indicator}), NULL) AS mean,
                    ifNotFinite(stddevPop({indicator}), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN countIf(status = 'ERROR') > 0 THEN {with_errors} ELSE {without} END AS {indicator}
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

        elif metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
            query, params = self._build_annotation_score_stats_query(params)

        elif metric_type in (
            MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            MonitorMetricTypeChoices.TOKEN_USAGE,
            MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
            MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
            MonitorMetricTypeChoices.DAILY_COST,
        ):
            # Average per evaluation period: the window's total over the
            # number of periods in it. No spans in the window (for tokens, no
            # token-bearing spans, as in the value query: v2 total_tokens is
            # non-Nullable) is no history, NULL; spans with no errors are a
            # real zero baseline.
            if metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS:
                has_data, total = "count() > 0", "countIf(status = 'ERROR')"
            elif metric_type == MonitorMetricTypeChoices.DAILY_COST:
                has_data, total = "countIf(cost != 0) > 0", "sum(cost)"
            else:
                has_data, total = "countIf(total_tokens != 0) > 0", "sum(total_tokens)"
            params["baseline_periods"] = float(periods)
            query = f"""
                SELECT
                    if({has_data}, {total} / %(baseline_periods)s, NULL) AS mean,
                    CAST(NULL AS Nullable(Float64)) AS stddev
                FROM {SPANS_TABLE}
                {base_where}
                  {time_win}
            """

        else:
            query = "SELECT NULL AS mean, NULL AS stddev"

        return query, params

    def build_earlier_band_query(
        self,
        metric_type: str,
        start_time: datetime,
        end_time: datetime,
        interval_kind: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Mean and stddev for monitors saved before the threshold update.

        Count and token metrics: calendar-bucketed stats (``interval_kind`` =
        minute/hour/day/month, sample stddev), the production build's query, so
        those monitors are judged as they were. Every other metric: its per-row
        stats from ``build_historical_stats_query``, which production computed
        the same way.

        Returns:
            A ``(query_string, params_dict)`` tuple with ``mean`` and ``stddev`` columns.
        """
        if metric_type not in (
            MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            MonitorMetricTypeChoices.TOKEN_USAGE,
            MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
            MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
        ):
            # The v1 method itself, not self's: on the v2 builder every build*
            # method rewrites its SQL, and the rewrite must run once
            # (v2/query_builders/_rewrite.py).
            return MonitorMetricsQueryBuilder.build_historical_stats_query(
                self, metric_type, start_time, end_time
            )

        params = dict(self.params)
        params.update(self._filter_params)
        params["start_time"] = _parse_dt(start_time)
        params["end_time"] = _parse_dt(end_time)
        # Bound for the filter builder's date-scoped subqueries (span/score
        # membership) — see _translate_filters.
        params["start_date"] = params["start_time"]

        base_where = self._spans_base_where()
        time_win = f"AND {_pruned_window('start_time', 'end_time')}"

        # Stats over calendar-aligned buckets. Empty result collapses to
        # (0, 0), a single bucket to (value, 0), and no-token buckets are
        # skipped via nullIf (v2 total_tokens is non-Nullable) — matching
        # the old Python path. Buckets are on start_time (event time), the
        # same axis as the window — no out-of-window trailing bucket.
        bucket_fn = self.time_bucket_expr(interval_kind or "hour")
        agg = (
            "countIf(status = 'ERROR')"
            if metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS
            else "nullIf(sum(total_tokens), 0)"
        )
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

        return query, params

    def _build_eval_stats_query(
        self, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Build eval metric stats (mean/stddev) query."""
        if not self.eval_config_id:
            return "SELECT NULL AS mean, NULL AS stddev", params

        params["eval_config_id"] = self.eval_config_id
        eval_rows = self._eval_rows_source(params)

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
            # A bucket with no tokens is no value (NULL), as in the value
            # query: v2 stores unknown tokens as 0.
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    nullIf(sum(total_tokens), 0) AS value
                FROM {SPANS_TABLE}
                {base_where}
                  {time_filter}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.DAILY_COST:
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    CASE WHEN countIf(cost != 0) = 0 THEN NULL
                         ELSE sum(cost)
                    END AS value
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
                         ELSE uniqIf(provider, {self._counted_providers()}) / uniq(provider)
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

        elif metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
            query, params = self._build_eval_time_series_query(params)

        elif metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
            query, params = self._build_annotation_score_time_series_query(params)

        else:
            query = "SELECT NULL AS timestamp, NULL AS value WHERE 1 = 0"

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
        eval_rows = self._eval_rows_source(params, include_span_start_time=True)
        bucket_expr = _EVAL_SPAN_BUCKET_EXPR

        if self.eval_output_type == "SCORE":
            agg = "avg(output_float)"
        elif self.eval_output_type == "PASS_FAIL":
            output_bool_val = 1 if self.threshold_metric_value == "Passed" else 0
            params["output_bool_val"] = output_bool_val
            agg = (
                "avg(CASE WHEN output_bool = %(output_bool_val)s THEN 1.0 ELSE 0.0 END)"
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
    # Feedback scores (ANNOTATION_SCORE)
    # ------------------------------------------------------------------

    def _annotation_score_rows(
        self, params: dict[str, Any], *, include_created_at: bool = False
    ) -> str | None:
        """One row per live score of the monitor's label in its project and
        window, with ``score_value``; None when the monitor names no label,
        no project, a label type with no value, or a categorical label with no
        option to count.

        - Project: ``tracer_project_id`` equals the monitor's project, so a
          score of another project, or with a NULL project, never counts.
        - Live: the application and CDC delete flags, as every Score read
          (``ClickHouseFilterBuilder._score_live_predicate``).
        - Window: the score's own ``created_at``, half-open, as the spans
          metrics read theirs. ``created_at`` is the table's partition and
          sort key and does not change when a score is edited.
        - Once per score: ``FINAL`` keeps each score's newest CDC version, so an
          edited score counts with its current value. The predicates on the
          mutable columns (value, delete flags, source) apply after it.
        - Source: ``score_source`` when the monitor's filters name one.

        The table is named literally, under an alias, so the v2 rewrite keeps
        its legacy CDC columns.
        """
        if not self.annotation_label_id or not self.project_id:
            return None
        output_type = self.annotation_output_type
        value_expr = annotation_score_value_expr(
            output_type or "", alias="score_scan", match_param="score_match"
        )
        if value_expr is None:
            return None
        if output_type == "bool":
            params["score_match"] = "up"
        elif output_type == "str_list":
            if not self.threshold_metric_value:
                return None
            params["score_match"] = str(self.threshold_metric_value)
        params["score_label_id"] = str(self.annotation_label_id)
        source_clause = ""
        if self.score_source:
            params["score_source"] = self.score_source
            source_clause = "AND lower(score_scan.score_source) = %(score_source)s"
        created_at = (
            ", score_scan.created_at AS score_created_at" if include_created_at else ""
        )
        live = ClickHouseFilterBuilder._score_live_predicate("score_scan")
        return f"""
            SELECT {value_expr} AS score_value{created_at}
            FROM model_hub_score AS score_scan FINAL
            WHERE score_scan.label_id = toUUID(%(score_label_id)s)
              AND score_scan.tracer_project_id = toUUID(%(project_id)s)
              AND {live}
              AND score_scan.created_at >= %(start_time)s
              AND score_scan.created_at < %(end_time)s
              {source_clause}
        """

    def _build_annotation_score_value_query(
        self, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """The window's feedback value; NULL when nobody scored in it, so a
        "below" monitor never fires on silence."""
        rows = self._annotation_score_rows(params)
        if rows is None:
            return "SELECT NULL AS value", params
        query = f"""
            SELECT ifNotFinite(avg(score_value), NULL) AS value
            FROM ({rows}) AS score_rows
        """
        return query, params

    def _build_annotation_score_stats_query(
        self, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Feedback mean and population stddev, pooled over the window's
        scores as the value query computes it."""
        rows = self._annotation_score_rows(params)
        if rows is None:
            return "SELECT NULL AS mean, NULL AS stddev", params
        query = f"""
            SELECT
                ifNotFinite(avg(score_value), NULL) AS mean,
                ifNotFinite(stddevPop(score_value), NULL) AS stddev
            FROM ({rows}) AS score_rows
        """
        return query, params

    def _build_annotation_score_time_series_query(
        self, params: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Feedback value per bucket of score creation time."""
        rows = self._annotation_score_rows(params, include_created_at=True)
        if rows is None:
            return "SELECT NULL AS timestamp, NULL AS value WHERE 1 = 0", params
        query = f"""
            SELECT
                {_SCORE_BUCKET_EXPR} AS timestamp,
                ifNotFinite(avg(score_value), NULL) AS value
            FROM ({rows}) AS score_rows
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

    def _eval_rows_source(
        self, params: dict[str, Any], *, include_span_start_time: bool = False
    ) -> str:
        """Return bounded, latest-live eval rows for the monitor's span window.

        The span JOIN preserves event-time semantics and avoids materialising a
        production-sized ``IN`` set. Physical eval versions are collapsed only
        after config, partition and project/window pruning. Live/error/status
        predicates are deliberately outside that collapse so a newer tombstone
        or failed row cannot resurrect an older successful value.

        Not-assessed evals never reach a monitor value: the joined spans leave
        out late spans (``ch_scored_predicate``, on the same project-scoped,
        window-bounded span read), and a persisted late-input skip is already
        out through the non-value statuses. The predicate's params are merged
        into *params*.
        """
        scored_span_sql, scored_span_params = ch_scored_predicate(("", "v1"))
        params.update(scored_span_params)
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
                    INNER JOIN ({
            self._bounded_spans_subquery(span_cols, extra_where=scored_span_sql)
        }) AS sp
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

    def _bounded_spans_subquery(
        self, select_cols: str = "id", *, extra_where: str | None = None
    ) -> str:
        """Metric-window-bounded spans subquery for eval membership."""
        filter_extra = f" AND {self._filter_clause}" if self._filter_clause else ""
        if extra_where:
            filter_extra += f" AND {extra_where}"
        return (
            f"SELECT {select_cols} FROM {SPANS_TABLE} "
            f"WHERE {self.project_filter_sql()} "
            f"AND is_deleted = 0 "
            f"AND {_pruned_window('start_time', 'end_time')}"
            f"{filter_extra}"
        )
