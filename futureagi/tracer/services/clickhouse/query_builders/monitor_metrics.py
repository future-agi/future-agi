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

Every mode reads spans through ``_live_spans_source``: the newest live version
of each span (``spans FINAL``), never every physical version a merge has not
replaced yet. Every statement ends with ``_LIVE_SPANS_SETTINGS``.
"""

import calendar
from datetime import datetime, timedelta
from typing import Any

import structlog

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.models.observation_span import EvalEntryStatus, EvalTargetType
from tracer.services.clickhouse.eval_logger_table import (
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder, _parse_dt
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.v2.id_remap_sql import (
    remap_left_join,
    resolved_id_expr,
    single_seed_survivor_map_subquery,
)

logger = structlog.get_logger(__name__)

SPANS_TABLE = "spans"
SESSION_REMAP_TABLE = "trace_session_id_remap"

# Metrics whose value query (``build_metric_value_query``) is ``count()`` and so
# reports 0 for a window with no spans; the time-series query has no row there.
ZERO_ON_EMPTY_VALUE_METRICS = frozenset(
    {MonitorMetricTypeChoices.COUNT_OF_ERRORS.value}
)
# Metrics whose value query reports a window with no spend as NULL
# (``_TOKENS_OR_NULL`` / ``_COST_OR_NULL``).
NULL_ON_NO_SPEND_METRICS = frozenset(
    {
        MonitorMetricTypeChoices.TOKEN_USAGE.value,
        MonitorMetricTypeChoices.DAILY_TOKENS_SPENT.value,
        MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT.value,
        MonitorMetricTypeChoices.DAILY_COST.value,
    }
)
# Spend that is NULL for a window or bucket with no spend (v2 total_tokens and
# cost are non-Nullable, so no spend reads as 0). The value, historical-stats
# and (when asked) time-series queries all use these.
_TOKENS_OR_NULL = "nullIf(sum(total_tokens), 0)"
_COST_OR_NULL = (
    "CASE WHEN countIf(cost != 0) = 0 THEN NULL ELSE sum(toFloat64(cost)) END"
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

# Eval-row columns the eval statements aggregate.
_EVAL_VALUE_COLUMNS = "output_float, output_bool, output_str_list"


# Span columns a monitor statement may read from the newest version of a span,
# besides ``id`` and ``start_time``, which every live-spans source exposes.
_LATEST_SPAN_COLUMNS = (
    "status",
    "latency_ms",
    "total_tokens",
    "cost",
    "provider",
    "trace_session_id",
)

# The exact event-time window, applied to the newest version of each span.
_EXACT_WINDOW = "start_time >= %(start_time)s AND start_time < %(end_time)s"

# Metrics whose historical stats are taken over buckets of the range.
_BUCKETED_HISTORICAL_METRICS: tuple[str, ...] = (
    MonitorMetricTypeChoices.COUNT_OF_ERRORS,
    MonitorMetricTypeChoices.TOKEN_USAGE,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
    MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
    MonitorMetricTypeChoices.DAILY_COST,
)

# Settings every monitor statement states for its ``spans FINAL`` read, in the
# statement's own trailing SETTINGS clause (the v2 boundary merges its own
# settings into that clause). ``spans`` is partitioned by
# ``toDate(start_time)`` and every version of a span shares its sorting key's
# ``toStartOfHour(start_time)``, so all versions of a span sit in one
# partition and FINAL need not merge across partitions; merging per partition
# is what keeps a window's FINAL cheap. The setting is statement-wide. The
# other tables a monitor statement can read with FINAL keep each key in one
# partition too: ``trace_session_id_remap``, ``end_user_id_remap`` and the
# end-user tables have no partition key, and ``model_hub_score`` (score
# filters) is partitioned by the month of ``created_at``, which is in its
# sorting key. Nothing may move into PREWHERE ahead of the FINAL merge beyond
# the predicates ``_live_spans_source`` puts there itself.
_LIVE_SPANS_SETTINGS = (
    "SETTINGS do_not_merge_across_partitions_select_final = 1, "
    "optimize_move_to_prewhere_if_final = 0"
)


def _with_live_spans_settings(query: str) -> str:
    """``query`` with the ``_LIVE_SPANS_SETTINGS`` clause appended."""
    return f"{query.rstrip()}\n{_LIVE_SPANS_SETTINGS}"


def _hour_floor(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def _final_scan_params(params: dict[str, Any]) -> dict[str, Any]:
    """Whole-hour scan bounds around the exact ``[start_time, end_time)`` window.

    Event-time semantics: alerts, graphs and baselines all measure when the
    activity happened in the user's system (``start_time``, also the partition
    key), never ingest time. The window is half-open so a span on the boundary
    is never claimed by two adjacent windows. A blind spot remains: a span
    ingested after its window was evaluated is never counted.
    TODO: offset evaluation windows by ingest lag.

    Every version of a span shares its key's ``toStartOfHour(start_time)``, so
    a scan over the whole hours around the window reads every version of any
    span with a version inside it, and the exact window then judges the newest
    version after FINAL. The bounds stay inside the window's first and last
    day, so the partitions pruned are the same as for the exact window.
    """
    start, end = params["start_time"], params["end_time"]
    if start is None or end is None:
        return {"final_scan_start_time": start, "final_scan_end_time": end}
    scan_end = _hour_floor(end)
    if scan_end < end:
        scan_end += timedelta(hours=1)
    return {
        "final_scan_start_time": _hour_floor(start),
        "final_scan_end_time": scan_end,
    }


class MonitorMetricsQueryBuilder(BaseQueryBuilder):
    """Build ClickHouse queries for monitor metric evaluation and graphing.

    Args:
        project_id: Project UUID string.
        filters: Raw monitor filters dict (the same JSON stored on the
            ``UserAlertMonitor.filters`` field).  These are translated to
            ClickHouse WHERE clauses by the filter compiler for the builder's
            schema (see :meth:`_filter_compiler_class`).
        eval_config_id: UUID string of the eval config (only needed for
            ``EVALUATION_METRICS``).
        eval_output_type: One of ``"SCORE"``, ``"PASS_FAIL"``, ``"CHOICES"``
            (only needed for ``EVALUATION_METRICS``).
        threshold_metric_value: The threshold metric value from the monitor
            (used for PASS_FAIL and CHOICES eval types).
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
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id, **kwargs)
        self.raw_filters = filters or {}
        self.eval_config_id = eval_config_id
        self.eval_output_type = eval_output_type
        self.threshold_metric_value = threshold_metric_value
        self.provider_error_free = provider_error_free

        # Translate monitor filters to CH WHERE fragments. ``_filter_clause`` is
        # all of them; the statements use the split: key-column predicates run
        # before the FINAL merge, row predicates on the newest version.
        self._filter_clause = ""
        self._key_filter_clause = ""
        self._row_filter_clause = ""
        self._filter_params: dict[str, Any] = {}
        self._translate_filters()

    def _counted_providers(self) -> str:
        """Which providers the service-provider error rate counts."""
        return "error_count = 0" if self.provider_error_free else "error_count > 0"

    @staticmethod
    def _eval_choice_match_expr(param_name: str = "choice_val") -> str:
        """Choice membership in the JSON list (PG parity: list containment only)."""
        return f"has(JSONExtract(output_str_list, 'Array(String)'), %({param_name})s)"

    def _filter_compiler_class(self) -> type[ClickHouseFilterBuilder]:
        """The filter compiler for the schema this builder's statements target.

        A builder whose statements are rewritten to the CH25 schema compiles
        its filters with the v2 compiler, as the span and trace lists do:
        filters on span input, output and their lengths then read the exact
        logical values where the stored columns hold only a preview, and
        refuse only what has no exact logical SQL. The legacy builder keeps
        the legacy compiler.
        """
        from tracer.services.clickhouse.v2.query_builders._rewrite import (
            V2RewriteMixin,
        )

        if not isinstance(self, V2RewriteMixin):
            return ClickHouseFilterBuilder
        from tracer.services.clickhouse.v2.query_builders.filters import (
            ClickHouseFilterBuilderV2,
        )

        return ClickHouseFilterBuilderV2

    def _translate_filters(self) -> None:
        """Translate raw monitor filter JSON into CH WHERE clause fragments.

        ``observation_type`` is a sorting-key column, shared by every version
        of a span, so its predicate may prune before the FINAL merge.
        Span-attribute filters read mutable columns and are judged on the
        newest version only (see ``_live_spans_source``).
        """
        ch_conditions: list[str] = []
        key_conditions: list[str] = []
        row_conditions: list[str] = []
        params: dict[str, Any] = {}

        if not self.raw_filters:
            self._filter_clause = ""
            self._key_filter_clause = ""
            self._row_filter_clause = ""
            self._filter_params = {}
            return

        # QUERY_MODE_SPAN: attr filters apply to the span row itself (PG
        # parity; alerts count only matching spans) as inline predicates —
        # unlike the dashboard's trace-scoped membership subquery. The
        # date-scope seams stay on for the subqueries some filter types
        # (end-user, score) still emit; %(start_date)s and %(end_date)s are
        # bound per build.
        fb = self._filter_compiler_class()(
            table=SPANS_TABLE,
            score_date_scope=True,
            span_date_scope=True,
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN,
            project_id=self.project_id,
            project_ids=self.project_ids,
        )

        for key, value in self.raw_filters.items():
            if key == "span_attributes_filters" and isinstance(value, list):
                # The fragment is taken before the v2 compiler's own rewrite
                # to the CH25 schema: a v2 builder rewrites each whole
                # statement once at its build boundary, and a second pass is
                # not idempotent (a bare legacy JSON column reference would
                # be aliased twice). For the legacy compiler this is its
                # ordinary ``translate``.
                clause, p = ClickHouseFilterBuilder.translate(fb, value)
                if clause:
                    ch_conditions.append(clause)
                    row_conditions.append(f"({clause})")
                    params.update(p)
            elif key == "observation_type":
                pname = "mf_obs_type"
                if isinstance(value, list):
                    if value:
                        params[pname] = tuple(value)
                        condition = f"observation_type IN %({pname})s"
                    else:
                        # PG Q(observation_type__in=[]) was always-false.
                        condition = "1 = 0"
                elif isinstance(value, str):
                    params[pname] = value
                    condition = f"observation_type = %({pname})s"
                else:
                    raise ValueError(
                        f"Invalid value for observation_type filter: {value!r}"
                    )
                ch_conditions.append(condition)
                key_conditions.append(condition)
            elif key == "project_id":
                # Already handled by project_where()
                pass
            else:
                logger.info("monitor_filter_key_ignored", key=key)

        self._filter_clause = " AND ".join(ch_conditions) if ch_conditions else ""
        self._key_filter_clause = " AND ".join(key_conditions)
        self._row_filter_clause = " AND ".join(row_conditions)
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
        params["end_date"] = params["end_time"]
        params.update(_final_scan_params(params))

        live = self._live_spans_source

        if metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS:
            spans = live(("status",))
            query = f"""
                SELECT count() AS value
                FROM {spans}
                WHERE status = 'ERROR'
            """

        elif metric_type == MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING:
            spans = live(("status",), key_where="observation_type = 'tool'")
            query = f"""
                SELECT
                    CASE WHEN count() = 0 THEN NULL
                         ELSE countIf(status = 'ERROR') / count()
                    END AS value
                FROM {spans}
            """

        elif metric_type == MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES:
            # Resolve session ids through the remap before grouping so old/new
            # aliases of one logical session count once (see session_analytics).
            remap_join = remap_left_join("rs.trace_session_id", SESSION_REMAP_TABLE)
            resolved_ts = resolved_id_expr("rs.trace_session_id")
            spans = live(("status", "trace_session_id"))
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
                        FROM {spans}
                        WHERE trace_session_id IS NOT NULL
                    ) AS rs
                    {remap_join}
                    GROUP BY {resolved_ts}
                )
            """

        elif metric_type == MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES:
            spans = live(("status", "provider"))
            query = f"""
                SELECT
                    CASE WHEN uniq(provider) = 0 THEN NULL
                         ELSE uniqIf(provider, {self._counted_providers()}) / uniq(provider)
                    END AS value
                FROM (
                    SELECT
                        provider,
                        countIf(status = 'ERROR') AS error_count
                    FROM {spans}
                    WHERE provider != ''
                    GROUP BY provider
                )
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_API_FAILURE_RATES:
            spans = live(("status",), key_where="observation_type = 'llm'")
            query = f"""
                SELECT
                    CASE WHEN count() = 0 THEN NULL
                         ELSE countIf(status = 'ERROR') / count()
                    END AS value
                FROM {spans}
            """

        elif metric_type == MonitorMetricTypeChoices.SPAN_RESPONSE_TIME:
            spans = live(("latency_ms",))
            query = f"""
                SELECT ifNotFinite(avg(latency_ms), NULL) AS value
                FROM {spans}
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_RESPONSE_TIME:
            spans = live(("latency_ms",), key_where="observation_type = 'llm'")
            query = f"""
                SELECT ifNotFinite(avg(latency_ms), NULL) AS value
                FROM {spans}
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
            spans = live(("total_tokens",))
            query = f"""
                SELECT {_TOKENS_OR_NULL} AS value
                FROM {spans}
            """

        elif metric_type == MonitorMetricTypeChoices.DAILY_COST:
            spans = live(("cost",))
            query = f"""
                SELECT {_COST_OR_NULL} AS value
                FROM {spans}
            """

        elif metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
            query, params = self._build_eval_metric_value_query(params)

        else:
            query = "SELECT NULL AS value"

        return _with_live_spans_settings(query), params

    # Eval SQL reads the eval-logger table AND embeds a spans membership
    # subquery whose monitor-filter fragment can carry v1 tokens (span_attr_*,
    # legacy JSON column names), so it must go THROUGH the v2 rewrite; the
    # not-deleted predicate uses the rewrite-safe (deleted-based) form, so no
    # exclusion is needed. These are reached via the EVALUATION_METRICS branch
    # of the public build_* dispatch.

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
        bucket_seconds: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Build a query that returns mean and stddev for historical analysis.

        Per-row stats for rate/latency metrics (population stddev, PG parity);
        calendar-bucketed stats for count/token metrics (``interval_kind`` =
        minute/hour/day/month, sample stddev — parity with the old
        ``Trunc`` + ``statistics.stdev`` path).

        ``bucket_seconds`` is the length of one evaluation window (the caller
        decides which metrics use it, see ``get_baseline_bucket_seconds``).
        When set, the bucketed metrics use whole windows that end at
        ``end_time`` instead of calendar buckets, so the mean is per window
        like the value it is compared with. The range is cut to whole windows (at least one):
        a range shorter than one window is widened back to one window, which
        reads data from before ``start_time``.

        Returns:
            A ``(query_string, params_dict)`` tuple with ``mean`` and ``stddev`` columns.
        """
        params = dict(self.params)
        params.update(self._filter_params)
        params["start_time"] = _parse_dt(start_time)
        params["end_time"] = _parse_dt(end_time)
        window_buckets = (
            bool(bucket_seconds)
            and params["start_time"] is not None
            and params["end_time"] is not None
            and metric_type in _BUCKETED_HISTORICAL_METRICS
        )
        if window_buckets:
            # Before the scan bounds below are derived, so they follow the
            # clamped range. Naive UTC in, naive UTC out.
            seconds = int(bucket_seconds or 0)
            end = params["end_time"].replace(microsecond=0)
            span = int((end - params["start_time"]).total_seconds())
            windows = max(1, span // seconds)
            params["end_time"] = end
            params["start_time"] = end - timedelta(seconds=windows * seconds)
            params["bucket_end_epoch"] = calendar.timegm(end.timetuple())
            params["bucket_seconds"] = seconds
        # Bound for the filter builder's date-scoped subqueries (span/score
        # membership) — see _translate_filters.
        params["start_date"] = params["start_time"]
        params["end_date"] = params["end_time"]
        params.update(_final_scan_params(params))

        live = self._live_spans_source

        if metric_type == MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING:
            spans = live(("status",), key_where="observation_type = 'tool'")
            query = f"""
                SELECT
                    ifNotFinite(avg(is_error), NULL) AS mean,
                    ifNotFinite(stddevPop(is_error), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN status = 'ERROR' THEN 1.0 ELSE 0.0 END AS is_error
                    FROM {spans}
                )
            """

        elif metric_type == MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES:
            remap_join = remap_left_join("rs.trace_session_id", SESSION_REMAP_TABLE)
            resolved_ts = resolved_id_expr("rs.trace_session_id")
            spans = live(("status", "trace_session_id"))
            query = f"""
                SELECT
                    ifNotFinite(avg(is_error_free), NULL) AS mean,
                    ifNotFinite(stddevPop(is_error_free), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN countIf(rs.status = 'ERROR') > 0 THEN 0.0 ELSE 1.0 END AS is_error_free
                    FROM (
                        SELECT trace_session_id, status
                        FROM {spans}
                        WHERE trace_session_id IS NOT NULL
                    ) AS rs
                    {remap_join}
                    GROUP BY {resolved_ts}
                )
            """

        elif metric_type == MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES:
            spans = live(("status", "provider"))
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
                    FROM {spans}
                    WHERE provider != ''
                    GROUP BY provider
                )
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_API_FAILURE_RATES:
            spans = live(("status",), key_where="observation_type = 'llm'")
            query = f"""
                SELECT
                    ifNotFinite(avg(is_error), NULL) AS mean,
                    ifNotFinite(stddevPop(is_error), NULL) AS stddev
                FROM (
                    SELECT
                        CASE WHEN status = 'ERROR' THEN 1.0 ELSE 0.0 END AS is_error
                    FROM {spans}
                )
            """

        elif metric_type == MonitorMetricTypeChoices.SPAN_RESPONSE_TIME:
            spans = live(("latency_ms",))
            query = f"""
                SELECT
                    ifNotFinite(avg(latency_ms), NULL) AS mean,
                    ifNotFinite(stddevPop(latency_ms), NULL) AS stddev
                FROM {spans}
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_RESPONSE_TIME:
            spans = live(("latency_ms",), key_where="observation_type = 'llm'")
            query = f"""
                SELECT
                    ifNotFinite(avg(latency_ms), NULL) AS mean,
                    ifNotFinite(stddevPop(latency_ms), NULL) AS stddev
                FROM {spans}
            """

        elif metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
            query, params = self._build_eval_stats_query(params)

        elif metric_type in _BUCKETED_HISTORICAL_METRICS:
            # Stats over calendar-aligned buckets. Empty result collapses to
            # (0, 0), a single bucket to (value, 0), and no-token / no-cost
            # buckets are skipped (v2 total_tokens and cost are non-Nullable) —
            # matching the old Python path. Buckets are on start_time (event
            # time), the same axis as the window — no out-of-window trailing
            # bucket.
            if window_buckets:
                # Window index counted back from the end of the range: bucket
                # 0 is [end - window, end), the same shape as the evaluated
                # window [now - alert_frequency, now).
                bucket_sql = (
                    "intDiv(%(bucket_end_epoch)s - 1 - toUnixTimestamp(start_time),"
                    " %(bucket_seconds)s)"
                )
            else:
                bucket_fn = self.time_bucket_expr(interval_kind or "hour")
                bucket_sql = f"{bucket_fn}(start_time)"
            if metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS:
                agg = "countIf(status = 'ERROR')"
                spans = live(("status",))
            elif metric_type == MonitorMetricTypeChoices.DAILY_COST:
                agg = _COST_OR_NULL
                spans = live(("cost",))
            else:
                agg = _TOKENS_OR_NULL
                spans = live(("total_tokens",))
            query = f"""
                SELECT
                    coalesce(ifNotFinite(avg(bucket_value), 0), 0) AS mean,
                    coalesce(ifNotFinite(stddevSamp(bucket_value), 0), 0) AS stddev
                FROM (
                    SELECT
                        {bucket_sql} AS bucket_ts,
                        {agg} AS bucket_value
                    FROM {spans}
                    GROUP BY bucket_ts
                )
            """

        else:
            query = "SELECT NULL AS mean, NULL AS stddev"

        return _with_live_spans_settings(query), params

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
        *,
        null_on_no_spend: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Build a time-bucketed query for graph data.

        ``null_on_no_spend``: a token or cost bucket with no spend is NULL, as
        in the value query, instead of 0.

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
        params["end_date"] = params["end_time"]
        params["freq_seconds"] = frequency_seconds
        params.update(_final_scan_params(params))

        bucket_expr = _TIME_BUCKET_EXPR
        live = self._live_spans_source

        if metric_type in (
            MonitorMetricTypeChoices.TOKEN_USAGE,
            MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
            MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
        ):
            spans = live(("total_tokens",))
            tokens = _TOKENS_OR_NULL if null_on_no_spend else "sum(total_tokens)"
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    {tokens} AS value
                FROM {spans}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS:
            spans = live(("status",))
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    countIf(status = 'ERROR') AS value
                FROM {spans}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.SPAN_RESPONSE_TIME:
            spans = live(("latency_ms",))
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    avg(latency_ms) AS value
                FROM {spans}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.LLM_RESPONSE_TIME:
            spans = live(("latency_ms",), key_where="observation_type = 'llm'")
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    avg(latency_ms) AS value
                FROM {spans}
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
            spans = live(("status",), key_where="observation_type = %(obs_type_ts)s")
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    CASE WHEN count() = 0 THEN 0
                         ELSE countIf(status = 'ERROR') / count()
                    END AS value
                FROM {spans}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES:
            remap_join = remap_left_join("rs.trace_session_id", SESSION_REMAP_TABLE)
            resolved_ts = resolved_id_expr("rs.trace_session_id")
            spans = live(("status", "trace_session_id"))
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
                        FROM {spans}
                        WHERE trace_session_id IS NOT NULL
                    ) AS rs
                    {remap_join}
                    GROUP BY timestamp, {resolved_ts}
                )
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES:
            spans = live(("status", "provider"))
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
                    FROM {spans}
                    WHERE provider != ''
                    GROUP BY timestamp, provider
                )
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.DAILY_COST:
            spans = live(("cost",))
            cost = _COST_OR_NULL if null_on_no_spend else "sum(toFloat64(cost))"
            query = f"""
                SELECT
                    {bucket_expr} AS timestamp,
                    {cost} AS value
                FROM {spans}
                GROUP BY timestamp
                ORDER BY timestamp
            """

        elif metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
            query, params = self._build_eval_time_series_query(params)

        else:
            query = "SELECT NULL AS timestamp, NULL AS value WHERE 1 = 0"

        return _with_live_spans_settings(query), params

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

    def _live_spans_source(
        self, columns: tuple[str, ...] = (), *, key_where: str = ""
    ) -> str:
        """The newest live version of each window span, as a derived table.

        ``spans`` is a ReplacingMergeTree(_version, is_deleted). Until a merge
        a re-versioned span (the span dual-write mirror writes one row per
        update) has a row per version, and a tombstone does not hide its older
        live row. So the source reads ``spans FINAL``, which keeps the newest
        version of each sorting key, and the live, window and metric
        predicates then judge that version only. The statement's
        ``_LIVE_SPANS_SETTINGS`` keep the merge inside each partition.

        Only predicates that every version of a span shares run before the
        merge, as PREWHERE: the project (first, so the read stays one
        project's), whole hours around the window (every version shares its
        key's hour), the ``created_at`` skew guard and ``observation_type``, a
        key column. ``key_where`` must hold only such predicates.

        Everything else is judged on the row FINAL kept. The newest version is
        carried out of FINAL as one tuple through ``ARRAY JOIN``, as
        ``exact_graph_reads._latest_session_rows_sql`` does: a plain subquery
        is not a FINAL barrier, and ClickHouse could push the exact window
        below the merge, where the ``start_time`` part pruning could drop the
        part holding a span's newest version and let an older one count. The
        ``is_deleted`` check, the exact window and the callers' metric
        predicates read the tuple, so none of them reach the FINAL read.

        Span-attribute filters read mutable columns, so they are judged on the
        newest version too. The filter runs as its own non-FINAL scan, keeping
        its index pruning, and yields the ``(trace_id, id, _version)`` hashes
        of the matching physical rows; the tuple carries whether the row FINAL
        kept is one of them. The set holds one UInt64 per matching physical
        row in the window, so the statement's ``max_memory_usage`` caps how many
        rows a filter may match.

        Exposes ``id``, ``start_time`` and ``columns`` (from
        ``_LATEST_SPAN_COLUMNS``) of live spans whose newest version starts in
        ``[start_time, end_time)``.
        """
        unknown = sorted(set(columns) - set(_LATEST_SPAN_COLUMNS))
        if unknown:
            raise ValueError(f"Not a monitor span column: {unknown}")
        carried = ["start_time", "is_deleted", *columns]
        projection = ", ".join(
            f"latest_span.{position} AS {column}"
            for position, column in enumerate(carried, start=1)
            if column != "is_deleted"
        )
        live = [
            f"latest_span.{carried.index('is_deleted') + 1} = 0",
            _EXACT_WINDOW,
        ]
        scan = [
            self.project_filter_sql(),
            "start_time >= %(final_scan_start_time)s",
            "start_time < %(final_scan_end_time)s",
            "created_at >= %(start_time)s - INTERVAL 1 DAY",
        ]
        if self._key_filter_clause:
            scan.append(self._key_filter_clause)
        if key_where:
            scan.append(key_where)
        scan_where = "\n                      AND ".join(scan)
        newest = list(carried)
        if self._row_filter_clause:
            newest.append(
                f"""cityHash64(trace_id, id, _version) IN (
                        SELECT cityHash64(trace_id, id, _version)
                        FROM {SPANS_TABLE}
                        WHERE {scan_where}
                          AND {self._row_filter_clause}
                    )"""
            )
            live.append(f"latest_span.{len(newest)} = 1")
        newest_tuple = ",\n                    ".join(newest)
        live_where = "\n              AND ".join(live)
        return f"""(
            SELECT id, {projection}
            FROM (
                SELECT id, tuple(
                    {newest_tuple}
                ) AS newest_version
                FROM {SPANS_TABLE} FINAL
                PREWHERE {scan_where}
            ) AS final_spans
            ARRAY JOIN [newest_version] AS latest_span
            WHERE {live_where}
        ) AS live_spans"""

    def _eval_rows_source(self, *, include_span_start_time: bool = False) -> str:
        """Return bounded, latest-live eval rows for the monitor's span window.

        The span JOIN preserves event-time semantics. Physical eval versions are
        collapsed only after config, partition and project/window pruning.
        Live/error/status predicates are deliberately outside that collapse so
        a newer tombstone or failed row cannot resurrect an older successful
        value.

        The join builds its table from the span side, so that side is narrowed
        first to the span ids the scanned eval rows name. A span outside that
        set joins no eval row, so the result is the same, and the statement
        holds spans that were evaluated rather than every span of the window.
        ``id`` is a sorting-key column, shared by every version of a span, so
        the narrowing may run before the FINAL merge.

        Span and trace results name a span; session results name a session and
        no span, so they come from ``_session_eval_rows_source``. A result has
        one target, so no row is in both parts.
        """
        eval_table, _ = eval_logger_source()
        version_column = eval_logger_version_column(eval_table)
        value_columns = _EVAL_VALUE_COLUMNS
        if include_span_start_time:
            value_columns += ", span_start_time"
        session_rows = self._session_eval_rows_source(
            per_bucket=include_span_start_time
        )
        span_cols = "id, start_time" if include_span_start_time else "id"
        span_projection = (
            ", sp.start_time AS span_start_time" if include_span_start_time else ""
        )
        # The same rows as ``eval_scan`` below.
        evaluated_spans = f"""id IN (
                        SELECT candidate_eval.observation_span_id
                        FROM {eval_table} AS candidate_eval
                        PREWHERE candidate_eval.custom_eval_config_id =
                            toUUID(%(eval_config_id)s)
                          AND candidate_eval.created_at >=
                            %(start_time)s - INTERVAL 1 DAY
                    )"""
        spans = self._bounded_spans_subquery(span_cols, key_where=evaluated_spans)
        return f"""
            (
                SELECT {value_columns}
                FROM (
                    SELECT eval_scan.*{span_projection}
                    FROM {eval_table} AS eval_scan
                    INNER JOIN ({spans}) AS sp
                        ON eval_scan.observation_span_id = sp.id
                    PREWHERE eval_scan.custom_eval_config_id =
                        toUUID(%(eval_config_id)s)
                      AND eval_scan.created_at >=
                        %(start_time)s - INTERVAL 1 DAY
                    ORDER BY eval_scan.{version_column} DESC
                    LIMIT 1 BY eval_scan.id
                ) AS latest_eval
                WHERE {self._completed_eval_predicate()}
                UNION ALL
                SELECT {value_columns}
                FROM {session_rows}
            ) AS monitor_eval_rows
        """

    @staticmethod
    def _completed_eval_predicate() -> str:
        """Live, completed ``latest_eval`` rows, judged on the newest version."""
        _, live_predicate = eval_logger_source(
            "latest_eval", include_cdc_tombstone_guard=True
        )
        return f"""{live_predicate}
                  AND latest_eval.error = 0
                  AND ifNull(latest_eval.output_str, '') != 'ERROR'
                  AND latest_eval.status NOT IN ({_EVAL_NON_VALUE_STATUSES})"""

    def _session_eval_rows_source(self, *, per_bucket: bool = False) -> str:
        """Return latest-live session results for sessions active in the window.

        A session result belongs to the window its session has a live matching
        span in, the event time every monitor metric uses. The value and stats
        reads count a result once, however many spans the session has.
        ``per_bucket`` returns it once per series bucket the session is active
        in, as the error-free session series does, with the bucket's start as
        ``span_start_time``. A bucket then holds the results the value query
        reads for the same period, so it takes the same ``created_at`` bound.

        Session ids on both sides are resolved through the remap, so a result
        and spans that hold different ids of one session still match. The map
        holds only the groups the scanned results touch.
        """
        eval_table, _ = eval_logger_source()
        version_column = eval_logger_version_column(eval_table)
        survivors = single_seed_survivor_map_subquery(
            SESSION_REMAP_TABLE,
            seed_cte="evaluated_sessions",
            seed_column="evaluated_session_id",
        )
        session_key = resolved_id_expr(
            "latest_eval.evaluated_session_id", "eval_session"
        )
        members = self._session_members_subquery(per_bucket=per_bucket)
        bucket_projection = bucket_bound = ""
        if per_bucket:
            bucket_projection = ", session_member.span_start_time AS span_start_time"
            bucket_bound = """
                WHERE session_eval.created_at >=
                    session_member.span_start_time - INTERVAL 1 DAY"""
        return f"""(
                WITH evaluated_sessions AS (
                    SELECT DISTINCT assumeNotNull(candidate_eval.trace_session_id)
                        AS evaluated_session_id
                    FROM {eval_table} AS candidate_eval
                    PREWHERE candidate_eval.custom_eval_config_id =
                        toUUID(%(eval_config_id)s)
                      AND candidate_eval.created_at >=
                        %(start_time)s - INTERVAL 1 DAY
                    WHERE candidate_eval.target_type = '{EvalTargetType.SESSION.value}'
                      AND candidate_eval.trace_session_id IS NOT NULL
                ),
                session_survivors AS ({survivors})
                SELECT
                    session_eval.output_float AS output_float,
                    session_eval.output_bool AS output_bool,
                    session_eval.output_str_list AS output_str_list{bucket_projection}
                FROM (
                    SELECT
                        latest_eval.output_float AS output_float,
                        latest_eval.output_bool AS output_bool,
                        latest_eval.output_str_list AS output_str_list,
                        latest_eval.created_at AS created_at,
                        {session_key} AS session_key
                    FROM (
                        SELECT eval_scan.*, assumeNotNull(eval_scan.trace_session_id)
                            AS evaluated_session_id
                        FROM {eval_table} AS eval_scan
                        PREWHERE eval_scan.custom_eval_config_id =
                            toUUID(%(eval_config_id)s)
                          AND eval_scan.created_at >=
                            %(start_time)s - INTERVAL 1 DAY
                        WHERE eval_scan.target_type = '{EvalTargetType.SESSION.value}'
                          AND eval_scan.trace_session_id IS NOT NULL
                        ORDER BY eval_scan.{version_column} DESC
                        LIMIT 1 BY eval_scan.id
                    ) AS latest_eval
                    LEFT JOIN session_survivors AS eval_session
                        ON latest_eval.evaluated_session_id = eval_session.any_id
                    WHERE {self._completed_eval_predicate()}
                ) AS session_eval
                INNER JOIN ({members}) AS session_member
                    ON session_eval.session_key =
                        session_member.session_key{bucket_bound}
            ) AS session_eval_rows"""

    def _session_members_subquery(self, *, per_bucket: bool) -> str:
        """Evaluated sessions with a live span in the window, one row each.

        One row per session and series bucket with ``per_bucket``. Reads the
        ``evaluated_sessions`` and ``session_survivors`` CTEs of
        ``_session_eval_rows_source``.

        The session of a span can change between versions, so it is read from
        the newest version. Only the span ids are narrowed before the merge, to
        those with any version in an evaluated session: the newest version of
        a member span is one of these, and ``id`` is a sorting-key column.
        """
        candidate_spans = f"""id IN (
                        SELECT id
                        FROM {SPANS_TABLE}
                        WHERE {self.project_filter_sql()}
                          AND start_time >= %(final_scan_start_time)s
                          AND start_time < %(final_scan_end_time)s
                          AND trace_session_id IN (
                              SELECT evaluated_session_id FROM evaluated_sessions
                              UNION ALL
                              SELECT any_id FROM session_survivors
                          )
                    )"""
        spans = self._live_spans_source(
            ("trace_session_id",), key_where=candidate_spans
        )
        session_key = resolved_id_expr("session_span.member_session_id", "span_session")
        bucket_projection = bucket_key = ""
        if per_bucket:
            bucket_projection = f", {_TIME_BUCKET_EXPR} AS span_start_time"
            bucket_key = ", span_start_time"
        return f"""
                    SELECT {session_key} AS session_key{bucket_projection}
                    FROM (
                        SELECT
                            assumeNotNull(trace_session_id) AS member_session_id,
                            start_time
                        FROM {spans}
                        WHERE trace_session_id IS NOT NULL
                    ) AS session_span
                    LEFT JOIN session_survivors AS span_session
                        ON session_span.member_session_id = span_session.any_id
                    GROUP BY session_key{bucket_key}
                """

    def _bounded_spans_subquery(
        self, select_cols: str = "id", *, key_where: str = ""
    ) -> str:
        """Metric-window-bounded spans subquery for eval membership.

        Reads the newest live version of each span (``spans FINAL``), so a
        tombstoned span no longer admits its evals and a span counts once
        however many versions it has. ``key_where`` is passed to
        ``_live_spans_source`` and must hold only what it allows there.
        """
        source = self._live_spans_source(key_where=key_where)
        return f"SELECT {select_cols} FROM {source}"
