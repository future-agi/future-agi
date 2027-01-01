"""Observe-only usage predicates over the same totals as page hydration.

Acquisition still walks canonical roots in its bounded order. Usage is a
residual predicate, evaluated only for that finite candidate batch, so a zero
root cannot exclude a trace whose generation carries the matching usage.
Voice, prototype, tasks and raw SPAN_ATTRIBUTE filters retain their contracts.
"""

import re
from datetime import UTC, datetime, timedelta

from tracer.services.clickhouse.query_builders.base import _unix_microseconds
from tracer.services.clickhouse.query_builders.filter_seed_witness import (
    ceil_hour,
    floor_hour,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.query_builders.trace_usage import (
    USAGE_COLUMNS,
    usage_aggregate_sql,
    usage_coverage_sql,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.why_compare import TRACE_LOOKBACK
from tracer.services.simulation_visibility import (
    SIMULATION_FILTER_EXCLUDE,
    SIMULATION_FILTER_ONLY,
    marked_row_sql,
)


def usage_column(item):
    config = item.get("filter_config") or item.get("filterConfig") or {}
    if (config.get("col_type") or config.get("colType") or "NORMAL") not in (
        "NORMAL",
        "SYSTEM_METRIC",
    ):
        return None
    key = item.get("column_id") or item.get("columnId")
    column = ClickHouseFilterBuilderV2.SYSTEM_METRIC_MAP.get(key, key)
    return column if column in USAGE_COLUMNS else None


def content_filter(item):
    """An input/output SYSTEM_METRIC leaf (Observe's Input/Output filter)."""
    config = item.get("filter_config") or item.get("filterConfig") or {}
    col_type = str(config.get("col_type") or config.get("colType") or "").upper()
    key = item.get("column_id") or item.get("columnId")
    return col_type == "SYSTEM_METRIC" and key in ("input", "output")


def trace_id_list_filter(item: dict) -> bool:
    """A NORMAL ``trace_id`` text in/not_in id list (bookmark or topic scope)."""
    config = item.get("filter_config") or item.get("filterConfig") or {}
    key = item.get("column_id") or item.get("columnId")
    value = (
        config["filter_value"]
        if "filter_value" in config
        else config.get("filterValue")
    )
    return (
        key == "trace_id"
        and (config.get("col_type") or config.get("colType") or "NORMAL") == "NORMAL"
        and (config.get("filter_op") or config.get("filterOp")) in ("in", "not_in")
        and isinstance(value, list)
    )


_PARAM_REF = re.compile(r"%\((\w+)\)s")
# The trace-list usage sort depends on TRACE_LOOKBACK (from why_compare);
# changing it changes which spans the outer FINAL read covers.
# DateTime64 range the span bounds are clamped to (naive UTC, like the window).
_SPAN_BOUND_MIN = datetime(1970, 1, 1)
_SPAN_BOUND_MAX = datetime(2299, 12, 31)


def _naive_utc(moment: datetime) -> datetime:
    return (
        moment.astimezone(UTC).replace(tzinfo=None)
        if moment.tzinfo is not None
        else moment
    )


def _prefix_params(sql, params, prefix):
    """Rename ``params`` (and their references in ``sql``) with ``prefix`` so
    two independently compiled fragments can share one statement."""

    def rename(match):
        name = match.group(1)
        return f"%({prefix}{name})s" if name in params else match.group(0)

    renamed = {f"{prefix}{name}": value for name, value in params.items()}
    return _PARAM_REF.sub(rename, sql), renamed


class ObserveUsageFilterBuilderV2(ClickHouseFilterBuilderV2):
    def _build_system_metric_condition(
        self, col_id, filter_type, filter_op, filter_value
    ):
        column = self.SYSTEM_METRIC_MAP.get(col_id, col_id)
        if column not in USAGE_COLUMNS or self.query_mode != self.QUERY_MODE_TRACE:
            return super()._build_system_metric_condition(
                col_id, filter_type, filter_op, filter_value
            )
        # This compiler is private to the bounded Observe classifier. Refuse a
        # tenant-wide usage aggregate if a future caller forgets the batch.
        if self.candidate_ids_param is None or not self.project_ids:
            raise ValueError("Observe usage filtering requires scoped candidate traces")
        predicate = super()._build_column_condition(
            f"usage_{column}", filter_type, filter_op, filter_value
        )
        # The single-project identity-only classifier deliberately omits the
        # constant project column. Org-scoped classifiers carry it and require
        # tuple membership so identical trace IDs cannot pool or cross-match.
        identity = "project_id, trace_id" if self._org_scoped else "trace_id"
        lhs = f"({identity})" if self._org_scoped else identity
        usage_agg = usage_aggregate_sql(coverage="usage_coverage", materialized=True)
        usage_coverage = usage_coverage_sql(attrs="attrs_string", include_summary=True)
        return f"""{lhs} IN (
            SELECT {identity} FROM (
                SELECT project_id, trace_id,
                       usage_metrics.2 AS usage_cost,
                       usage_metrics.3 AS usage_total_tokens,
                       usage_metrics.4 AS usage_prompt_tokens,
                       usage_metrics.5 AS usage_completion_tokens
                FROM (
                    SELECT project_id, trace_id, {usage_agg}
                    FROM (
                        SELECT id, parent_span_id, name, observation_type, project_id,
                               cost, total_tokens, prompt_tokens, completion_tokens,
                               trace_id,
                               {usage_coverage} AS usage_coverage
                        FROM spans FINAL
                        PREWHERE {self._project_scope_predicate()}
                            {self._candidate_filter("trace_id")}
                        WHERE is_deleted = 0
                    ) AS live_usage_spans
                    GROUP BY project_id, trace_id
                ) AS trace_usage_grouped
                ARRAY JOIN trace_usage_metrics AS usage_metrics
            ) AS trace_usage
            WHERE {predicate}
        )"""


class ObserveTraceListQueryBuilderV2(TraceListQueryBuilderV2):
    _FILTER_BUILDER_CLS = ObserveUsageFilterBuilderV2

    def build_usage_sorted_query(
        self, sort_params, *, count_only=False, include_total=False
    ):
        """Exact global usage order, never a page-local/client-side sort.

        Only project-scoped usage/time/content predicates and the list's own
        Bookmarked trace scope are supported. The root time window selects
        trace identities, while the outer FINAL read is bounded to that window
        widened by TRACE_LOOKBACK on each side; the caller passes the request
        wall as the server execution cap. Unlike the newest-first scanner this
        path cannot publish a partial prefix.
        """
        if not self.project_id or self.project_ids is not None or not sort_params:
            raise ValueError("Usage sorting requires one project and an explicit sort")
        if any(item.get("column_id") not in USAGE_COLUMNS for item in sort_params):
            raise ValueError("Only cost and token sorting is supported")
        if any(
            not self.is_datetime_filter(item)
            and not usage_column(item)
            and not content_filter(item)
            and not trace_id_list_filter(item)
            for item in self.filters
        ):
            raise UnsupportedFilterShapeError(
                "Usage sorting supports only date, usage, input/output and "
                "trace id filters"
            )
        # Reuse strict list-window semantics, including half-open exclusions and
        # microsecond equality. The general span compiler uses inclusive BETWEEN
        # and must not reinterpret these time leaves. Freeze defaults across the
        # page and count queries on this builder.
        if not hasattr(self, "_usage_window"):
            self._usage_window = self.analyze_bounded_datetime_filters(self.filters)
        window = self._usage_window
        if not hasattr(self, "_usage_span_bounds"):
            lower = max(_naive_utc(window.start), _SPAN_BOUND_MIN + TRACE_LOOKBACK)
            upper = min(
                _naive_utc(window.end),
                _SPAN_BOUND_MAX - TRACE_LOOKBACK - timedelta(hours=1),
            )
            self._usage_span_bounds = (
                _unix_microseconds(floor_hour(lower) - TRACE_LOOKBACK),
                _unix_microseconds(ceil_hour(upper) + TRACE_LOOKBACK),
            )
        span_floor_us, span_ceil_us = self._usage_span_bounds
        params = {
            **self.params,
            "usage_start_us": _unix_microseconds(window.start),
            "usage_end_us": _unix_microseconds(window.end),
            "usage_span_floor_us": span_floor_us,
            "usage_span_ceil_us": span_ceil_us,
        }
        compiler = ClickHouseFilterBuilderV2(
            table=self.TABLE, query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
        )
        predicate, filter_params = compiler.translate(
            [item for item in self.filters if usage_column(item)]
        )
        params.update(filter_params)
        exclusion, exclusion_params = self.bounded_datetime_exclusion_sql(self.filters)
        params.update(exclusion_params)
        time_condition = """start_time >= fromUnixTimestamp64Micro(%(usage_start_us)s)
            AND start_time < fromUnixTimestamp64Micro(%(usage_end_us)s)"""
        sim_select = ""
        sim_having = ""
        if self.simulation_filter in (
            SIMULATION_FILTER_EXCLUDE,
            SIMULATION_FILTER_ONLY,
        ):
            sim_select = (
                f",\n                        toUInt8({marked_row_sql(map_column='attrs_string')}) "
                "AS is_sim_marked"
            )
            sim_having = (
                " AND countIf(live.is_sim_marked = 1) = 0"
                if self.simulation_filter == SIMULATION_FILTER_EXCLUDE
                else " AND countIf(live.is_sim_marked = 1) > 0"
            )
        # Input/output leaves match a trace when any of its live spans
        # matches, as on the unsorted list. They are compiled per span with
        # the project scope bound.
        content_select = ""
        content_having = ""
        content_filters = [item for item in self.filters if content_filter(item)]
        if content_filters:
            content_compiler = ClickHouseFilterBuilderV2(
                table=self.TABLE,
                query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN,
                project_id=self.project_id,
            )
            content_predicate, content_params = content_compiler.translate(
                content_filters
            )
            if content_predicate:
                content_predicate, content_params = _prefix_params(
                    content_predicate, content_params, "content_"
                )
                params.update(content_params)
                content_select = (
                    f",\n                        toUInt8({content_predicate}) "
                    "AS is_content_match"
                )
                content_having = " AND countIf(live.is_content_match = 1) > 0"
        # Server-appended id lists (bookmarks, trace-unit topics) narrow the
        # spans read; the shared compiler owns IN/NOT IN and empty-list rules.
        id_condition = ""
        id_filters = [item for item in self.filters if trace_id_list_filter(item)]
        if id_filters:
            id_predicate, id_params = ClickHouseFilterBuilderV2(
                table=self.TABLE,
                query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN,
                project_id=self.project_id,
            ).translate(id_filters)
            if id_predicate:
                id_predicate, id_params = _prefix_params(
                    id_predicate, id_params, "ids_"
                )
                params.update(id_params)
                id_condition = f"\n                        AND ({id_predicate})"
        root_condition = f"""(parent_span_id IS NULL OR parent_span_id = '')
            AND {time_condition} AND ({exclusion or "1 = 1"})"""
        fields = [
            "id",
            "start_time",
            "observation_type",
            "service_name",
            "_version",
            "trace_name",
            "name",
            "status",
            "end_time",
            "latency_ms",
            "model",
            "provider",
            "trace_session_id",
        ]
        root_fields = ", ".join(f"live.{field}" for field in fields)
        # SELECT * omits MATERIALIZED columns such as deployed trace_name.
        source_columns = ", ".join(
            dict.fromkeys(
                ["project_id", "trace_id", "parent_span_id", *fields, *USAGE_COLUMNS]
            )
        )
        usage_agg = usage_aggregate_sql(
            prefix="live.",
            coverage="live.usage_coverage",
            materialized=True,
        )
        usage_coverage = usage_coverage_sql(attrs="attrs_string", include_summary=True)
        source = f"""
            SELECT project_id, trace_id,
                root.1 AS root_span_id, root.2 AS start_time,
                root.3 AS observation_type, root.3 AS _root_observation_type,
                root.4 AS _root_service_name, toStartOfHour(root.2) AS _root_start_hour,
                root.5 AS _root_version, root.6 AS trace_name, root.7 AS span_name,
                root.8 AS status, root.9 AS end_time, root.10 AS latency_ms,
                root.11 AS model, root.12 AS provider, root.13 AS trace_session_id,
                usage_cost AS cost, usage_total_tokens AS total_tokens,
                usage_prompt_tokens AS prompt_tokens, usage_completion_tokens AS completion_tokens
            FROM (
                SELECT project_id, trace_id, root,
                    usage_metrics.2 AS usage_cost,
                    usage_metrics.3 AS usage_total_tokens,
                    usage_metrics.4 AS usage_prompt_tokens,
                    usage_metrics.5 AS usage_completion_tokens
                FROM (
                    SELECT project_id, trace_id,
                        argMaxIf(tuple({root_fields}),
                            tuple(live.start_time, live.id, live.observation_type, live.service_name),
                            {root_condition}) AS root,
                        {usage_agg}
                    FROM (
                        SELECT {source_columns},
                            {usage_coverage} AS usage_coverage{sim_select}{content_select}
                        FROM spans FINAL
                        PREWHERE {self.project_filter_sql()}{id_condition}
                            AND start_time >= fromUnixTimestamp64Micro(%(usage_span_floor_us)s)
                            AND start_time < fromUnixTimestamp64Micro(%(usage_span_ceil_us)s)
                            AND trace_id IN (
                                SELECT trace_id FROM spans
                                PREWHERE {self.project_filter_sql()}
                                    AND {time_condition}
                                WHERE parent_span_id IS NULL OR parent_span_id = ''
                            )
                        WHERE is_deleted = 0
                    ) AS live
                    GROUP BY project_id, trace_id
                    HAVING countIf({root_condition}) > 0{sim_having}{content_having}
                ) AS trace_usage
                ARRAY JOIN trace_usage_metrics AS usage_metrics
            ) AS usage_roots
            WHERE {predicate or "1 = 1"}
        """
        if count_only:
            return f"SELECT count() AS total FROM ({source})", params
        order = compiler.translate_sort(
            sort_params, field_map={column: column for column in USAGE_COLUMNS}
        )
        params["limit"] = self.page_size
        params["offset"] = self.page_number * self.page_size
        total_col = ", count() OVER () AS _total_rows" if include_total else ""
        return (
            f"""SELECT *{total_col} FROM ({source})
            {order}, start_time DESC, trace_id DESC, project_id DESC
            LIMIT %(limit)s OFFSET %(offset)s""",
            params,
        )

    def _partition_trace_filter_plans(self, filters):
        usage_filters = [item for item in filters if usage_column(item)]
        other_filters = [item for item in filters if not usage_column(item)]
        plans, residual = super()._partition_trace_filter_plans(other_filters)
        # Validate operators/types with the existing compiler before converting
        # these leaves into residuals. Their raw-root seed must never run.
        super()._partition_trace_filter_plans(usage_filters)
        return plans, [*residual, *usage_filters]
