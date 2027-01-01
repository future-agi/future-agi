"""
Time-Series Query Builder for ClickHouse.

Replaces ``get_all_system_metrics()`` and ``get_system_metric_data()`` from
``tracer.utils.graphs_optimized`` with ClickHouse-native queries.

Strategy:
- Unfiltered queries read ``spans``'s own hourly aggregate states through
  ``hourly_aggregate_state_source`` and combine them with ``countMerge`` /
  ``sumMerge`` / ``quantilesTDigestMerge``. The states live in projections
  maintained inside ``spans``, per physical part: unmerged row versions are
  counted, so the result is an approximation of the latest live rows and is
  published as inexact. Hours holding a deleted span (``exact_hours``) are read
  from the latest live rows instead.
- When attribute filters are present, scans the v2 ``spans`` table directly.

Both branches therefore read one physical table. The unfiltered branch used to
read the separate ``spans_hourly_rollup`` materialized view, which counted
insert deliveries the ``ReplacingMergeTree`` base had already collapsed and so
answered "All" at a multiple of the sum of its own filtered parts; see
``hourly_aggregate_states`` for the mechanism and the measurements.
"""

import math
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, TypedDict

from tracer.services.clickhouse.query_builders.base import (
    BaseQueryBuilder,
    exact_datetime_bound_sql,
)
from tracer.services.clickhouse.query_builders.graph_monetary_usage import (
    graph_monetary_rows_sql,
)
from tracer.services.clickhouse.query_builders.hourly_aggregate_states import (
    ERROR_RATE_MERGE_EXPRESSION,
    deleted_hours_query,
    hourly_aggregate_state_source,
)
from tracer.services.clickhouse.query_builders.trace_usage import usage_coverage_sql

_SAFE_CLUSTER_NAME_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")
_IS_TRACE_ROOT = "(parent_span_id IS NULL OR parent_span_id = '')"


@dataclass(frozen=True)
class _DerivedAttributeMetricSpec:
    row_alias: str
    output_column: str
    sum_column: str
    count_column: str


_DERIVED_ATTRIBUTE_METRICS: dict[str, _DerivedAttributeMetricSpec] = {
    "time_to_first_token": _DerivedAttributeMetricSpec(
        row_alias="graph_time_to_first_token",
        output_column="avg_time_to_first_token",
        sum_column="time_to_first_token_sum",
        count_column="time_to_first_token_count",
    ),
    "agent_talk_percentage": _DerivedAttributeMetricSpec(
        row_alias="graph_agent_talk_percentage",
        output_column="avg_agent_talk_percentage",
        sum_column="agent_talk_percentage_sum",
        count_column="agent_talk_percentage_count",
    ),
}

DERIVED_ATTRIBUTE_METRIC_OUTPUT_COLUMNS: dict[str, str] = {
    metric_id: spec.output_column
    for metric_id, spec in _DERIVED_ATTRIBUTE_METRICS.items()
}

DERIVED_ATTRIBUTE_METRIC_ADDITIVE_COLUMNS: dict[str, tuple[str, str, str]] = {
    metric_id: (spec.sum_column, spec.count_column, spec.output_column)
    for metric_id, spec in _DERIVED_ATTRIBUTE_METRICS.items()
}


def _derived_attribute_metric_sql(metric_id: str) -> str:
    """Return the V2 ClickHouse Nullable(Float64) expression for one derived metric."""
    from tracer.services.clickhouse.v2.query_builders.filters import (
        rewrite_v1_sql_to_v2,
    )

    if metric_id == "time_to_first_token":
        from tracer.services.clickhouse.query_builders.ttft import (
            TTFT_FILTER_EXPRESSION,
        )

        expression = rewrite_v1_sql_to_v2(TTFT_FILTER_EXPRESSION)
        return f"if(isFinite({expression}), {expression}, null)"
    if metric_id == "agent_talk_percentage":
        from tracer.services.clickhouse.query_builders.filters import (
            ClickHouseFilterBuilder,
        )

        expression = rewrite_v1_sql_to_v2(
            ClickHouseFilterBuilder.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS[
                "agent_talk_percentage"
            ]
        )
        return f"if(isFinite({expression}), {expression}, null)"
    raise ValueError(f"Unsupported derived attribute metric: {metric_id}")


class GraphCostCoverage(TypedDict):
    status: Literal["complete", "partial", "unknown"]
    known_subtotal: float
    known_fact_count: int
    unknown_fact_count: int


class GraphCostCoverageBucket(GraphCostCoverage):
    timestamp: str


def graph_cost_flags_sql(*, prefix: str = "") -> str:
    """Monetary counters plus summary/nonadditive proof bits on the scalar winner.

    Keep the shared classifier's nonadditive and unknown rules. A zero-cost
    tokenless tool is not a monetary fact; an explicit provider zero is. The
    nonadditive bit also excludes source summaries from graph token totals.
    """
    attrs = f"{prefix}attrs_string"
    coverage = usage_coverage_sql(attrs=attrs, prefix=prefix)
    eligible = " OR ".join(
        f"{prefix}{column} > 0"
        for column in ("total_tokens", "prompt_tokens", "completion_tokens")
    )
    eligible += (
        f" OR {prefix}observation_type = 'llm' OR {prefix}cost != 0"
        f" OR {attrs}['fi.usage.scope'] = 'turn'"
        f" OR {attrs}['fi.cost.kind'] IN ('provider_reported', 'estimated')"
    )
    return (
        f"tuple(toUInt8(NOT tupleElement({coverage}, 1) AND "
        f"NOT tupleElement({coverage}, 2) AND ({eligible})), "
        f"toUInt8(NOT tupleElement({coverage}, 1) AND tupleElement({coverage}, 2)), "
        f"toUInt8({attrs}['gen_ai.operation.name'] = 'invoke_agent'), "
        f"toUInt8(tupleElement({coverage}, 1)))"
    )


def graph_cost_coverage(
    *, subtotal: float, known: int, unknown: int
) -> GraphCostCoverage:
    """Money coverage is independent of query exactness and traffic counts."""
    if not math.isfinite(subtotal) or subtotal < 0 or known < 0 or unknown < 0:
        raise ValueError("Invalid monetary coverage counters")
    return {
        "status": "partial"
        if unknown and known
        else "unknown"
        if unknown
        else "complete",
        "known_subtotal": float(subtotal),
        "known_fact_count": int(known),
        "unknown_fact_count": int(unknown),
    }


def graph_cost_coverage_series(
    *,
    builder: BaseQueryBuilder,
    rows: list,
    columns: list[str],
    interval: str,
    start_date: datetime,
    end_date: datetime,
) -> list[GraphCostCoverageBucket]:
    """Zero-fill bounded bucket counters using the metric's own bucket alignment."""
    names = ("cost_known_subtotal", "known_cost_fact_count", "unknown_cost_fact_count")
    # Older legacy-only query shapes may omit the optional companion entirely.
    if not all(name in columns for name in names) and not (
        rows and isinstance(rows[0], dict) and all(name in rows[0] for name in names)
    ):
        return []

    def value(row, name):
        return row[name] if isinstance(row, dict) else row[columns.index(name)]

    buckets = builder.format_time_series(
        rows=[
            (value(row, "time_bucket"), *(value(row, name) for name in names))
            for row in rows
        ],
        columns=["time_bucket", *names],
        interval=interval,
        start_date=start_date,
        end_date=end_date,
        value_keys=list(names),
    )
    return [
        {
            "timestamp": bucket["timestamp"],
            **graph_cost_coverage(
                subtotal=bucket["cost_known_subtotal"],
                known=bucket["known_cost_fact_count"],
                unknown=bucket["unknown_cost_fact_count"],
            ),
        }
        for bucket in buckets
    ]


class TimeSeriesQueryBuilder(BaseQueryBuilder):
    """Build time-series metric queries for the dashboard.

    Returns all four metrics in a single query: latency, tokens, cost,
    and traffic.  The output format matches the dict returned by
    ``get_all_system_metrics()``::

        {
            "latency": [{"timestamp": "...", "value": 0, "latency": 0}, ...],
            "tokens":  [{"timestamp": "...", "value": 0, "tokens": 0}, ...],
            "cost":    [{"timestamp": "...", "value": 0, "cost": 0}, ...],
            "traffic": [{"timestamp": "...", "traffic": 0}, ...],
        }

    Args:
        project_id: Project UUID string.
        filters: Frontend filter list (may be empty).
        interval: Time bucket interval (``"hour"``, ``"day"``, ``"week"``,
            ``"month"``).
        system_metric_filters: Additional keyword filters (currently unused;
            reserved for future per-model breakdowns).
    """

    # Denormalized raw table. Both the filtered scan and the unfiltered
    # aggregate-state read target it; only the shape of the aggregates differs.
    RAW_TABLE = "spans"

    # Request-window bounds that may carry sub-second precision: the output
    # window, a span partition's contribution window and the raw trace lane's
    # +/-1 day witness band (it decides trace membership, so a truncated band
    # would admit or drop a witness in the sub-second tail at either end).
    # Hour-rounded replacement-key scan bounds keep their whole-hour text.
    _EXACT_REQUEST_BOUND_PARAMS = frozenset(
        {
            "start_date",
            "end_date",
            "graph_contribution_start",
            "graph_contribution_end",
            "graph_witness_start_date",
            "graph_witness_end_date",
        }
    )

    def __init__(
        self,
        project_id: str,
        filters: list[dict] | None = None,
        interval: str = "hour",
        system_metric_filters: dict[str, Any] | None = None,
        exact_snapshot: bool = False,
        observe_type: str = "span",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        annotation_label_ids: list[str] | tuple[str, ...] | None = None,
        resolve_span_versions: bool = True,
        raw_replica_shard_cluster: str = "",
        raw_replica_shard_count: int = 1,
        raw_trace_candidate_predicate: str = "",
        raw_trace_candidate_params: dict[str, Any] | None = None,
        raw_trace_candidate_unbounded_end: bool = False,
        split_by: str | None = None,
        metric_id: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(project_id, **kwargs)
        self.filters = filters or []
        if split_by not in {None, "skill_version"}:
            raise ValueError("Unsupported graph split_by")
        self.split_by = split_by
        self.metric_id = (
            str(metric_id).strip().lower() if metric_id not in (None, "") else None
        )
        self._derived_metric = (
            _DERIVED_ATTRIBUTE_METRICS.get(self.metric_id)
            if self.metric_id is not None
            else None
        )
        self.interval = interval
        self.system_metric_filters = system_metric_filters or {}
        self.exact_snapshot = bool(exact_snapshot)
        self.observe_type = str(observe_type or "span").strip().lower()
        if self.observe_type not in {"trace", "span"}:
            raise ValueError("observe_type must be trace or span")
        self.start_date = start_date
        self.end_date = end_date
        # Hours the unfiltered query reads from the latest live spans instead of
        # the hourly states (``hours_to_replay``), as naive UTC datetimes.
        self.exact_hours: tuple[datetime, ...] = ()
        self.annotation_label_ids = (
            None if annotation_label_ids is None else tuple(annotation_label_ids)
        )
        self.resolve_span_versions = bool(resolve_span_versions)
        self.raw_replica_shard_cluster = str(raw_replica_shard_cluster or "").strip()
        self.raw_replica_shard_count = int(raw_replica_shard_count)
        self.raw_trace_candidate_predicate = str(
            raw_trace_candidate_predicate or ""
        ).strip()
        self.raw_trace_candidate_params = dict(raw_trace_candidate_params or {})
        self.raw_trace_candidate_unbounded_end = bool(raw_trace_candidate_unbounded_end)
        if (
            self.raw_replica_shard_cluster
            and _SAFE_CLUSTER_NAME_RE.fullmatch(self.raw_replica_shard_cluster) is None
        ):
            raise ValueError("invalid graph replica-shard cluster")
        if not 1 <= self.raw_replica_shard_count <= 16:
            raise ValueError("invalid graph replica-shard count")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def build(self) -> tuple[str, dict[str, Any]]:
        """Build the time-series query.

        Returns:
            A ``(query_string, params)`` tuple.
        """
        # Lazy import: a module-level import would form a v1↔v2 circular import.
        from tracer.services.clickhouse.v2.query_builders.filters import (
            ClickHouseFilterBuilderV2 as ClickHouseFilterBuilder,
        )

        if self.start_date is None or self.end_date is None:
            self.start_date, self.end_date = self.parse_time_range(self.filters)
        assert self.start_date is not None and self.end_date is not None
        self.params["start_date"] = self.start_date
        self.params["end_date"] = self.end_date
        if self.split_by:
            return self.build_skill_cohort_query(dimension=self.split_by)

        # Determine if we have attribute filters that prevent using the
        # pre-aggregated table.
        # Exact graphs compile every supported filter to the current span row;
        # the query below supplies trace-level any-sibling semantics without a
        # second mutable table read.
        if self.exact_snapshot:
            from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
                compile_exact_graph_row_predicates,
            )

            exact_filter_plan = compile_exact_graph_row_predicates(
                self.filters,
                project_id=str(self.project_id),
                observe_type=self.observe_type,
                annotation_label_ids=self.annotation_label_ids,
                skill_window_bounds=(self.start_date, self.end_date),
            )
            extra_params = exact_filter_plan.params
        else:
            filter_builder = ClickHouseFilterBuilder(
                table=self.RAW_TABLE,
                project_id=self.project_id,
                project_ids=self.project_ids,
                span_date_scope=True,
                query_mode=self.observe_type,
            )
            extra_where, extra_params = filter_builder.translate(self.filters)
        self.params.update(extra_params)

        if self.exact_snapshot:
            return self._build_exact_raw_query(
                exact_filter_plan.predicates,
                exact_filter_plan.output_window_only,
                exact_filter_plan.required_matches,
                exact_filter_plan.match_condition_groups,
                exact_filter_plan.contribution_predicates,
                root_contribution=exact_filter_plan.root_contribution,
            )
        if extra_where:
            return self._build_raw_query(extra_where)
        return self._build_agg_query()

    def build_skill_cohort_query(self, *, dimension: str) -> tuple[str, dict[str, Any]]:
        """Trace-grain metrics, deduplicated before joining overlapping cohorts.

        Reuse the exact graph row predicates, including eval and raw-array
        filters, so every series measures the same whole request as the list.
        No load count is substituted for trace count and child errors do not
        become failed requests. Each trace contributes once per bucket/cohort.
        """
        from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
            compile_exact_graph_row_predicates,
        )
        from tracer.services.clickhouse.query_builders.filters import (
            SKILL_COHORT_KEY_LIMIT,
            SkillEvidenceWindow,
            resolve_skill_cohort_catalog,
        )
        from tracer.services.clickhouse.v2.query_builders.filters import (
            ClickHouseFilterBuilderV2,
        )

        if self.observe_type != "trace":
            raise ValueError("Skill cohort graphs require trace grain")
        if self.start_date is None or self.end_date is None:
            self.start_date, self.end_date = self.parse_time_range(self.filters)
        self.params.update(start_date=self.start_date, end_date=self.end_date)
        assert self.start_date is not None and self.end_date is not None
        # The cohort source and every skill filter take their key limit from here.
        window = replace(
            SkillEvidenceWindow.from_bounds(
                self.start_date, self.end_date, self.filters
            ),
            max_load_keys=SKILL_COHORT_KEY_LIMIT,
        )
        self.params.update(window.params)
        catalog = resolve_skill_cohort_catalog([str(self.project_id)])
        plan = compile_exact_graph_row_predicates(
            self.filters,
            project_id=str(self.project_id),
            observe_type="trace",
            annotation_label_ids=self.annotation_label_ids,
            skill_window=window,
        )
        self.params.update(plan.params)
        compiler = ClickHouseFilterBuilderV2(
            project_id=str(self.project_id), skill_window=window
        )
        cohort_source, cohort_params = compiler.skill_cohort_rows_sql(
            self.filters,
            dimension=dimension,
            verified_identities=catalog["identities"],
        )
        self.params.update(cohort_params)
        # The load's timestamp selects the cohort. Metrics belong to the
        # whole trace: a root just before the window is not an incomplete
        # request, and children just after it still contribute cost/tokens.
        # Restrict by cohort identities before replay, not by span timestamp.
        scalar_columns = [
            "is_deleted",
            "start_time",
            "parent_span_id",
            "status",
            "latency_ms",
            "cost",
            "total_tokens",
        ]
        scalar_values = list(scalar_columns)
        for index, (predicate, window_only) in enumerate(
            zip(plan.predicates, plan.output_window_only, strict=True)
        ):
            if window_only:
                predicate = f"({predicate}) AND ({window.condition})"
            scalar_values.append(f"toUInt8(ifNull(({predicate}), 0))")
            scalar_columns.append(f"graph_row_match_{index}")
        projections = ", ".join(
            f"tupleElement(cohort_span_state, {index}) AS {name}"
            for index, name in enumerate(scalar_columns, start=1)
        )
        # An explicit PREWHERE stops ClickHouse from moving WHERE conditions into
        # it. Name the cohort there, so the wide columns that filters read are
        # decoded only where a member has a span, not for the whole project.
        source = f"""(
            SELECT project_id, trace_id, id, {projections}
            FROM (
                SELECT project_id, trace_id, id,
                    argMax(tuple({", ".join(scalar_values)}), _version) AS cohort_span_state
                FROM spans
                PREWHERE {self.project_filter_sql()}
                    AND (project_id, trace_id) IN (
                        SELECT project_id, trace_id FROM skill_cohorts
                    )
                GROUP BY project_id, trace_id, id
            )
            WHERE cohort_span_state.1 = 0
        ) AS cohort_live_spans"""
        groups = plan.match_condition_groups or tuple(
            ((index, required),) for index, required in enumerate(plan.required_matches)
        )
        having = (
            " AND ".join(
                "("
                + " OR ".join(
                    f"max(graph_row_match_{index}) = {int(required)}"
                    for index, required in group
                )
                + ")"
                for group in groups
            )
            or "1 = 1"
        )
        bucket = self.time_bucket_expr(self.interval)
        root = "ifNull(parent_span_id, '') = ''"
        # Match shared runtime metrics: a trace can contain multiple root spans,
        # but failed requests and latency belong to the same canonical root
        # (earliest start, then span id), not any error and the slowest root.
        query = f"""
        WITH skill_cohorts AS (
            SELECT project_id, trace_id, cohort_key, {bucket}(start_time) AS time_bucket
            FROM ({cohort_source})
            GROUP BY project_id, trace_id, cohort_key, time_bucket
        ), skill_trace_metrics AS (
            SELECT project_id, trace_id,
                countIf({root}) > 0 AS has_root,
                argMinIf(tuple(status, latency_ms), tuple(start_time, id), {root}) AS canonical_root,
                canonical_root.1 = 'ERROR' AS failed,
                canonical_root.2 AS root_latency,
                sum(cost) AS trace_cost,
                sum(total_tokens) AS trace_tokens
            FROM {source}
            GROUP BY project_id, trace_id
            HAVING {having}
        )
        SELECT c.time_bucket AS time_bucket, c.cohort_key AS cohort_key,
            count() AS traces,
            countIf(t.has_root AND t.failed) AS failed_requests,
            countIf(NOT t.has_root) AS incomplete,
            countIf(t.has_root AND t.failed) / nullIf(countIf(t.has_root), 0) AS failed_request_rate,
            if(countIf(t.has_root) = 0, NULL,
               quantileExactIf(0.5)(t.root_latency, t.has_root)) AS latency_p50,
            if(countIf(t.has_root) = 0, NULL,
               quantileExactIf(0.95)(t.root_latency, t.has_root)) AS latency_p95,
            avg(t.trace_cost) AS cost_per_trace,
            sum(t.trace_cost) AS total_cost,
            avg(t.trace_tokens) AS tokens_per_trace,
            sum(t.trace_tokens) AS total_tokens
        FROM skill_cohorts AS c
        INNER JOIN skill_trace_metrics AS t
            ON c.project_id = t.project_id AND c.trace_id = t.trace_id
        GROUP BY c.time_bucket, c.cohort_key
        ORDER BY c.time_bucket, c.cohort_key
        """
        return query, self.params

    def format_result(
        self,
        rows: list[tuple] | list[dict[str, Any]],
        columns: list[str],
        *,
        gaps: bool = False,
    ) -> dict[str, Any]:
        """Post-process raw ClickHouse rows into the standard response dict.

        Expected columns from the query:
        ``time_bucket, avg_latency, total_tokens, avg_cost, traffic_count``

        Args:
            rows: Rows returned by ClickHouse.
            columns: Column name list.
            gaps: Give the averages no value where a bucket holds nothing, as
                the Observe charts draw them, instead of 0.

        Returns:
            Dict with keys ``latency``, ``tokens``, ``cost``, ``traffic``.
        """
        assert self.start_date is not None and self.end_date is not None
        if self.split_by:
            from tracer.services.clickhouse.query_builders.filters import (
                resolve_skill_cohort_catalog,
            )

            labels = resolve_skill_cohort_catalog([str(self.project_id)])[
                "skill_version"
            ]
            series: dict[str, dict[str, Any]] = {}
            for raw_row in rows:
                point = (
                    dict(raw_row)
                    if isinstance(raw_row, dict)
                    else dict(zip(columns, raw_row, strict=True))
                )
                key = str(point.pop("cohort_key"))
                timestamp = point.pop("time_bucket")
                point["timestamp"] = (
                    timestamp.isoformat()
                    if hasattr(timestamp, "isoformat")
                    else str(timestamp)
                )
                if point.get("traces", 0) == point.get("incomplete", 0):
                    point["latency_p50"] = point["latency_p95"] = None
                series.setdefault(
                    key,
                    {
                        "version_id": key,
                        "label": labels.get(key, "Unknown skill"),
                        "data": [],
                    },
                )["data"].append(point)
            return {
                "split_by": self.split_by,
                "series": list(series.values()),
                "totals_note": "cohorts overlap; not additive",
            }

        # Build per-metric data lists
        latency_data: list[dict[str, Any]] = []
        tokens_data: list[dict[str, Any]] = []
        cost_data: list[dict[str, Any]] = []
        traffic_data: list[dict[str, Any]] = []

        for row in rows:
            # Support both dict rows (from execute_ch_query) and tuple rows
            if isinstance(row, dict):
                ts = row.get(
                    "time_bucket", row.get(columns[0] if columns else "time_bucket")
                )
                avg_lat = row.get("avg_latency", 0)
                total_tok = row.get("total_tokens", 0)
                avg_cst = row.get("avg_cost", 0)
                count = row.get("traffic_count", 0)
            else:
                ts = row[0]
                avg_lat = row[1] if len(row) > 1 else 0
                total_tok = row[2] if len(row) > 2 else 0
                avg_cst = row[3] if len(row) > 3 else 0
                count = row[4] if len(row) > 4 else 0
            ts_str = (
                ts.isoformat()
                if ts is not None and hasattr(ts, "isoformat")
                else str(ts)
            )

            latency_data.append(
                {
                    "timestamp": ts_str,
                    "value": round(avg_lat, 2) if avg_lat else 0,
                    "latency": round(avg_lat, 2) if avg_lat else 0,
                }
            )
            tokens_data.append(
                {
                    "timestamp": ts_str,
                    "value": round(total_tok, 2) if total_tok else 0,
                    "tokens": round(total_tok, 2) if total_tok else 0,
                }
            )
            cost_data.append(
                {
                    "timestamp": ts_str,
                    "value": round(avg_cst, 9) if avg_cst else 0,
                    "cost": round(avg_cst, 9) if avg_cst else 0,
                }
            )
            traffic_data.append(
                {
                    "timestamp": ts_str,
                    "traffic": count or 0,
                }
            )

        # Helper to extract values from dict or tuple rows
        def _get(r, key, idx, default=0):
            if isinstance(r, dict):
                return r.get(key, default)
            return r[idx] if len(r) > idx else default

        def _optional_metric(row, key):
            if isinstance(row, dict):
                return row.get(key)
            if key in columns:
                index = columns.index(key)
                return row[index] if index < len(row) else None
            return None

        # Fill missing buckets for each metric
        of_nothing = None if gaps else 0
        latency_data = self.format_time_series(
            rows=[(_get(r, "time_bucket", 0), _get(r, "avg_latency", 1)) for r in rows],
            columns=["time_bucket", "value", "latency"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value", "latency"],
            fill=of_nothing,
        )
        tokens_data = self.format_time_series(
            rows=[
                (_get(r, "time_bucket", 0), _get(r, "total_tokens", 2)) for r in rows
            ],
            columns=["time_bucket", "value", "tokens"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value", "tokens"],
        )
        cost_data = self.format_time_series(
            rows=[(_get(r, "time_bucket", 0), _get(r, "avg_cost", 3)) for r in rows],
            columns=["time_bucket", "value", "cost"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value", "cost"],
            fill=of_nothing,
        )
        traffic_data = self.format_time_series(
            rows=[
                (_get(r, "time_bucket", 0), _get(r, "traffic_count", 4)) for r in rows
            ],
            columns=["time_bucket", "traffic"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["traffic"],
        )

        # Additional metrics: prompt_tokens, completion_tokens, error_rate
        prompt_tokens_data = self.format_time_series(
            rows=[
                (_get(r, "time_bucket", 0), _get(r, "prompt_tokens", 5)) for r in rows
            ],
            columns=["time_bucket", "value"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value"],
        )
        completion_tokens_data = self.format_time_series(
            rows=[
                (_get(r, "time_bucket", 0), _get(r, "completion_tokens", 6))
                for r in rows
            ],
            columns=["time_bucket", "value"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value"],
        )
        error_rate_data = self.format_time_series(
            rows=[(_get(r, "time_bucket", 0), _get(r, "error_rate", 7)) for r in rows],
            columns=["time_bucket", "value"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value"],
            fill=of_nothing,
        )
        time_to_first_token_data = self.format_time_series(
            rows=[
                (
                    _get(r, "time_bucket", 0),
                    _optional_metric(r, "avg_time_to_first_token"),
                )
                for r in rows
            ],
            columns=["time_bucket", "value"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value"],
            fill=None,
        )
        agent_talk_percentage_data = self.format_time_series(
            rows=[
                (
                    _get(r, "time_bucket", 0),
                    _optional_metric(r, "avg_agent_talk_percentage"),
                )
                for r in rows
            ],
            columns=["time_bucket", "value"],
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
            value_keys=["value"],
            fill=None,
        )

        coverage = graph_cost_coverage_series(
            builder=self,
            rows=rows,
            columns=columns,
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
        )
        if coverage:
            for point, companion in zip(cost_data, coverage, strict=True):
                point["cost_coverage"] = {
                    key: value for key, value in companion.items() if key != "timestamp"
                }

        return {
            "latency": latency_data,
            "tokens": tokens_data,
            "cost": cost_data,
            "traffic": traffic_data,
            "prompt_tokens": prompt_tokens_data,
            "completion_tokens": completion_tokens_data,
            "input_tokens": prompt_tokens_data,
            "output_tokens": completion_tokens_data,
            "total_tokens": tokens_data,
            "error_rate": error_rate_data,
            "time_to_first_token": time_to_first_token_data,
            "agent_talk_percentage": agent_talk_percentage_data,
        }

    # ------------------------------------------------------------------
    # Private query builders
    # ------------------------------------------------------------------

    def _build_agg_query(self) -> tuple[str, dict[str, Any]]:
        """Build the unfiltered query from ``spans``'s own hourly states.

        The inner source emits aggregate states at ``(project_id, hour,
        status)`` grain — the grain ``spans``'s aggregate projections are
        maintained at — and this level merges them into the requested bucket.
        Those states are rebuilt with the parts they belong to, so replayed
        deliveries stop counting once merged, which the separate hourly rollup
        this replaced never did. They are still per part, not latest-live:
        see ``hourly_aggregate_states``. The hours in ``exact_hours`` come from
        the latest live spans; with none, the statement is the states alone.
        """
        bucket_fn = self.time_bucket_expr(self.interval)
        params = self.params
        exact_hours_param = ""
        if self.exact_hours:
            exact_hours_param = "exact_hours"
            params = {**params, exact_hours_param: self.exact_hours}

        # quantilesTDigestMerge returns a Tuple; index [1] is the 0.5 (median).
        # The stored states hold 3 quantiles (0.5, 0.95, 0.99) vs the legacy 4
        # (0.5, 0.9, 0.95, 0.99) — we still surface the median as avg_latency
        # to preserve the dashboard contract. This is the same statistic the
        # retired rollup rendered, so the line does not change meaning here.
        query = f"""
        SELECT
            {bucket_fn}(hour) AS time_bucket,
            (quantilesTDigestMerge(0.5, 0.95, 0.99)(latency_q))[1]
                AS avg_latency,
            sumMerge(total_tokens_sum) AS total_tokens,
            sumMerge(cost_sum) / greatest(countMerge(n), 1)
                AS avg_cost,
            countMerge(n) AS traffic_count,
            sumMerge(prompt_tokens_sum) AS prompt_tokens,
            sumMerge(completion_tokens_sum) AS completion_tokens,
            {ERROR_RATE_MERGE_EXPRESSION} AS error_rate
        FROM {
            hourly_aggregate_state_source(
                self.project_filter_sql(),
                table=self.RAW_TABLE,
                exact_hours_param=exact_hours_param,
            )
        }
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, params

    def build_deleted_hours_query(self) -> tuple[str, dict[str, Any]]:
        """List the hours of the built window that hold a deleted span.

        ``build`` sets the window; ``hours_to_replay`` turns the rows into
        ``exact_hours``.
        """
        query = deleted_hours_query(self.project_filter_sql(), table=self.RAW_TABLE)
        return query, dict(self.params)

    def _build_raw_query(self, extra_where: str) -> tuple[str, dict[str, Any]]:
        """Build a query against the raw ``spans`` table with filters applied."""
        bucket_fn = self.time_bucket_expr(self.interval)
        derived_select = ""
        if self._derived_metric is not None and self.metric_id is not None:
            derived_select = (
                f",\n            avg({_derived_attribute_metric_sql(self.metric_id)})"
                f" AS {self._derived_metric.output_column}"
            )

        query = f"""
        SELECT
            {bucket_fn}(start_time) AS time_bucket,
            avg(latency_ms) AS avg_latency,
            sum(total_tokens) AS total_tokens,
            avg(cost) AS avg_cost,
            count() AS traffic_count,
            sum(prompt_tokens) AS prompt_tokens,
            sum(completion_tokens) AS completion_tokens,
            countIf(status = 'ERROR') * 100.0 / greatest(count(), 1)
                AS error_rate{derived_select}
        FROM {self.RAW_TABLE}
        {self.project_where()}
          AND start_time >= %(start_date)s
          AND start_time < %(end_date)s
          AND {extra_where}
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, self.params

    def _exact_bound_sql(self, name: str) -> str:
        """Render a bound param; only request bounds keep sub-second precision."""

        if name not in self._EXACT_REQUEST_BOUND_PARAMS:
            return f"%({name})s"
        return exact_datetime_bound_sql(self.params, name)

    def _exact_window_sql(
        self, start: str = "start_date", end: str = "end_date"
    ) -> str:
        """Half-open ``start_time`` window, exact at DateTime64(6) precision."""

        return (
            f"start_time >= {self._exact_bound_sql(start)} "
            f"AND start_time < {self._exact_bound_sql(end)}"
        )

    def _exact_span_candidate_plan(self) -> Any | None:
        """One necessary typed-Map leaf; never replace graph membership truth."""
        if not (
            self.exact_snapshot
            and self.observe_type == "span"
            and self.resolve_span_versions
        ):
            return None
        from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
            partition_span_filter_plans,
        )

        try:
            attributes = []
            for item in self.filters:
                config = item.get("filter_config") or item.get("filterConfig") or {}
                if (
                    str(config.get("col_type") or config.get("colType") or "").upper()
                    == "SPAN_ATTRIBUTE"
                ):
                    attributes.append(item)
            plans, _ = partition_span_filter_plans(
                attributes, project_ids=self.project_ids or self.project_id
            )
        except (TypeError, ValueError):
            return None  # A graph-only shape retains its existing exact route.
        candidates = [
            plan
            for plan in plans
            if plan.raw_graph_value_witness_predicate
            and plan.scope == "span"
            and not plan.exclude_group_matches
            and plan.aggregates
            and all(
                any(
                    column in aggregate
                    for column in ("span_attr_num", "span_attr_str", "span_attr_bool")
                )
                for aggregate in plan.aggregates
            )
        ]
        # Cost order only: numeric value proofs before wider string maps.
        return min(
            candidates,
            key=lambda plan: (
                "span_attr_num[" not in plan.raw_graph_value_witness_predicate,
                plan.raw_witness_rank if plan.raw_witness_rank is not None else 100,
            ),
            default=None,
        )

    def _trace_status_live_error_mode(self) -> str:
        """Classify how native trace ``status`` filters use live-error trace IDs.

        Returns one of ``""``, ``"include"``, ``"exclude"``, ``"both"``, or
        ``"inline"`` so trace graphs can prune or exclude live ``ERROR`` traces
        using a compact ``idx_status``-seeded version collapse without running
        ``argMax`` across non-error spans and without capping late child errors
        at ``end_date``.
        """
        if self.observe_type != "trace":
            return ""
        from tracer.services.clickhouse.query_builders.filters import (
            is_native_trace_status_filter,
            trace_status_filter_matches_error,
            trace_status_filter_matches_only_error,
        )

        has_status = False
        must_include = False
        must_exclude = False
        for item in self.filters:
            if not is_native_trace_status_filter(item):
                continue
            has_status = True
            config = item.get("filter_config") or item.get("filterConfig") or {}
            raw_op = config.get("filter_op") or config.get("filterOp")
            filter_op = str(raw_op) if raw_op is not None else None
            raw_value = config.get("filter_value", config.get("filterValue"))
            if trace_status_filter_matches_only_error(filter_op, raw_value):
                must_include = True
            elif not trace_status_filter_matches_error(filter_op, raw_value):
                must_exclude = True
        if not has_status:
            return ""
        if must_include and must_exclude:
            return "both"
        if must_include:
            return "include"
        if must_exclude:
            return "exclude"
        return "inline"

    def _exact_latest_scalar_source(
        self,
        *,
        row_predicates: tuple[str, ...],
        contribution_predicates: tuple[str, ...],
        scan_start_param: str,
        scan_end_param: str,
        candidate_trace_ids_param: str | None = None,
        candidate_span_predicate: str = "",
        candidate_partition: bool = False,
        with_version: bool = False,
        live_error_trace_mode: str = "",
    ) -> str:
        """Collapse physical versions to one narrow current-row tuple.

        ``FINAL`` has to materialize every selected Map/JSON value while it
        resolves ReplacingMergeTree versions.  On the production high-volume
        project that exceeded 2 GiB before the downstream trace compaction ran.
        Instead, evaluate each requested predicate on its physical version and
        retain only booleans plus the scalar metric fields in one ``argMax``
        tuple. Grouping follows the table's exact sorting identity so
        ``optimize_aggregation_in_order`` can stream the collapse.
        """

        scalar_expressions = [
            "start_time",
            "toInt64(latency_ms)",
            "toInt64(total_tokens)",
            "cost",
            "toInt64(prompt_tokens)",
            "toInt64(completion_tokens)",
            "status",
            "toUInt8(is_deleted)",
        ]
        scalar_aliases = [
            "start_time",
            "latency_ms",
            "total_tokens",
            "cost",
            "prompt_tokens",
            "completion_tokens",
            "status",
            "is_deleted",
        ]
        scalar_expressions.extend(
            ("id", "parent_span_id", "name", "observation_type", graph_cost_flags_sql())
        )
        scalar_aliases.extend(
            ("id", "parent_span_id", "name", "observation_type", "graph_cost_flags")
        )
        if with_version:
            scalar_expressions.append("_version")
            scalar_aliases.append("_version")
        if self._derived_metric is not None and self.metric_id is not None:
            scalar_expressions.append(_derived_attribute_metric_sql(self.metric_id))
            scalar_aliases.append(self._derived_metric.row_alias)
        for index, predicate in enumerate(row_predicates):
            scalar_expressions.append(f"toUInt8(ifNull(({predicate}), 0))")
            scalar_aliases.append(f"graph_row_match_{index}")
        for index, predicate in enumerate(contribution_predicates):
            scalar_expressions.append(f"toUInt8(ifNull(({predicate}), 0))")
            scalar_aliases.append(f"graph_contribution_match_{index}")

        projected_scalars = ",\n".join(
            f"                tupleElement(graph_latest_row, {index}) AS {alias}"
            for index, alias in enumerate(scalar_aliases, start=1)
        )
        latest_tuple = ",\n".join(
            f"                            {expression}"
            for expression in scalar_expressions
        )
        tombstone_index = scalar_aliases.index("is_deleted") + 1
        candidate_trace_fragment = (
            f"\n                  AND trace_id IN %({candidate_trace_ids_param})s"
            if candidate_trace_ids_param
            else ""
        )
        skip_status_raw_seed = live_error_trace_mode in {
            "include",
            "both",
        } and self.raw_trace_candidate_predicate.startswith("status IN ")
        if (
            self.raw_trace_candidate_predicate
            and not candidate_trace_ids_param
            and not skip_status_raw_seed
        ):
            self.params.update(self.raw_trace_candidate_params)
            seed_end_clause = (
                ""
                if self.raw_trace_candidate_unbounded_end
                else f"\n                        AND start_time < %({scan_end_param})s"
            )
            candidate_trace_fragment = f"""
                  AND trace_id IN (
                      SELECT trace_id FROM {self.RAW_TABLE}
                      PREWHERE {self.project_filter_sql()}
                        AND start_time >= %({scan_start_param})s{seed_end_clause}
                      WHERE is_deleted = 0 AND ({self.raw_trace_candidate_predicate})
                      GROUP BY trace_id
                  )"""
        if (
            live_error_trace_mode in {"include", "exclude", "both"}
            and not candidate_trace_ids_param
        ):
            live_error_subquery = f"""(
                      SELECT DISTINCT trace_id
                      FROM (
                          SELECT
                              trace_id,
                              argMax(is_deleted, _version) AS latest_is_deleted,
                              argMax(status, _version) AS latest_status
                          FROM {self.RAW_TABLE}
                          PREWHERE {self.project_filter_sql()}
                            AND start_time >= %(graph_live_error_start_date)s
                          WHERE id IN (
                              SELECT id
                              FROM {self.RAW_TABLE}
                              PREWHERE {self.project_filter_sql()}
                                AND start_time >= %(graph_live_error_start_date)s
                              WHERE is_deleted = 0
                                AND status IN %(graph_live_error_status_values)s
                              GROUP BY id
                          )
                          GROUP BY
                              project_id,
                              observation_type,
                              service_name,
                              toStartOfHour(start_time),
                              trace_id,
                              id
                      ) AS graph_live_error_candidate_spans
                      WHERE latest_is_deleted = 0
                        AND upperUTF8(toString(ifNull(latest_status, ''))) = 'ERROR'
                  )"""
            if live_error_trace_mode in {"include", "both"}:
                candidate_trace_fragment += (
                    f"\n                  AND trace_id IN {live_error_subquery}"
                )
            if live_error_trace_mode in {"exclude", "both"}:
                candidate_trace_fragment += (
                    f"\n                  AND trace_id NOT IN {live_error_subquery}"
                )
        candidate_span_fragment = ""
        if candidate_span_predicate or candidate_partition:
            seed_start = (
                "graph_partition_start" if candidate_partition else scan_start_param
            )
            seed_end = "graph_partition_end" if candidate_partition else scan_end_param
            # Keep the whole candidate trace: an unselected child can prove
            # that a selected Pydantic wrapper repeats usage. Filters still run
            # on the winning row, after monetary classification.
            candidate_span_fragment = f"""
                  AND (project_id, trace_id) IN (
                      SELECT project_id, trace_id
                      FROM {self.RAW_TABLE}
                      PREWHERE {self.project_filter_sql()}
                        AND start_time >= %({seed_start})s
                        AND start_time < %({seed_end})s
                      WHERE ({candidate_span_predicate or "1 = 1"})
                  )"""
        latest_source = f"""(
            SELECT
                project_id,
                trace_id,
{projected_scalars}
            FROM (
                SELECT
                    project_id,
                    trace_id,
                    argMax(
                        tuple(
{latest_tuple}
                        ),
                        _version
                    ) AS graph_latest_row
                FROM {self.RAW_TABLE}
                PREWHERE {self.project_filter_sql()}
                  AND start_time >= %({scan_start_param})s
                  AND start_time < %({scan_end_param})s{candidate_trace_fragment}{candidate_span_fragment}
                GROUP BY
                    project_id,
                    observation_type,
                    service_name,
                    toStartOfHour(start_time),
                    trace_id,
                    id
            ) AS graph_physical_versions
            WHERE tupleElement(graph_latest_row, {tombstone_index}) = 0
        ) AS graph_latest_spans"""
        monetary_rows = graph_monetary_rows_sql(
            source=latest_source,
            columns=tuple(scalar_aliases),
            child_condition=self._exact_window_sql(),
        )
        return f"({monetary_rows}) AS graph_monetary_spans"

    def _raw_scalar_source(
        self,
        *,
        row_predicates: tuple[str, ...],
        contribution_predicates: tuple[str, ...],
        scan_start_param: str,
        scan_end_param: str,
        with_version: bool = False,
        live_error_trace_mode: str = "",
    ) -> str:
        """Project append-only physical span rows to the graph scalars.

        An optional compiler-proven positive witness may first restrict the
        outer read to candidate trace IDs. The outer read still evaluates every
        graph predicate and aggregates every span of each candidate trace, so
        the witness affects pruning only, never result semantics.
        """

        scalar_columns = [
            "trace_id",
            "start_time",
            "toInt64(latency_ms) AS latency_ms",
            "toInt64(total_tokens) AS total_tokens",
            "if(attrs_string['fi.usage.contribution'] = 'none', 0, cost) AS cost",
            "toInt64(prompt_tokens) AS prompt_tokens",
            "toInt64(completion_tokens) AS completion_tokens",
            "status",
        ]
        scalar_columns.append(f"{graph_cost_flags_sql()} AS graph_cost_flags")
        if self.observe_type == "trace":
            scalar_columns.append("parent_span_id")
        if with_version:
            scalar_columns.append("_version")
        if self._derived_metric is not None and self.metric_id is not None:
            scalar_columns.append(
                f"{_derived_attribute_metric_sql(self.metric_id)}"
                f" AS {self._derived_metric.row_alias}"
            )
        scalar_columns.extend(
            f"toUInt8(ifNull(({predicate}), 0)) AS graph_row_match_{index}"
            for index, predicate in enumerate(row_predicates)
        )
        scalar_columns.extend(
            f"toUInt8(ifNull(({predicate}), 0)) AS graph_contribution_match_{index}"
            for index, predicate in enumerate(contribution_predicates)
        )
        projected_columns = ",\n                ".join(scalar_columns)

        source = self.RAW_TABLE
        candidate_source = f"{self.RAW_TABLE} AS graph_seed_spans"
        replica_predicate = ""
        if self.raw_replica_shard_cluster:
            source = (
                f"cluster('{self.raw_replica_shard_cluster}', "
                f"currentDatabase(), {self.RAW_TABLE}) AS spans"
            )
            candidate_source = (
                f"cluster('{self.raw_replica_shard_cluster}', "
                f"currentDatabase(), {self.RAW_TABLE}) AS graph_seed_spans"
            )
            self.params["graph_replica_shard_count"] = self.raw_replica_shard_count
            replica_predicate = (
                "\n              AND modulo(toRelativeDayNum(start_time), "
                "%(graph_replica_shard_count)s) = shardNum() - 1"
            )

        set_operator = "GLOBAL IN" if self.raw_replica_shard_cluster else "IN"
        not_set_operator = (
            "GLOBAL NOT IN" if self.raw_replica_shard_cluster else "NOT IN"
        )
        candidate_trace_fragment = ""
        skip_status_raw_seed = live_error_trace_mode in {
            "include",
            "both",
        } and self.raw_trace_candidate_predicate.startswith("status IN ")
        if self.raw_trace_candidate_predicate and not skip_status_raw_seed:
            if self.observe_type != "trace":
                raise ValueError("raw trace candidates require trace graph mode")
            duplicate_params = set(self.params).intersection(
                self.raw_trace_candidate_params
            )
            if duplicate_params:
                raise ValueError(
                    f"duplicate raw trace candidate params: {duplicate_params}"
                )
            self.params.update(self.raw_trace_candidate_params)
            # GLOBAL IN broadcasts one materialised set to every shard and is
            # required only when the source is a cluster table. On a single
            # node it forces that same temporary set where a plain IN lets the
            # reader use the subquery as an index condition instead.
            seed_end_clause = (
                ""
                if self.raw_trace_candidate_unbounded_end
                else (
                    "\n                    AND start_time < "
                    f"{self._exact_bound_sql(scan_end_param)}"
                )
            )
            seed_start = self._exact_bound_sql(scan_start_param)
            candidate_trace_fragment = f"""
              AND trace_id {set_operator} (
                  SELECT trace_id
                  FROM {candidate_source}
                  PREWHERE project_id = toUUID(%(project_id)s)
                    AND start_time >= {seed_start}{seed_end_clause}{replica_predicate}
                  WHERE is_deleted = 0
                    AND ({self.raw_trace_candidate_predicate})
                  GROUP BY trace_id
              )"""
        if live_error_trace_mode in {"include", "exclude", "both"}:
            live_err_start = "start_time >= %(graph_live_error_start_date)s"
            live_error_subquery = f"""(
                  SELECT DISTINCT trace_id
                  FROM (
                      SELECT
                          trace_id,
                          argMax(is_deleted, _version) AS latest_is_deleted,
                          argMax(status, _version) AS latest_status
                      FROM {source}
                      PREWHERE {self.project_filter_sql()}
                        AND {live_err_start}{replica_predicate}
                      WHERE id {set_operator} (
                          SELECT id
                          FROM {candidate_source}
                          PREWHERE {self.project_filter_sql()}
                            AND {live_err_start}{replica_predicate}
                          WHERE is_deleted = 0
                            AND status IN %(graph_live_error_status_values)s
                          GROUP BY id
                      )
                      GROUP BY
                          project_id,
                          observation_type,
                          service_name,
                          toStartOfHour(start_time),
                          trace_id,
                          id
                  ) AS graph_live_error_candidate_spans
                  WHERE latest_is_deleted = 0
                    AND upperUTF8(toString(ifNull(latest_status, ''))) = 'ERROR'
              )"""
            if live_error_trace_mode in {"include", "both"}:
                candidate_trace_fragment += (
                    f"\n              AND trace_id {set_operator} {live_error_subquery}"
                )
            if live_error_trace_mode in {"exclude", "both"}:
                candidate_trace_fragment += (
                    f"\n              AND trace_id {not_set_operator} "
                    f"{live_error_subquery}"
                )

        return f"""(
            SELECT
                {projected_columns}
            FROM {source}
            PREWHERE {self.project_filter_sql()}
              AND start_time >= {self._exact_bound_sql(scan_start_param)}
              AND start_time < {self._exact_bound_sql(scan_end_param)}{replica_predicate}{candidate_trace_fragment}
            WHERE is_deleted = 0
        ) AS graph_raw_spans"""

    def _graph_scalar_source(
        self,
        *,
        row_predicates: tuple[str, ...],
        contribution_predicates: tuple[str, ...],
        scan_start_param: str,
        scan_end_param: str,
        with_version: bool = False,
        live_error_trace_mode: str = "",
    ) -> str:
        if self.resolve_span_versions:
            # Replay the complete replacement-key hours before applying mutable
            # output timestamps. Cost and coverage must not select an old poll.
            for source, target, upper in (
                (scan_start_param, "graph_scalar_scan_start", False),
                (scan_end_param, "graph_scalar_scan_end", True),
            ):
                boundary = self.params[source]
                rounded = boundary.replace(minute=0, second=0, microsecond=0)
                self.params[target] = (
                    rounded + timedelta(hours=1)
                    if upper and rounded < boundary
                    else rounded
                )
            return self._exact_latest_scalar_source(
                row_predicates=row_predicates,
                contribution_predicates=contribution_predicates,
                scan_start_param="graph_scalar_scan_start",
                scan_end_param="graph_scalar_scan_end",
                with_version=with_version,
                live_error_trace_mode=live_error_trace_mode,
            )
        return self._raw_scalar_source(
            row_predicates=row_predicates,
            contribution_predicates=contribution_predicates,
            scan_start_param=scan_start_param,
            scan_end_param=scan_end_param,
            with_version=with_version,
            live_error_trace_mode=live_error_trace_mode,
        )

    def build_exact_trace_contribution_batch(
        self,
        trace_ids: list[str] | tuple[str, ...],
    ) -> tuple[str, dict[str, Any]]:
        """Return exact additive bucket states for a finite matched-trace batch.

        Trace membership is intentionally absent here.  The asynchronous exact
        reader first exhausts the trace list's latest-state cursor and passes
        only fully classified identities to this method.  Constraining the raw
        latest-state collapse by those immutable identities prevents the
        tenant-wide per-trace hash state that can exceed ClickHouse memory.

        Every output column is additive across batches.  The caller must merge
        all batches before deriving averages or publishing a snapshot.
        """

        if not self.exact_snapshot or self.observe_type != "trace":
            raise ValueError(
                "exact trace contribution batches require an exact trace builder"
            )
        normalized_trace_ids = tuple(
            dict.fromkeys(str(trace_id) for trace_id in trace_ids if trace_id)
        )
        if not normalized_trace_ids:
            return "", {}
        if len(normalized_trace_ids) > 5_000:
            raise ValueError("exact trace contribution batch exceeds 5000 identities")
        if self.start_date is None or self.end_date is None:
            self.start_date, self.end_date = self.parse_time_range(self.filters)
        assert self.start_date is not None and self.end_date is not None
        # CH25 replaces versions by ``toStartOfHour(start_time)``. A newer poll
        # may correct the producer timestamp across the exact request boundary
        # while remaining in that same physical identity. Scan both boundary
        # hours completely, collapse first, then apply the frozen output window
        # through ``contribution_condition`` below.
        trace_scan_start = self.start_date.replace(
            minute=0,
            second=0,
            microsecond=0,
        )
        trace_scan_end = self.end_date.replace(
            minute=0,
            second=0,
            microsecond=0,
        )
        if trace_scan_end < self.end_date:
            trace_scan_end += timedelta(hours=1)
        self.params.update(
            {
                "start_date": self.start_date,
                "end_date": self.end_date,
                "graph_trace_scan_start": trace_scan_start,
                "graph_trace_scan_end": trace_scan_end,
                "graph_candidate_trace_ids": normalized_trace_ids,
            }
        )

        from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
            compile_exact_graph_row_predicates,
        )

        exact_filter_plan = compile_exact_graph_row_predicates(
            self.filters,
            project_id=str(self.project_id),
            observe_type=self.observe_type,
            annotation_label_ids=self.annotation_label_ids,
            skill_window_bounds=(self.start_date, self.end_date),
        )
        self.params.update(exact_filter_plan.params)
        output_window = self._exact_window_sql()
        contribution_terms = [
            output_window,
            *(
                f"graph_contribution_match_{index} = 1"
                for index in range(len(exact_filter_plan.contribution_predicates))
            ),
        ]
        contribution_condition = " AND ".join(
            f"({predicate})" for predicate in contribution_terms
        )
        latest_source = self._exact_latest_scalar_source(
            row_predicates=(),
            contribution_predicates=exact_filter_plan.contribution_predicates,
            scan_start_param="graph_trace_scan_start",
            scan_end_param="graph_trace_scan_end",
            candidate_trace_ids_param="graph_candidate_trace_ids",
        )
        bucket_fn = self.time_bucket_expr(self.interval)
        derived_select = ""
        if self._derived_metric is not None:
            derived_column = self._derived_metric.row_alias
            derived_select = (
                f",\n            sumIf("
                f"ifNull({derived_column}, 0.0), "
                f"({contribution_condition}) AND isNotNull({derived_column})"
                f") AS {self._derived_metric.sum_column}"
                f",\n            countIf("
                f"({contribution_condition}) AND isNotNull({derived_column})"
                f") AS {self._derived_metric.count_column}"
            )
        query = f"""
        SELECT
            {bucket_fn}(start_time) AS time_bucket,
            sumIf(toInt64(latency_ms), {contribution_condition}) AS latency_sum,
            sumIf(toInt64(total_tokens), {contribution_condition})
                AS total_tokens,
            sumIf(
                toDecimal128(toString(ifNull(cost, 0.0)), 18),
                {contribution_condition}
            ) AS cost_sum,
            sumIf(cost, ({contribution_condition}) AND graph_cost_flags.1) AS cost_known_subtotal,
            countIf(({contribution_condition}) AND graph_cost_flags.1) AS known_cost_fact_count,
            countIf(({contribution_condition}) AND graph_cost_flags.2) AS unknown_cost_fact_count,
            countIf({contribution_condition}) AS traffic_count,
            sumIf(toInt64(prompt_tokens), {contribution_condition})
                AS prompt_tokens,
            sumIf(toInt64(completion_tokens), {contribution_condition})
                AS completion_tokens,
            countIf(
                ({contribution_condition})
                AND upper(status) IN ('ERROR', 'ERRORED', 'FAILED')
            ) AS error_count{derived_select}
        FROM {latest_source}
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, self.params

    def build_exact_span_partition(
        self,
        *,
        partition_start: datetime,
        partition_end: datetime,
        exact_filter_plan: Any | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Return additive exact span states for one storage-identity range.

        The physical scan bounds must be whole hours because the spans table's
        replacement key contains ``toStartOfHour(start_time)``. The direct
        writer can receive a corrected exact timestamp on a newer version, so
        an arbitrary event-time cut before ``argMax`` is not exact. Scan every
        version in each covered hour, collapse current state first, and only
        then apply the intersection with the requested output window. The
        caller merges states only after every required scan succeeds.
        """

        if not self.exact_snapshot or self.observe_type != "span":
            raise ValueError("exact span partitions require an exact span builder")
        if self.start_date is None or self.end_date is None:
            self.start_date, self.end_date = self.parse_time_range(self.filters)
        assert self.start_date is not None and self.end_date is not None
        if not (
            partition_start < partition_end
            and partition_start.minute == 0
            and partition_start.second == 0
            and partition_start.microsecond == 0
            and partition_end.minute == 0
            and partition_end.second == 0
            and partition_end.microsecond == 0
        ):
            raise ValueError("exact span partition must use whole-hour scan bounds")
        contribution_start = max(partition_start, self.start_date)
        contribution_end = min(partition_end, self.end_date)
        if contribution_start >= contribution_end:
            raise ValueError("exact span partition must overlap the request window")

        if exact_filter_plan is None:
            from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
                compile_exact_graph_row_predicates,
            )

            exact_filter_plan = compile_exact_graph_row_predicates(
                self.filters,
                project_id=str(self.project_id),
                observe_type=self.observe_type,
                annotation_label_ids=self.annotation_label_ids,
                skill_window_bounds=(self.start_date, self.end_date),
            )
        self.params.update(exact_filter_plan.params)
        self.params.update(
            {
                "start_date": self.start_date,
                "end_date": self.end_date,
                "graph_partition_start": partition_start,
                "graph_partition_end": partition_end,
                "graph_contribution_start": contribution_start,
                "graph_contribution_end": contribution_end,
            }
        )

        contribution_terms = [
            self._exact_window_sql(
                "graph_contribution_start", "graph_contribution_end"
            ),
            *(
                f"graph_contribution_match_{index} = 1"
                for index in range(len(exact_filter_plan.contribution_predicates))
            ),
        ]
        contribution_condition = " AND ".join(
            f"({predicate})" for predicate in contribution_terms
        )
        from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
            match_condition_terms,
        )

        row_filter = " AND ".join(
            match_condition_terms(
                exact_filter_plan.match_condition_groups, "graph_row_match_"
            )
        )
        filters = [contribution_condition]
        if row_filter:
            filters.append(row_filter)
        exact_row_filter = " AND ".join(f"({item})" for item in filters)

        candidate_predicate = ""
        candidate_plan = self._exact_span_candidate_plan()
        if candidate_plan is not None:
            from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
                _namespace_params,
            )
            from tracer.services.clickhouse.v2.query_builders.filters import (
                rewrite_v1_sql_to_v2,
            )

            candidate_predicate, candidate_params = _namespace_params(
                rewrite_v1_sql_to_v2(candidate_plan.raw_graph_value_witness_predicate),
                candidate_plan.params,
                filter_index="span_seed",
            )
            self.params.update(candidate_params)
        # A summary and its child can occupy different partitions. Seed only
        # traces touching this partition, then replay their full request window
        # for the proof; exact_row_filter still owns the output partition.
        snapshot_start = self.start_date.replace(minute=0, second=0, microsecond=0)
        snapshot_end = self.end_date.replace(minute=0, second=0, microsecond=0)
        if snapshot_end < self.end_date:
            snapshot_end += timedelta(hours=1)
        self.params.update(
            graph_partition_snapshot_start=snapshot_start,
            graph_partition_snapshot_end=snapshot_end,
        )
        latest_source = self._exact_latest_scalar_source(
            row_predicates=exact_filter_plan.predicates,
            contribution_predicates=exact_filter_plan.contribution_predicates,
            scan_start_param="graph_partition_snapshot_start",
            scan_end_param="graph_partition_snapshot_end",
            candidate_span_predicate=candidate_predicate,
            candidate_partition=True,
        )
        bucket_fn = self.time_bucket_expr(self.interval)
        derived_select = ""
        if self._derived_metric is not None:
            derived_column = self._derived_metric.row_alias
            derived_select = (
                f",\n            sumIf("
                f"ifNull({derived_column}, 0.0), isNotNull({derived_column})"
                f") AS {self._derived_metric.sum_column}"
                f",\n            countIf(isNotNull({derived_column}))"
                f" AS {self._derived_metric.count_column}"
            )
        query = f"""
        SELECT
            {bucket_fn}(start_time) AS time_bucket,
            sum(toInt64(latency_ms)) AS latency_sum,
            sum(toInt64(total_tokens)) AS total_tokens,
            sum(cost) AS cost_sum,
            sumIf(cost, graph_cost_flags.1) AS cost_known_subtotal,
            countIf(graph_cost_flags.1) AS known_cost_fact_count,
            countIf(graph_cost_flags.2) AS unknown_cost_fact_count,
            count() AS traffic_count,
            sum(toInt64(prompt_tokens)) AS prompt_tokens,
            sum(toInt64(completion_tokens)) AS completion_tokens,
            countIf(upper(status) IN ('ERROR', 'ERRORED', 'FAILED'))
                AS error_count{derived_select}
        FROM {latest_source}
        WHERE {exact_row_filter}
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        # Repeated partition builds mutate ``self.params``. Return an isolated
        # snapshot so a queued statement can never inherit the next slice.
        return query, dict(self.params)

    def _build_exact_raw_query(
        self,
        row_predicates: tuple[str, ...],
        output_window_only: tuple[bool, ...],
        required_matches: tuple[bool, ...],
        match_condition_groups: tuple[tuple[tuple[int, bool], ...], ...],
        contribution_predicates: tuple[str, ...],
        *,
        root_contribution: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """Aggregate the configured scalar source over the bounded window.

        The ordinary statement contains exactly one physical ``spans``
        reference. A caller may provide one separately cost-gated exhaustive
        raw witness, adding a candidate-ID scan before the unchanged outer
        aggregation. ClickHouse 25.3 expands a CTE independently at each use,
        so this is emitted as an explicit pruning subquery rather than a named
        shared-scan claim. Neither route uses ``FINAL`` or sampling.

        The latest scalar source first proves monetary summaries with two
        events per live row, grouped by immediate-parent identity. A filtered
        trace graph then collapses those rows to ``(trace_id, output bucket)``. Attribute/Map/JSON columns are consumed
        by local ``max(predicate)`` aggregates and never cross that boundary.
        A second compact aggregation computes each trace's any-sibling flags
        and packs its exact additive bucket states; the outer query merges
        those states. This preserves exact averages through ``sum / count``
        without retaining raw rows in a window-function buffer (the shape that
        exceeded the production 2-GiB query memory limit).

        A span graph applies filters directly to contributing rows. Explicit
        ``PREWHERE`` contains only immutable identity/range predicates whose
        values are shared by every physical version; the winning tombstone and
        every mutable predicate are resolved inside/after ``argMax``.
        """

        assert self.start_date is not None and self.end_date is not None
        if not (
            len(row_predicates) == len(output_window_only) == len(required_matches)
        ):
            raise AssertionError("exact graph predicate scopes must align")
        if any(
            not group
            or any(index < 0 or index >= len(row_predicates) for index, _ in group)
            for group in match_condition_groups
        ):
            raise AssertionError("exact graph match groups must reference predicates")
        bucket_fn = self.time_bucket_expr(self.interval)
        output_window = self._exact_window_sql()
        contribution_terms = [
            output_window,
            *(
                f"graph_contribution_match_{index} = 1"
                for index in range(len(contribution_predicates))
            ),
        ]
        contribution_condition = " AND ".join(
            f"({predicate})" for predicate in contribution_terms
        )

        if self.observe_type == "trace" and row_predicates:
            from tracer.services.clickhouse.query_builders import exact_graph_predicates
            from tracer.services.clickhouse.query_builders.filters import (
                TRACE_ERROR_STATUS_PREDICATE,
                TRACE_ERROR_STATUS_VALUES,
            )

            live_error_trace_mode = (
                self._trace_status_live_error_mode()
                if TRACE_ERROR_STATUS_PREDICATE in row_predicates
                else ""
            )
            effective_row_predicates = row_predicates
            error_predicate_indices: tuple[int, ...] = ()
            if live_error_trace_mode:
                self.params["graph_live_error_start_date"] = (
                    self.start_date - timedelta(days=1)
                ).replace(minute=0, second=0, microsecond=0)
                self.params["graph_live_error_status_values"] = (
                    TRACE_ERROR_STATUS_VALUES
                )
                error_predicate_indices = tuple(
                    index
                    for index, predicate in enumerate(row_predicates)
                    if predicate == TRACE_ERROR_STATUS_PREDICATE
                )
                if live_error_trace_mode in {"include", "both"}:
                    replacement_pred = "1 = 1"
                else:
                    replacement_pred = "0 = 1"
                effective_row_predicates = tuple(
                    replacement_pred if pred == TRACE_ERROR_STATUS_PREDICATE else pred
                    for pred in row_predicates
                )

            local_match_columns = ",\n".join(
                "                max(toUInt8(ifNull(("
                + f"graph_row_match_{index} = 1"
                + (
                    f") AND ({output_window}), 0))) "
                    if output_window_only[index]
                    else "), 0))) "
                )
                + f"AS graph_bucket_match_{index}"
                for index in range(len(effective_row_predicates))
            )
            trace_match_columns = ",\n".join(
                f"                max(graph_bucket_match_{index}) "
                f"AS graph_match_{index}"
                for index in range(len(effective_row_predicates))
            )

            match_having = "\n              AND ".join(
                exact_graph_predicates.match_condition_terms(
                    match_condition_groups, "graph_match_"
                )
            )
            if live_error_trace_mode == "inline" and error_predicate_indices:
                inline_source = self.RAW_TABLE
                inline_candidate_source = f"{self.RAW_TABLE} AS graph_seed_spans"
                inline_replica = ""
                inline_set_op = "IN"
                if self.raw_replica_shard_cluster and not self.resolve_span_versions:
                    inline_source = (
                        f"cluster('{self.raw_replica_shard_cluster}', "
                        f"currentDatabase(), {self.RAW_TABLE}) AS spans"
                    )
                    inline_candidate_source = (
                        f"cluster('{self.raw_replica_shard_cluster}', "
                        f"currentDatabase(), {self.RAW_TABLE}) AS graph_seed_spans"
                    )
                    self.params["graph_replica_shard_count"] = (
                        self.raw_replica_shard_count
                    )
                    inline_replica = (
                        "\n                  AND modulo(toRelativeDayNum(start_time), "
                        "%(graph_replica_shard_count)s) = shardNum() - 1"
                    )
                    inline_set_op = "GLOBAL IN"
                inline_err_start = "start_time >= %(graph_live_error_start_date)s"
                inline_error_expr = f"""trace_id {inline_set_op} (
                  SELECT DISTINCT trace_id
                  FROM (
                      SELECT
                          trace_id,
                          argMax(is_deleted, _version) AS latest_is_deleted,
                          argMax(status, _version) AS latest_status
                      FROM {inline_source}
                      PREWHERE {self.project_filter_sql()}
                        AND {inline_err_start}{inline_replica}
                      WHERE id {inline_set_op} (
                          SELECT id
                          FROM {inline_candidate_source}
                          PREWHERE {self.project_filter_sql()}
                            AND {inline_err_start}{inline_replica}
                          WHERE is_deleted = 0
                            AND status IN %(graph_live_error_status_values)s
                          GROUP BY id
                      )
                      GROUP BY
                          project_id,
                          observation_type,
                          service_name,
                          toStartOfHour(start_time),
                          trace_id,
                          id
                  ) AS graph_live_error_candidate_spans
                  WHERE latest_is_deleted = 0
                    AND upperUTF8(toString(ifNull(latest_status, ''))) = 'ERROR'
              )"""
                for error_index in error_predicate_indices:
                    match_having = match_having.replace(
                        f"graph_match_{error_index} = 1",
                        inline_error_expr,
                    )
            sentinel_bucket = (
                f"{bucket_fn}(toDateTime64('1970-01-01 00:00:00', 6, 'UTC'))"
            )
            self.params["graph_witness_start_date"] = self.start_date - timedelta(
                days=1
            )
            self.params["graph_witness_end_date"] = self.end_date + timedelta(days=1)
            latest_source = self._graph_scalar_source(
                row_predicates=effective_row_predicates,
                contribution_predicates=contribution_predicates,
                scan_start_param="graph_witness_start_date",
                scan_end_param="graph_witness_end_date",
                with_version=root_contribution,
                live_error_trace_mode=live_error_trace_mode,
            )

            # A voice call contributes its root once per bucket. A re-polled
            # root stays several live physical rows until ClickHouse merges
            # them, so take the newest version's scalars, as the Voice list
            # does, instead of adding every version.
            def contributed(value: str) -> str:
                if root_contribution:
                    return f"argMaxIf({value}, _version, {contribution_condition})"
                return f"sumIf({value}, {contribution_condition})"

            if root_contribution:
                row_count = f"toUInt64(countIf({contribution_condition}) > 0)"
                # The population is one root per trace already.
                trace_count = row_count
                error_count = (
                    f"toUInt64(upper({contributed('status')})"
                    " IN ('ERROR', 'ERRORED', 'FAILED'))"
                )
            else:
                row_count = f"countIf({contribution_condition})"
                # The averages divide by spans; the bars count the traces that
                # began in the bucket, as the Traffic chart does.
                trace_count = (
                    f"toUInt64(countIf(({contribution_condition})"
                    f" AND {_IS_TRACE_ROOT}) > 0)"
                )
                error_count = f"""countIf(
                            ({contribution_condition})
                            AND upper(status) IN ('ERROR', 'ERRORED', 'FAILED')
                        )"""
            derived_bucket_tuple_fields = ""
            derived_stage1_columns = ""
            derived_outer_select = ""
            if self._derived_metric is not None:
                derived_column = self._derived_metric.row_alias
                if root_contribution:
                    # Wrap nullable value in a tuple so argMaxIf never falls
                    # back to an older non-null version when the newest cleared it.
                    latest_derived = (
                        f"if(countIf({contribution_condition}) > 0, "
                        f"tupleElement(argMaxIf(tuple({derived_column}), "
                        f"_version, {contribution_condition}), 1), "
                        f"CAST(NULL AS Nullable(Float64)))"
                    )
                    derived_stage1_columns = (
                        f",\n                        ifNull({latest_derived}, 0.0)"
                        f" AS graph_derived_sum"
                        f",\n                        toUInt64(isNotNull({latest_derived}))"
                        f" AS graph_derived_count"
                    )
                else:
                    derived_stage1_columns = (
                        f",\n                        sumIf("
                        f"ifNull({derived_column}, 0.0), "
                        f"({contribution_condition}) AND isNotNull({derived_column})"
                        f") AS graph_derived_sum"
                        f",\n                        countIf("
                        f"({contribution_condition}) AND isNotNull({derived_column})"
                        f") AS graph_derived_count"
                    )
                derived_bucket_tuple_fields = (
                    ",\n                            graph_derived_sum"
                    ",\n                            graph_derived_count"
                )
                derived_outer_select = (
                    ",\n            if("
                    "\n                sum(tupleElement(graph_output_bucket, 14)) > 0,"
                    "\n                sum(tupleElement(graph_output_bucket, 13))"
                    "\n                    / greatest(sum(tupleElement(graph_output_bucket, 14)), 1),"
                    "\n                CAST(NULL AS Nullable(Float64))"
                    f"\n            ) AS {self._derived_metric.output_column}"
                )
            source = f"""(
            SELECT
                graph_output_bucket
            FROM (
                SELECT
                    trace_id,
{trace_match_columns},
                    groupArrayIf(
                        tuple(
                            graph_bucket,
                            graph_latency_sum,
                            graph_total_tokens_sum,
                            graph_cost_sum,
                            graph_row_count,
                            graph_prompt_tokens_sum,
                            graph_completion_tokens_sum,
                            graph_error_count,
                            graph_cost_known_subtotal,
                            graph_known_cost_fact_count,
                            graph_unknown_cost_fact_count,
                            graph_trace_count{derived_bucket_tuple_fields}
                        ),
                        graph_in_output_window = 1 AND graph_row_count > 0
                    ) AS graph_output_buckets
                FROM (
                    SELECT
                        trace_id,
                        if(
                            {output_window},
                            {bucket_fn}(start_time),
                            {sentinel_bucket}
                        ) AS graph_bucket,
                        toUInt8({output_window}) AS graph_in_output_window,
                        {contributed("toInt64(latency_ms)")}
                            AS graph_latency_sum,
                        {contributed("toInt64(total_tokens)")}
                            AS graph_total_tokens_sum,
                        {contributed("cost")}
                            AS graph_cost_sum,
                        {row_count} AS graph_row_count,
                        {contributed("toInt64(prompt_tokens)")}
                            AS graph_prompt_tokens_sum,
                        {contributed("toInt64(completion_tokens)")}
                            AS graph_completion_tokens_sum,
                        {error_count} AS graph_error_count,
                        {trace_count} AS graph_trace_count,
                        {contributed("if(graph_cost_flags.1, cost, 0)")} AS graph_cost_known_subtotal,
                        {contributed("toUInt64(graph_cost_flags.1)")} AS graph_known_cost_fact_count,
                        {contributed("toUInt64(graph_cost_flags.2)")} AS graph_unknown_cost_fact_count{derived_stage1_columns},
{local_match_columns}
                    FROM {latest_source}
                    GROUP BY trace_id, graph_bucket, graph_in_output_window
                ) AS graph_trace_buckets
                GROUP BY trace_id
                HAVING {match_having}
            ) AS matched_traces
            ARRAY JOIN graph_output_buckets AS graph_output_bucket
        ) AS matched_trace_buckets"""
            query = f"""
        SELECT
            tupleElement(graph_output_bucket, 1) AS time_bucket,
            sum(tupleElement(graph_output_bucket, 2))
                / greatest(sum(tupleElement(graph_output_bucket, 5)), 1)
                AS avg_latency,
            sum(tupleElement(graph_output_bucket, 3)) AS total_tokens,
            sum(tupleElement(graph_output_bucket, 4))
                / greatest(sum(tupleElement(graph_output_bucket, 5)), 1)
                AS avg_cost,
            sum(tupleElement(graph_output_bucket, 12)) AS traffic_count,
            sum(tupleElement(graph_output_bucket, 6)) AS prompt_tokens,
            sum(tupleElement(graph_output_bucket, 7)) AS completion_tokens,
            sum(tupleElement(graph_output_bucket, 8)) * 100.0
                / greatest(sum(tupleElement(graph_output_bucket, 5)), 1)
                AS error_rate,
            sum(tupleElement(graph_output_bucket, 9)) AS cost_known_subtotal,
            sum(tupleElement(graph_output_bucket, 10)) AS known_cost_fact_count,
            sum(tupleElement(graph_output_bucket, 11)) AS unknown_cost_fact_count{derived_outer_select}
        FROM {source}
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
            return query, self.params

        from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
            match_condition_terms,
        )

        row_filter = " AND ".join(
            match_condition_terms(match_condition_groups, "graph_row_match_")
        )
        filters = [contribution_condition]
        if row_filter:
            filters.append(row_filter)
        exact_row_filter = " AND ".join(f"({item})" for item in filters)
        latest_source = self._graph_scalar_source(
            row_predicates=row_predicates,
            contribution_predicates=contribution_predicates,
            scan_start_param="start_date",
            scan_end_param="end_date",
        )
        # The averages divide by spans; the bars of a trace graph count the traces
        # that began in the bucket. A contribution predicate here leaves out
        # dates, not child spans.
        traffic_count = (
            f"uniqExactIf(trace_id, {_IS_TRACE_ROOT})"
            if self.observe_type == "trace"
            else "count()"
        )
        derived_select = ""
        if self._derived_metric is not None:
            derived_select = (
                f",\n            avg({self._derived_metric.row_alias})"
                f" AS {self._derived_metric.output_column}"
            )
        query = f"""
        SELECT
            {bucket_fn}(start_time) AS time_bucket,
            avg(latency_ms) AS avg_latency,
            sum(total_tokens) AS total_tokens,
            avg(cost) AS avg_cost,
            {traffic_count} AS traffic_count,
            sum(prompt_tokens) AS prompt_tokens,
            sum(completion_tokens) AS completion_tokens,
            countIf(upper(status) IN ('ERROR', 'ERRORED', 'FAILED'))
                * 100.0 / greatest(count(), 1) AS error_rate,
            sumIf(cost, graph_cost_flags.1) AS cost_known_subtotal,
            countIf(graph_cost_flags.1) AS known_cost_fact_count,
            countIf(graph_cost_flags.2) AS unknown_cost_fact_count{derived_select}
        FROM {latest_source}
        WHERE {exact_row_filter}
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        return query, self.params
