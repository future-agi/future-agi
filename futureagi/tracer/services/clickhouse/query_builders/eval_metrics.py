"""
Eval Metrics Query Builder for ClickHouse.

Replaces ``get_eval_graph_data()`` and its helpers from
``tracer.utils.graphs_optimized`` with ClickHouse-native queries.

Strategy:
- Unfiltered eval dashboard queries read from the ``eval_metrics_hourly``
  pre-aggregated table.
- Filtered queries or per-eval-config breakdowns read from the configured
  eval-logger table (with FINAL for correct deduplication).

Supports three eval output types:
- **float (SCORE):** ``avg(output_float) * 100`` per time bucket.
- **bool (PASS_FAIL):** ``avgIf(if(output_bool = 1, 100, 0), output_bool IS NOT NULL)``
  per time bucket (rate of the selected verdict, default pass, as a
  percentage); traffic still counts every row.
- **str_list (CHOICES):** For each choice, counts how often the choice
  appears in ``output_str_list``, expressed as a percentage of completed evals;
  traffic still counts every row.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from tracer.services.clickhouse.eval_logger_table import (
    eval_completed_predicate,
    eval_logger_source,
)
from tracer.services.clickhouse.query_builders.base import (
    BaseQueryBuilder,
    _parse_dt,
    _utc_isoformat,
)

# Eval output type constants (mirrors EvalOutputType from Django models)
SCORE = "SCORE"
PASS_FAIL = "PASS_FAIL"
CHOICES = "CHOICES"


def normalize_eval_output_type(value: Any) -> str:
    """Map persisted/model aliases to the query builder's canonical values.

    ``EvalTemplate.config["output"]`` stores the model-facing spellings
    (``score``, ``Pass/Fail``, and ``choices``), while older callers supplied
    the uppercase query constants.  Normalize once at the builder boundary so
    every API path selects the correct physical output column.
    """

    token = str(value or SCORE).strip().upper()
    token = token.replace("/", "_").replace("-", "_").replace(" ", "_")
    while "__" in token:
        token = token.replace("__", "_")

    aliases = {
        "SCORE": SCORE,
        "FLOAT": SCORE,
        "PASS_FAIL": PASS_FAIL,
        "PASSFAIL": PASS_FAIL,
        "BOOL": PASS_FAIL,
        "BOOLEAN": PASS_FAIL,
        "CHOICE": CHOICES,
        "CHOICES": CHOICES,
        "STR_LIST": CHOICES,
    }
    return aliases.get(token, SCORE)


def selected_pass_fail_value(value: Any) -> bool:
    """The Pass/Fail verdict a graph selection asks for; no selection is pass."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "failed", "fail", "no", "0"}
    return True


class EvalMetricsRawQueryBuilder(BaseQueryBuilder):
    """Build time-series eval metric queries against the configured raw logger.

    The output matches the shape produced by ``_aggregate_for_standard_view``::

        {
            "name": "Eval Name",
            "data": [{"timestamp": "...", "value": 42.5}, ...],
            "id": "eval-config-uuid"
        }

    For the ``"charts"`` screen type with bool/choices evals, returns a list
    of such dicts (one per bool value or choice option).

    Args:
        custom_eval_config_id: UUID string of the eval config.
        project_id: Project UUID string.
        start_date: Start of the time range.
        end_date: End of the time range.
        interval: Time bucket interval.
        eval_output_type: One of ``"SCORE"``, ``"PASS_FAIL"``, ``"CHOICES"``.
        eval_name: Human-readable name of the eval config (for output).
        choices: List of choice strings (required when ``eval_output_type``
            is ``"CHOICES"``).
        use_preaggregated: Accepted for compatibility; raw builders ignore it.
        pass_fail_value: For ``"PASS_FAIL"``, the verdict whose rate is
            plotted (``True`` pass rate, ``False`` fail rate).
    """

    _EVAL_LOGGER_SOURCE = staticmethod(eval_logger_source)
    _EVAL_TRACE_ID_EXPR = "trace_id"

    def __init__(
        self,
        custom_eval_config_id: str,
        project_id: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        interval: str = "hour",
        eval_output_type: str = SCORE,
        eval_name: str = "",
        choices: list[str] | None = None,
        use_preaggregated: bool = False,
        filters: list[dict] | None = None,
        pass_fail_value: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id, **kwargs)
        self.pass_fail_value = bool(pass_fail_value)

        # Resolve eval name to UUID if needed
        from tracer.utils.eval_helpers import resolve_eval_config_id

        custom_eval_config_id = resolve_eval_config_id(
            custom_eval_config_id, project_ids=getattr(self, "project_ids", None)
        )

        self.custom_eval_config_id = custom_eval_config_id
        self.interval = interval
        self.eval_output_type = normalize_eval_output_type(eval_output_type)
        self.eval_name = eval_name or "Unknown"
        self.choices = choices or []
        self.filters = filters or []
        self.use_preaggregated = False

        # Graph endpoints historically default to a compact 7-day window.
        # BaseQueryBuilder's list-view fallback is intentionally much wider,
        # so only use parse_time_range here when the caller supplied filters.
        if start_date is None or end_date is None:
            if self.filters:
                parsed_start, parsed_end = self.parse_time_range(self.filters)
            else:
                parsed_end = datetime.utcnow()
                parsed_start = parsed_end - timedelta(days=7)
            self.start_date = start_date or parsed_start
            self.end_date = end_date or parsed_end
        else:
            self.start_date = start_date
            self.end_date = end_date

        self.params["start_date"] = self.start_date
        self.params["end_date"] = self.end_date
        self.params["eval_config_id"] = self.custom_eval_config_id

    def _filter_fragment(self) -> str:
        """Build a trace_id IN subquery from filters, if any."""
        if not self.filters:
            return ""
        from tracer.services.clickhouse.query_builders.filters import (
            ClickHouseFilterBuilder,
        )

        fb = ClickHouseFilterBuilder(project_id=self.project_id)
        extra_where, extra_params = fb.translate(self.filters)
        if extra_where:
            self.params.update(extra_params)
            return (
                f"AND {self._EVAL_TRACE_ID_EXPR} IN ("
                f"SELECT DISTINCT trace_id FROM spans "
                f"WHERE project_id = %(project_id)s AND is_deleted = 0 "
                f"AND start_time >= %(start_date)s "
                f"AND start_time < %(end_date)s "
                f"AND {extra_where})"
            )
        return ""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def build(self) -> tuple[str, dict[str, Any]]:
        """Build the eval metrics query.

        Dispatches to the appropriate builder based on eval output type and
        whether pre-aggregated data is available.

        Returns:
            A ``(query_string, params)`` tuple.
        """
        if self.eval_output_type == SCORE:
            return self._build_score_query()
        elif self.eval_output_type == PASS_FAIL:
            return self._build_pass_fail_query()
        elif self.eval_output_type == CHOICES:
            return self._build_choices_query()
        else:
            # Fallback to score query
            return self._build_score_query()

    def format_result(
        self,
        rows: list[tuple],
        columns: list[str],
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Format the query results into the standard eval graph response.

        Args:
            rows: Raw rows from ClickHouse.
            columns: Column names.

        Returns:
            A dict (single series) or list of dicts (multi-series for
            charts screen).
        """
        if self.eval_output_type == CHOICES:
            return self._format_choices_result(rows, columns)
        else:
            return self._format_single_series(rows, columns)

    # ------------------------------------------------------------------
    # Score (float) queries
    # ------------------------------------------------------------------

    def _build_score_query(self) -> tuple[str, dict[str, Any]]:
        """Build query for SCORE eval type: ``avg(output_float) * 100``."""
        return self._build_score_raw()

    def _build_score_raw(self) -> tuple[str, dict[str, Any]]:
        """Score query against the configured raw eval-logger table."""
        bucket_fn = self.time_bucket_expr(self.interval)
        filter_frag = self._filter_fragment()
        # Eval-logger rows have no project_id column. The caller authorizes the
        # globally unique config against the request project before building
        # this query; filtered reads additionally bind the logger rows to the
        # project's matching trace set in ``_filter_fragment``. Keep the raw scan
        # config/time scoped and let the topology resolver select the matching
        # legacy ``deleted`` or direct-write ``is_deleted`` predicate.
        raw_table, live_predicate = self._EVAL_LOGGER_SOURCE(
            "raw_eval_logger", include_cdc_tombstone_guard=True
        )
        query = f"""
        SELECT
            {bucket_fn}(created_at) AS time_bucket,
            ifNotFinite(avg(output_float) * 100, NULL) AS value,
            count() AS primary_traffic
        FROM {raw_table} AS raw_eval_logger FINAL
        WHERE {live_predicate}
          AND custom_eval_config_id = toUUID(%(eval_config_id)s)
          AND created_at >= %(start_date)s
          AND created_at < %(end_date)s
          {filter_frag}
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, self.params

    # ------------------------------------------------------------------
    # Pass/Fail (bool) queries
    # ------------------------------------------------------------------

    def _build_pass_fail_query(self) -> tuple[str, dict[str, Any]]:
        """Build query for PASS_FAIL eval type: selected-verdict rate as percentage."""
        return self._build_pass_fail_raw()

    def _build_pass_fail_raw(self) -> tuple[str, dict[str, Any]]:
        """Pass/Fail query against the configured raw eval-logger table."""
        bucket_fn = self.time_bucket_expr(self.interval)
        filter_frag = self._filter_fragment()
        raw_table, live_predicate = self._EVAL_LOGGER_SOURCE(
            "raw_eval_logger", include_cdc_tombstone_guard=True
        )
        completed = eval_completed_predicate(raw_table)
        verdict = 1 if self.pass_fail_value else 0
        query = f"""
        SELECT
            {bucket_fn}(created_at) AS time_bucket,
            ifNotFinite(
                avgIf(if(output_bool = {verdict}, 100.0, 0.0),
                      output_bool IS NOT NULL AND {completed}),
                NULL
            )
                AS value,
            count() AS primary_traffic
        FROM {raw_table} AS raw_eval_logger FINAL
        WHERE {live_predicate}
          AND custom_eval_config_id = toUUID(%(eval_config_id)s)
          AND created_at >= %(start_date)s
          AND created_at < %(end_date)s
          {filter_frag}
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, self.params

    # ------------------------------------------------------------------
    # Choices (str_list) queries
    # ------------------------------------------------------------------

    def _build_choices_query(self) -> tuple[str, dict[str, Any]]:
        """Build query for CHOICES eval type.

        Generates per-choice percentage columns using ClickHouse's
        ``has()`` function for array containment checks.
        """
        bucket_fn = self.time_bucket_expr(self.interval)

        if not self.choices:
            # No choices defined -- return a simple count query
            return self._build_score_raw()

        # Build per-choice columns. ClickHouse stores output_str_list as a JSON
        # string, so parse it before calling has(); output_str is kept as the
        # single-choice fallback for older rows/imports. A row that is pending,
        # running, skipped or errored has no choice yet, so it is left out of
        # both sides of the percentage, as in the pass/fail query.
        raw_table, live_predicate = self._EVAL_LOGGER_SOURCE(
            "raw_eval_logger", include_cdc_tombstone_guard=True
        )
        completed = eval_completed_predicate(raw_table)
        choice_array_expr = "JSONExtract(output_str_list, 'Array(String)')"
        choice_params: list[str] = []
        for i, choice in enumerate(self.choices):
            param_name = f"choice_{i}"
            self.params[param_name] = choice
            choice_params.append(f"%({param_name})s")
        answered = (
            f"{completed} AND (notEmpty({choice_array_expr}) "
            f"OR output_str IN ({', '.join(choice_params)}))"
        )
        choice_cols: list[str] = [f"countIf({answered}) AS answered_count"]
        for i, param in enumerate(choice_params):
            choice_cols.append(
                f"countIf({answered} AND (has({choice_array_expr}, {param}) "
                f"OR output_str = {param})) * 100.0 "
                f"/ nullIf(answered_count, 0) AS `choice_{i}`"
            )

        choice_select = ",\n            ".join(choice_cols)

        filter_frag = self._filter_fragment()
        query = f"""
        SELECT
            {bucket_fn}(created_at) AS time_bucket,
            count() AS total_count,
            {choice_select}
        FROM {raw_table} AS raw_eval_logger FINAL
        WHERE {live_predicate}
          AND custom_eval_config_id = toUUID(%(eval_config_id)s)
          AND created_at >= %(start_date)s
          AND created_at < %(end_date)s
          {filter_frag}
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, self.params

    # ------------------------------------------------------------------
    # Result formatting
    # ------------------------------------------------------------------

    def _format_single_series(
        self,
        rows: list[tuple],
        columns: list[str],
    ) -> dict[str, Any]:
        """Format rows into a single-series eval result dict."""
        data_points = self.format_time_series(
            rows=rows,
            columns=columns,
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value"],
        )
        if self.eval_output_type == PASS_FAIL:
            self._restore_pass_fail_gaps(rows, columns, data_points)

        return {
            "name": self.eval_name,
            "data": data_points,
            "id": str(self.custom_eval_config_id),
        }

    def _restore_pass_fail_gaps(
        self,
        rows: Iterable[tuple | dict[str, Any]],
        columns: list[str],
        data_points: list[dict[str, Any]],
    ) -> None:
        """Render buckets without a resolved pass/fail verdict as None (null) instead of 0."""
        value_index = columns.index("value") if "value" in columns else None
        populated_buckets: set[str] = set()
        for row in rows:
            if isinstance(row, dict):
                ts_key = columns[0] if columns else "time_bucket"
                timestamp = row.get(ts_key)
                value = row.get("value")
            else:
                timestamp = row[0] if len(row) > 0 else None
                value = (
                    row[value_index]
                    if value_index is not None and len(row) > value_index
                    else None
                )
            if isinstance(timestamp, str):
                timestamp = _parse_dt(timestamp)
            if timestamp is None:
                continue
            bucket = _utc_isoformat(self._normalize_timestamp(timestamp, self.interval))
            if value is not None:
                populated_buckets.add(bucket)
            else:
                populated_buckets.discard(bucket)
        for point in data_points:
            if point["timestamp"] not in populated_buckets:
                point["value"] = None

    def _format_choices_result(
        self,
        rows: list[tuple],
        columns: list[str],
    ) -> list[dict[str, Any]]:
        """Format choices query rows into multi-series result.

        Returns one series per choice option, each with the standard
        ``{name, data, id}`` shape.
        """
        results: list[dict[str, Any]] = []

        for i, choice in enumerate(self.choices):
            col_name = f"choice_{i}"
            # Find column index for this choice
            col_idx = columns.index(col_name) if col_name in columns else None

            if col_idx is None:
                # Choice column not found; produce empty series
                data_points = self.format_time_series(
                    rows=[],
                    columns=["time_bucket", "value"],
                    interval=self.interval,
                    start_date=self.start_date,
                    end_date=self.end_date,
                    value_keys=["value"],
                )
                self._restore_pass_fail_gaps([], ["time_bucket", "value"], data_points)
            else:
                # Extract (time_bucket, choice_value) tuples
                def _get_val(row, key, idx):
                    if isinstance(row, dict):
                        return row.get(key, 0)
                    return row[idx] if len(row) > idx else 0

                choice_rows = [
                    (_get_val(row, "time_bucket", 0), _get_val(row, col_name, col_idx))
                    for row in rows
                ]
                data_points = self.format_time_series(
                    rows=choice_rows,
                    columns=["time_bucket", "value"],
                    interval=self.interval,
                    start_date=self.start_date,
                    end_date=self.end_date,
                    value_keys=["value"],
                )
                self._restore_pass_fail_gaps(
                    choice_rows, ["time_bucket", "value"], data_points
                )

            results.append(
                {
                    "name": f"{self.eval_name} - {choice}",
                    "data": data_points,
                    "id": str(self.custom_eval_config_id),
                }
            )

        return results


class EvalMetricsQueryBuilder(EvalMetricsRawQueryBuilder):
    """Use the hourly rollup for unfiltered score and pass/fail queries by default."""

    AGG_TABLE = "eval_metrics_hourly"

    def __init__(
        self,
        custom_eval_config_id: str,
        project_id: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        interval: str = "hour",
        eval_output_type: str = SCORE,
        eval_name: str = "",
        choices: list[str] | None = None,
        use_preaggregated: bool = True,
        filters: list[dict] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            custom_eval_config_id=custom_eval_config_id,
            project_id=project_id,
            start_date=start_date,
            end_date=end_date,
            interval=interval,
            eval_output_type=eval_output_type,
            eval_name=eval_name,
            choices=choices,
            filters=filters,
            **kwargs,
        )
        # Pre-aggregated eval rows do not carry arbitrary trace/span filter
        # dimensions. If filters are present, force the raw logger path so the
        # graph reflects the filtered result set.
        self.use_preaggregated = use_preaggregated and not self.filters

    def _build_score_query(self) -> tuple[str, dict[str, Any]]:
        if self.use_preaggregated:
            return self._build_score_agg()
        return super()._build_score_query()

    def _build_pass_fail_query(self) -> tuple[str, dict[str, Any]]:
        if self.use_preaggregated:
            return self._build_pass_fail_agg()
        return super()._build_pass_fail_query()

    def _build_score_agg(self) -> tuple[str, dict[str, Any]]:
        """Score query against the pre-aggregated table."""
        bucket_fn = self.time_bucket_expr(self.interval)
        query = f"""
        SELECT
            {bucket_fn}(hour) AS time_bucket,
            (sum(float_sum) / greatest(sum(float_count), 1)) * 100
                AS value
        FROM {self.AGG_TABLE}
        WHERE project_id = %(project_id)s
          AND custom_eval_config_id = toUUID(%(eval_config_id)s)
          AND hour >= %(start_date)s
          AND hour < %(end_date)s
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, self.params

    def _build_pass_fail_agg(self) -> tuple[str, dict[str, Any]]:
        """Pass/Fail query against the pre-aggregated table."""
        bucket_fn = self.time_bucket_expr(self.interval)
        # A bucket with no verdict is a gap (NULL), not 0%, to match the raw
        # reader. The rollup still counts errored rows that carry a verdict;
        # splitting those out needs a rollup schema change and backfill.
        numerator = "bool_pass" if self.pass_fail_value else "bool_fail"
        query = f"""
        SELECT
            {bucket_fn}(hour) AS time_bucket,
            (sum({numerator}) * 100.0)
                / nullIf(sum(bool_pass) + sum(bool_fail), 0) AS value
        FROM {self.AGG_TABLE}
        WHERE project_id = %(project_id)s
          AND custom_eval_config_id = toUUID(%(eval_config_id)s)
          AND hour >= %(start_date)s
          AND hour < %(end_date)s
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, self.params
