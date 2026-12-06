"""Direct-write CH25 user time-series builders with exact latest-row replay."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from tracer.services.clickhouse.query_builders.base import (
    BaseQueryBuilder,
    _unix_microseconds,
    filtered_window_statement,
)
from tracer.services.clickhouse.query_builders.graph_monetary_usage import (
    graph_monetary_rows_sql,
)
from tracer.services.clickhouse.query_builders.time_series import (
    graph_cost_coverage_series,
    graph_cost_flags_sql,
)
from tracer.services.clickhouse.query_builders.user_time_series import (
    UserTimeSeriesQueryBuilder,
)
from tracer.services.clickhouse.trace_name_sql import (
    exact_trace_name_root_bounds_in_sql,
    scope_trace_name_roots,
)
from tracer.services.clickhouse.v2.id_remap_sql import (
    bounded_survivor_map_subquery,
    resolved_id_expr,
    survivor_map_subquery,
)
from tracer.services.clickhouse.v2.query_builders._rewrite import V2RewriteMixin
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)

# MATERIALIZED ``spans`` columns a compiled filter can reference. ``SELECT *``
# omits MATERIALIZED columns, so a predicate on one over the latest-row
# snapshot fails with an unknown identifier (code 47); the snapshot names each
# of them after the star instead. That works whatever
# ``asterisk_include_materialized_columns`` says (and on a read-only profile
# that drops query settings): with it on, ClickHouse does not duplicate the
# column. Only ``trace_name`` is emitted by the filter compilers today; every
# other MATERIALIZED column is left out, since one that was ``ALTER``-added is
# computed on read for older parts from its source (``lengthUTF8(input)`` for
# ``input_length``), and nothing proves ``physical.*`` prunes an unreferenced
# one. ``test_graph_snapshot_materialized_columns`` lists every MATERIALIZED
# column in the DDL and fails when a compiler starts emitting one missing here.
SPANS_FILTERABLE_MATERIALIZED_COLUMNS: tuple[str, ...] = ("trace_name",)


def latest_physical_span_rows_sql(
    *,
    table: str = "spans",
    project_predicate: str,
    start_hour: str,
    end_hour: str,
    mutable_columns: tuple[str, ...],
) -> str:
    """Fence trusted mutable output columns after full physical FINAL winners.

    A ``spans`` snapshot names the MATERIALIZED columns a filter can reference
    (``SPANS_FILTERABLE_MATERIALIZED_COLUMNS``) after ``*``, which omits them.
    """
    materialized = SPANS_FILTERABLE_MATERIALIZED_COLUMNS if table == "spans" else ()
    named = "".join(f", {column}" for column in materialized)
    columns = ", ".join(mutable_columns)
    values = ", ".join(f"physical.{column}" for column in mutable_columns)
    projection = ",\n            ".join(
        f"latest_membership.{index} AS {column}"
        for index, column in enumerate(mutable_columns, 1)
    )
    return f"""
        SELECT physical.* EXCEPT ({columns}), {projection}
        FROM (
            SELECT *{named} FROM {table} FINAL
            PREWHERE {project_predicate}
              AND toStartOfHour(start_time) >= {start_hour}
              AND toStartOfHour(start_time) < {end_hour}
        ) AS physical
        ARRAY JOIN [tuple({values})] AS latest_membership
    """


# Every column the aggregate user graph reads off a replayed span. The
# statement below reduces each ReplacingMergeTree identity to its winning
# version, so the reducer has to name what it keeps: ``SELECT *`` cannot be
# argMax-ed. Anything absent here is simply never read, which is the point —
# the previous snapshot handed the whole row to the optimizer and hoped.
USER_GRAPH_SPAN_COLUMNS: tuple[str, ...] = (
    "start_time",
    "is_deleted",
    "end_user_id",
    "latency_ms",
    "total_tokens",
    "cost",
    "prompt_tokens",
    "completion_tokens",
    "status",
    "parent_span_id",
    "name",
)
_LATEST_STATE = "latest_state"


def _latest_spans_argmax_cte(
    *,
    table: str,
    project_predicate: str,
    cte_name: str = "latest_spans",
    member_predicates: tuple[str, ...] = (),
) -> str:
    """Reduce each physical span identity to its winning version in one pass.

    ``argMax(tuple(...), _version)`` over the deployed replacement key
    ``(project_id, observation_type, service_name, toStartOfHour(start_time),
    trace_id, id)`` is the same latest-state contract the exact session/trace
    readers already use. One tuple keeps a version that nulls a Nullable column
    from losing to an older non-null one, which per-column ``argMax`` would do.

    The scan is bounded by complete identity hours because the replacement key
    holds ``toStartOfHour(start_time)``, not the exact timestamp: a correction
    or tombstone outside the requested interval can still replace an older row
    inside it within the same hour. Mutable state therefore reaches ``HAVING``,
    after the replay, never ``PREWHERE``. Because the GROUP BY is the table's
    sorting key, ClickHouse retires each identity as the key advances instead
    of merging parts, so no ``FINAL`` (and no fence around it) is needed.

    ``member_predicates`` are trusted compiled attribute leaves. Evaluating
    them inside the tuple keeps them on the winning version while leaving the
    projection closed, so an attribute filter never widens it to ``SELECT *``.
    """

    projected = (*USER_GRAPH_SPAN_COLUMNS, graph_cost_flags_sql(), *member_predicates)
    aliases = [
        *USER_GRAPH_SPAN_COLUMNS,
        "graph_cost_flags",
        *(f"user_member_match_{index}" for index in range(len(member_predicates))),
    ]
    reduced = ",\n            ".join(
        f"{_LATEST_STATE}.{position} AS {alias}"
        for position, alias in enumerate(aliases, 1)
    )
    deleted_position = USER_GRAPH_SPAN_COLUMNS.index("is_deleted") + 1
    start_position = USER_GRAPH_SPAN_COLUMNS.index("start_time") + 1
    return f"""
    {cte_name} AS (
        SELECT
            project_id,
            observation_type,
            trace_id,
            id,
            {reduced}
        FROM (
            SELECT
                project_id,
                observation_type,
                service_name,
                trace_id,
                id,
                argMax(tuple({", ".join(projected)}), _version) AS {_LATEST_STATE}
            FROM {table}
            PREWHERE {project_predicate}
              AND toStartOfHour(start_time) >= %(user_snapshot_scan_start)s
              AND toStartOfHour(start_time) < %(user_snapshot_scan_end)s
            GROUP BY
                project_id,
                observation_type,
                service_name,
                toStartOfHour(start_time),
                trace_id,
                id
            HAVING {_LATEST_STATE}.{deleted_position} = 0
               AND {_LATEST_STATE}.{start_position} >=
                   fromUnixTimestamp64Micro(%(user_snapshot_start_us)s, 'UTC')
               AND {_LATEST_STATE}.{start_position} <
                   fromUnixTimestamp64Micro(%(user_snapshot_end_us)s, 'UTC')
        ) AS replayed_spans
    )
    """


def _entity_safe_latest_spans_ctes(*, snapshot_cte: str) -> str:
    """Hydrate complete traces whose earliest span belongs to this partition."""

    return f"""
    {snapshot_cte},
    candidate_trace_ids AS (
        SELECT trace_id
        FROM snapshot_spans
        GROUP BY trace_id
        HAVING min(start_time) >=
                   fromUnixTimestamp64Micro(%(user_partition_start_us)s, 'UTC')
           AND min(start_time) <
                   fromUnixTimestamp64Micro(%(user_partition_end_us)s, 'UTC')
    ),
    latest_spans AS (
        SELECT *
        FROM snapshot_spans
        WHERE trace_id IN (SELECT trace_id FROM candidate_trace_ids)
    )
    """


def _full_snapshot_latest_spans_cte(
    *, table: str, project_predicate: str, cte_name: str = "latest_spans"
) -> str:
    """Read a whole output snapshot without recursive trace partitioning.

    FINAL preserves the deployed replacement key, including observation type,
    service and start-time hour. Read complete boundary hours before applying
    precise timestamps: a correction/tombstone outside the requested interval
    can still replace an older row inside it within the same identity hour.
    """
    return f"""
    {cte_name} AS (
        SELECT *
        FROM ({
        latest_physical_span_rows_sql(
            table=table,
            project_predicate=project_predicate,
            start_hour="%(user_snapshot_scan_start)s",
            end_hour="%(user_snapshot_scan_end)s",
            mutable_columns=(
                "start_time",
                "is_deleted",
                "end_user_id",
                "trace_session_id",
            ),
        )
    }) AS snapshot_spans
        WHERE snapshot_spans.is_deleted = 0
          AND snapshot_spans.start_time >=
              fromUnixTimestamp64Micro(%(user_snapshot_start_us)s, 'UTC')
          AND snapshot_spans.start_time <
              fromUnixTimestamp64Micro(%(user_snapshot_end_us)s, 'UTC')
    )
    """


def _touched_survivor_map_subquery(
    *,
    remap_table: str,
    candidate_cte: str,
    candidate_column: str,
) -> str:
    """Resolve only remap groups touched by a request-bounded candidate CTE."""

    touched_predicate = f"""old_id IN (
                    SELECT {candidate_column} FROM {candidate_cte}
                )
                   OR new_id IN (
                    SELECT {candidate_column} FROM {candidate_cte}
                )"""
    return f"""
        SELECT
            any_id,
            argMin(survivor_id, toString(survivor_id)) AS survivor_id
        FROM (
            SELECT
                arrayJoin(
                    arrayDistinct(arrayConcat(groupArray(old_id), [new_id]))
                ) AS any_id,
                argMin(old_id, toString(old_id)) AS survivor_id
            FROM {remap_table} FINAL
            WHERE new_id IN (
                SELECT DISTINCT new_id
                FROM {remap_table} FINAL
                WHERE {touched_predicate}
            )
            GROUP BY new_id
        )
        GROUP BY any_id
    """


@dataclass(frozen=True)
class UserGraphMembershipPlan:
    """Trusted compiled entity flags, not request-supplied SQL.

    The shared Users compiler owns typed predicates and positive/negative/null
    semantics. Adapt only its exact countIf existence contract, failing closed
    if that contract changes; never reinterpret a leaf in this builder.
    """

    predicates: tuple[str, ...]
    require_match: tuple[bool, ...]

    def __post_init__(self) -> None:
        if (
            not self.predicates
            or len(self.predicates) != len(self.require_match)
            or not all(
                isinstance(value, str) and value.strip() for value in self.predicates
            )
            or not all(isinstance(value, bool) for value in self.require_match)
        ):
            raise ValueError("invalid fused user membership flags")

    @classmethod
    def from_compiled(
        cls, row_predicates: tuple[str, ...], having: str
    ) -> UserGraphMembershipPlan:
        clauses = having.split(" AND ")
        if not row_predicates or len(clauses) != len(row_predicates):
            raise ValueError("unsupported fused user membership contract")
        predicates: list[str] = []
        require_match: list[bool] = []
        for index, (row, clause) in enumerate(
            zip(row_predicates, clauses, strict=True)
        ):
            alias = f"user_member_match_{index}"
            suffix = f" AS {alias}"
            if not row.endswith(suffix) or clause not in {
                f"countIf({alias}) > 0",
                f"countIf({alias}) = 0",
            }:
                raise ValueError("unsupported fused user membership contract")
            predicates.append(row.removesuffix(suffix))
            require_match.append(clause == f"countIf({alias}) > 0")
        return cls(tuple(predicates), tuple(require_match))


class UserTimeSeriesQueryBuilderV2(V2RewriteMixin, UserTimeSeriesQueryBuilder):
    """Aggregate user graphs from each direct-write span's latest live row."""

    _FILTER_BUILDER_CLS = ClickHouseFilterBuilderV2
    END_USER_REMAP_TABLE = "end_user_id_remap"

    def __init__(
        self,
        *args: Any,
        user_membership_sql: str | None = None,
        user_membership_params: dict[str, Any] | None = None,
        user_membership_plan: UserGraphMembershipPlan | None = None,
        exact_snapshot_start: datetime | None = None,
        exact_snapshot_end: datetime | None = None,
        **kwargs: Any,
    ) -> None:
        self.user_membership_sql = user_membership_sql
        self.user_membership_params = dict(user_membership_params or {})
        self.user_membership_plan = user_membership_plan
        if (exact_snapshot_start is None) != (exact_snapshot_end is None):
            raise ValueError("both exact snapshot bounds are required")
        self.exact_snapshot_start = exact_snapshot_start
        self.exact_snapshot_end = exact_snapshot_end
        super().__init__(*args, **kwargs)

    def build(self) -> tuple[str, dict[str, Any]]:
        self.start_date, self.end_date = self.parse_time_range(self.filters)
        self.params["start_date"] = self.start_date
        self.params["end_date"] = self.end_date
        if (
            self.exact_snapshot_start is not None
            and self.exact_snapshot_end is not None
        ):
            self.params["snapshot_start_date"] = self.exact_snapshot_start
            self.params["snapshot_end_date"] = self.exact_snapshot_end

        full_snapshot = (
            self.exact_snapshot_start is not None
            and self.start_date == self.exact_snapshot_start
            and self.end_date == self.exact_snapshot_end
        )
        if self.user_membership_plan is not None and (
            not full_snapshot or not self.user_membership_sql
        ):
            raise ValueError(
                "fused user membership requires full snapshot and user domain"
            )

        if self.user_membership_sql:
            # User-list fields (num_traces, num_sessions, total_cost, etc.) are
            # full-window entity aggregates. They must be compiled once by the
            # shared exact user selector, never reinterpreted here as raw span
            # columns/attributes. The selector returns canonical remap-resolved
            # user IDs and this query only reduces contributions from them.
            self.params.update(self.user_membership_params)
            where_clause = (
                f"{resolved_id_expr('rs.end_user_id')} IN ({self.user_membership_sql})"
            )
            if self.user_membership_plan is not None:
                # In fused mode the IN relation is only the curated live-user
                # domain. Attribute flags must not prune metric contributions.
                where_clause += (
                    f" AND {resolved_id_expr('rs.end_user_id')} != "
                    "toUUID('00000000-0000-0000-0000-000000000000')"
                )
        else:
            # Compile every outer and relational filter against the replayed
            # CTE. In particular, trace-membership subqueries now read
            # latest_spans too, so an older matching physical version cannot
            # revive a corrected or tombstoned span.
            filter_builder = self._FILTER_BUILDER_CLS(
                table="latest_spans",
                project_id=self.project_id,
                span_date_scope=True,
                strict_trace_project_correlation=True,
            )
            extra_where, extra_params = filter_builder.translate(self.filters)
            self.params.update(extra_params)
            where_clause = extra_where if extra_where else "1 = 1"
        bucket_fn = self.time_bucket_expr(self.interval)

        snapshot_start = self.exact_snapshot_start or self.start_date
        snapshot_end = self.exact_snapshot_end or self.end_date
        scan_start = snapshot_start.replace(minute=0, second=0, microsecond=0)
        scan_end = snapshot_end.replace(minute=0, second=0, microsecond=0)
        if scan_end < snapshot_end:
            scan_end += timedelta(hours=1)
        self.params.update(
            user_snapshot_scan_start=scan_start,
            user_snapshot_scan_end=scan_end,
            user_snapshot_start_us=_unix_microseconds(snapshot_start),
            user_snapshot_end_us=_unix_microseconds(snapshot_end),
        )
        member_predicates = (
            self.user_membership_plan.predicates
            if self.user_membership_plan is not None
            else ()
        )

        # The reduction can only name what it keeps, so it is used exactly
        # where this builder owns every column read off the population: a
        # membership relation compiled against the curated user dimension.
        # A caller-compiled filter, or a membership relation that re-reads the
        # population itself (the whole user-aggregate source, which needs
        # end_time/observation_type/attributes), reads columns this projection
        # does not carry, so those keep the whole-row snapshot. Fail closed on
        # the substring: an unrecognised relation never narrows the read.
        closed_projection = bool(self.user_membership_sql) and (
            "latest_spans" not in self.user_membership_sql
        )

        def snapshot_cte(cte_name: str) -> str:
            if closed_projection:
                return _latest_spans_argmax_cte(
                    table=self.TABLE,
                    project_predicate=self.project_filter_sql(),
                    cte_name=cte_name,
                    member_predicates=member_predicates,
                )
            return _full_snapshot_latest_spans_cte(
                table=self.TABLE,
                project_predicate=self.project_filter_sql(),
                cte_name=cte_name,
            )

        if full_snapshot or self.exact_snapshot_start is None:
            latest_spans_cte = snapshot_cte("latest_spans")
        else:
            self.params.update(
                user_partition_start_us=_unix_microseconds(self.start_date),
                user_partition_end_us=_unix_microseconds(self.end_date),
            )
            latest_spans_cte = _entity_safe_latest_spans_ctes(
                snapshot_cte=snapshot_cte("snapshot_spans"),
            )
        # The whole remap table is two parts / tens of granules. Deriving the
        # map from it costs one small window pass; deriving it from the spans
        # population cost two extra replays of the entire window, because the
        # candidate CTE inlined ``latest_spans`` once per reference.
        eu_map = survivor_map_subquery(self.END_USER_REMAP_TABLE)
        resolved_eu = resolved_id_expr("rs.end_user_id")

        cost_flags = (
            "rs.graph_cost_flags"
            if closed_projection
            else graph_cost_flags_sql(prefix="rs.")
        )
        trace_flags = ""
        bucket_flags = ""
        if self.user_membership_plan is not None:
            # On the reduced population the flag was already evaluated on the
            # winning version and projected; otherwise it is still a raw row
            # predicate over the whole-row snapshot.
            trace_flags = "".join(
                ",\n                    countIf("
                + f"rs.user_member_match_{index}"
                + f") AS user_member_trace_{index}"
                for index, predicate in enumerate(self.user_membership_plan.predicates)
            )
            bucket_flags = "".join(
                f",\n                sum(user_member_trace_{index}) AS user_member_bucket_{index}"
                for index in range(len(self.user_membership_plan.predicates))
            )

        member_columns = tuple(
            f"user_member_match_{index}" for index in range(len(member_predicates))
        )
        member_projection = "".join(
            f", {f'rs.{column}' if closed_projection else predicate} AS {column}"
            for column, predicate in zip(member_columns, member_predicates, strict=True)
        )
        monetary_rows = graph_monetary_rows_sql(
            source=f"""(
                SELECT rs.project_id, rs.trace_id, rs.id, rs.parent_span_id,
                    rs.name, rs.observation_type, rs.start_time,
                    {resolved_eu} AS end_user_id,
                    rs.latency_ms, rs.total_tokens, rs.cost,
                    rs.prompt_tokens, rs.completion_tokens, rs.status,
                    {cost_flags} AS graph_cost_flags,
                    toUInt8(ifNull(({where_clause}), 0)) AS graph_output_match
                    {member_projection}
                FROM latest_spans AS rs
                LEFT JOIN eu_survivor_map AS id_remap
                    ON rs.end_user_id = id_remap.any_id
            ) AS graph_user_population""",
            columns=(
                "id",
                "parent_span_id",
                "name",
                "observation_type",
                "start_time",
                "end_user_id",
                "latency_ms",
                "total_tokens",
                "cost",
                "prompt_tokens",
                "completion_tokens",
                "status",
                "graph_cost_flags",
                "graph_output_match",
                *member_columns,
            ),
        )

        # Latency is the pooled mean of every live span of the bucket's user
        # traces: each level carries a latency sum and a count, and only the
        # bucket divides. No level averages another level's means, so a user
        # with many spans weighs by its spans, not as one vote.
        user_bucket_rows = f"""
            SELECT
                {bucket_fn}(min_start) AS time_bucket,
                end_user_id,
                sum(span_latency_sum) AS user_latency_sum,
                sum(span_latency_count) AS user_latency_count,
                sum(span_total_tokens) AS user_total_tokens,
                sum(span_total_cost) AS user_total_cost,
                sum(span_cost_known_subtotal) AS user_cost_known_subtotal,
                sum(span_known_cost_fact_count) AS user_known_cost_fact_count,
                sum(span_unknown_cost_fact_count) AS user_unknown_cost_fact_count,
                sum(span_prompt_tokens) AS user_prompt_tokens,
                sum(span_completion_tokens) AS user_completion_tokens,
                max(span_has_error) AS user_has_error,
                count() AS user_traces{bucket_flags}
            FROM (
                SELECT
                    rs.end_user_id AS end_user_id,
                    rs.trace_id AS trace_id,
                    min(rs.start_time) AS min_start,
                    sum(rs.latency_ms) AS span_latency_sum,
                    count(rs.latency_ms) AS span_latency_count,
                    sum(rs.total_tokens) AS span_total_tokens,
                    sum(rs.cost) AS span_total_cost,
                    sumIf(rs.cost, rs.graph_cost_flags.1) AS span_cost_known_subtotal,
                    countIf(rs.graph_cost_flags.1) AS span_known_cost_fact_count,
                    countIf(rs.graph_cost_flags.2) AS span_unknown_cost_fact_count,
                    sum(rs.prompt_tokens) AS span_prompt_tokens,
                    sum(rs.completion_tokens) AS span_completion_tokens,
                    max(if(rs.status = 'ERROR', 1, 0)) AS span_has_error{trace_flags}
                FROM graph_monetary_spans AS rs
                WHERE rs.end_user_id IS NOT NULL
                  AND rs.graph_output_match
                GROUP BY end_user_id, trace_id
            )
            GROUP BY time_bucket, end_user_id
        """
        if self.user_membership_plan is not None:
            window_flags = ",\n                    ".join(
                f"sum(user_member_bucket_{index}) OVER (PARTITION BY end_user_id) "
                f"AS user_member_window_{index}"
                for index in range(len(self.user_membership_plan.predicates))
            )
            window_membership = " AND ".join(
                f"user_member_window_{index} {'> 0' if required else '= 0'}"
                for index, required in enumerate(
                    self.user_membership_plan.require_match
                )
            )
            # Window over every bucket of the canonical user, not over each
            # bucket separately or a running prefix. All metric reductions
            # above remain byte-for-byte the same expressions as the old path.
            user_bucket_rows = f"""
                SELECT *
                FROM (
                    SELECT user_bucket_rows.*,
                        {window_flags}
                    FROM ({user_bucket_rows}) AS user_bucket_rows
                ) AS user_window_rows
                WHERE {window_membership}
            """

        query = f"""
        WITH
        {latest_spans_cte},
        eu_survivor_map AS ({eu_map}),
        graph_monetary_spans AS ({monetary_rows})
        SELECT
            time_bucket,
            sum(user_latency_sum) / greatest(sum(user_latency_count), 1) AS avg_latency,
            sum(user_total_tokens) AS total_tokens,
            avg(user_total_cost) AS avg_cost,
            count() AS traffic_count,
            sum(user_prompt_tokens) AS prompt_tokens,
            sum(user_completion_tokens) AS completion_tokens,
            countIf(user_has_error = 1) * 100.0
                / greatest(count(), 1) AS error_rate,
            uniqExact(end_user_id) AS active_users,
            sum(user_total_cost) AS total_cost_sum,
            avg(user_total_cost) AS avg_cost_per_user,
            avg(user_traces) AS avg_traces_per_user,
            sum(user_total_tokens) AS total_tokens_sum,
            sum(user_cost_known_subtotal) AS cost_known_subtotal,
            sum(user_known_cost_fact_count) AS known_cost_fact_count,
            sum(user_unknown_cost_fact_count) AS unknown_cost_fact_count
        FROM ({user_bucket_rows})
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        # A trace_name lookup in the user membership cuts its roots at the
        # request's exact bounds, as the outer snapshot cuts the spans.
        query = exact_trace_name_root_bounds_in_sql(query, self.params)
        return query, self.params

    def format_result(
        self, rows: list, columns: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        # The inherited formatter expects dict rows for its user-specific keys.
        rows = [
            row if isinstance(row, dict) else dict(zip(columns, row, strict=True))
            for row in rows
        ]
        formatted = super().format_result(rows, columns)
        assert self.start_date is not None and self.end_date is not None
        coverage = graph_cost_coverage_series(
            builder=self,
            rows=rows,
            columns=columns,
            interval=self.interval,
            start_date=self.start_date,
            end_date=self.end_date,
        )
        if coverage:
            for metric in ("cost", "total_cost", "avg_cost_per_user"):
                for point, companion in zip(formatted[metric], coverage, strict=True):
                    point["cost_coverage"] = {
                        key: value
                        for key, value in companion.items()
                        if key != "timestamp"
                    }
        return formatted


class UserDetailTimeSeriesQueryBuilderV2(V2RewriteMixin, BaseQueryBuilder):
    """Build one curated user's exact direct-write usage graph."""

    TABLE = "spans"
    END_USERS_TABLE = "end_users"
    END_USER_REMAP_TABLE = "end_user_id_remap"
    TRACE_SESSION_REMAP_TABLE = "trace_session_id_remap"
    _FILTER_BUILDER_CLS = ClickHouseFilterBuilderV2

    def __init__(
        self,
        *,
        project_id: str,
        organization_id: str,
        end_user_id: str,
        filters: list[dict] | None = None,
        interval: str = "day",
    ) -> None:
        super().__init__(project_id)
        self.organization_id = organization_id
        self.end_user_id = end_user_id
        self.filters = filters or []
        self.interval = interval
        self.start_date: datetime | None = None
        self.end_date: datetime | None = None

    def build(self) -> tuple[str, dict[str, Any]]:
        self.start_date, self.end_date = self.parse_time_range(self.filters)
        self.params.update(
            {
                "org_id": self.organization_id,
                "end_user_id": self.end_user_id,
                "target_end_user_ids": (self.end_user_id,),
                "start_date": self.start_date,
                "end_date": self.end_date,
            }
        )
        bucket_fn = self.time_bucket_expr(self.interval)

        filter_builder = self._FILTER_BUILDER_CLS(
            table="latest_spans",
            project_id=self.project_id,
            query_mode=self._FILTER_BUILDER_CLS.QUERY_MODE_SPAN,
            span_date_scope=True,
        )
        extra_where, extra_params = filter_builder.translate(self.filters)
        self.params.update(extra_params)
        where_clause = extra_where or "1 = 1"
        if any(self.is_datetime_complement_filter(item) for item in self.filters):
            # Exclude outputs, not evidence: a child inside an excluded interval
            # can still prove its parent's usage was a repeated summary.
            exclusion, exclusion_params = self.bounded_datetime_exclusion_sql(
                self.filters, param_prefix="user_detail_time_exclusion"
            )
            self.params.update(exclusion_params)
            if exclusion:
                where_clause = f"({where_clause}) AND ({exclusion})"

        eu_map = bounded_survivor_map_subquery(
            self.END_USER_REMAP_TABLE,
            candidate_param="target_end_user_ids",
        )
        ts_map = _touched_survivor_map_subquery(
            remap_table=self.TRACE_SESSION_REMAP_TABLE,
            candidate_cte="candidate_trace_session_ids",
            candidate_column="trace_session_id",
        )
        eu_resolved = resolved_id_expr("rs.end_user_id", "eu_remap")
        ts_resolved = resolved_id_expr("rs.trace_session_id", "ts_remap")
        target_eu_resolved = resolved_id_expr("eu.end_user_id", "target_eu_remap")

        # Target-user discovery seeds traces, not contributions. Replay every
        # version in their identity hours, including other children needed for
        # summary proof; apply mutable user selection after monetary projection.
        # Service/type siblings remain distinct.
        latest_rows = latest_physical_span_rows_sql(
            table=self.TABLE,
            project_predicate=f"""{self.project_filter_sql()}
                AND (project_id, trace_id) IN (
                    SELECT project_id, trace_id FROM candidate_user_trace_ids
                )""",
            start_hour="toStartOfHour(toDateTime64(%(start_date)s, 6, 'UTC'))",
            end_hour="toDateTime64(%(end_date)s, 6, 'UTC')",
            mutable_columns=(
                "start_time",
                "is_deleted",
                "end_user_id",
                "trace_session_id",
            ),
        )

        monetary_rows = graph_monetary_rows_sql(
            source=f"""(
                SELECT rs.project_id, rs.trace_id, rs.id, rs.parent_span_id,
                    rs.name, rs.observation_type, rs.start_time,
                    {eu_resolved} AS end_user_id,
                    {ts_resolved} AS trace_session_id,
                    rs.cost, rs.total_tokens, rs.prompt_tokens, rs.completion_tokens,
                    {graph_cost_flags_sql(prefix="rs.")} AS graph_cost_flags,
                    toUInt8(ifNull(({where_clause}), 0)) AS graph_output_match
                FROM latest_spans AS rs
                LEFT JOIN eu_survivor_map AS eu_remap
                    ON rs.end_user_id = eu_remap.any_id
                LEFT JOIN ts_survivor_map AS ts_remap
                    ON rs.trace_session_id = ts_remap.any_id
            ) AS graph_user_detail_population""",
            columns=(
                "id",
                "parent_span_id",
                "name",
                "observation_type",
                "start_time",
                "end_user_id",
                "trace_session_id",
                "cost",
                "total_tokens",
                "prompt_tokens",
                "completion_tokens",
                "graph_cost_flags",
                "graph_output_match",
            ),
        )
        query = f"""
        WITH
        eu_survivor_map AS ({eu_map}),
        target_end_user AS (
            SELECT {target_eu_resolved} AS end_user_id
            FROM (
                SELECT *
                FROM {self.END_USERS_TABLE} FINAL
                PREWHERE project_id = toUUID(%(project_id)s)
                  AND end_user_id = toUUID(%(end_user_id)s)
                WHERE organization_id = toUUID(%(org_id)s)
                  AND is_deleted = 0
            ) AS eu
            LEFT JOIN eu_survivor_map AS target_eu_remap
                ON eu.end_user_id = target_eu_remap.any_id
        ),
        expanded_target_end_user_ids AS (
            SELECT any_id AS end_user_id
            FROM eu_survivor_map
            WHERE survivor_id IN (SELECT end_user_id FROM target_end_user)
            UNION DISTINCT
            SELECT end_user_id FROM target_end_user
        ),
        candidate_user_trace_ids AS (
            SELECT DISTINCT project_id, trace_id
            FROM {self.TABLE}
            PREWHERE {self.project_filter_sql()}
              AND toDate(start_time) BETWEEN
                  toDate(%(start_date)s) AND toDate(%(end_date)s)
              AND start_time >= %(start_date)s
              AND start_time < %(end_date)s
              AND end_user_id IN (
                  SELECT end_user_id FROM expanded_target_end_user_ids
              )
        ),
        latest_spans AS (
            SELECT *
            FROM ({latest_rows})
            WHERE is_deleted = 0
              AND start_time >= %(start_date)s
              AND start_time < %(end_date)s
        ),
        candidate_trace_session_ids AS (
            SELECT DISTINCT trace_session_id
            FROM latest_spans
            WHERE isNotNull(trace_session_id)
              AND trace_session_id !=
                  toUUID('00000000-0000-0000-0000-000000000000')
        ),
        ts_survivor_map AS ({ts_map}),
        graph_monetary_spans AS ({monetary_rows})
        SELECT
            {bucket_fn}(start_time) AS time_bucket,
            uniqExactIf(
                toString(trace_session_id),
                isNotNull(trace_session_id)
                AND trace_session_id != toUUID('00000000-0000-0000-0000-000000000000')
            ) AS session_count,
            uniqExact(trace_id) AS trace_count,
            sum(ifNull(graph_money.cost, 0)) AS cost,
            sumIf(graph_money.cost, graph_money.graph_cost_flags.1) AS cost_known_subtotal,
            countIf(graph_cost_flags.1) AS known_cost_fact_count,
            countIf(graph_cost_flags.2) AS unknown_cost_fact_count,
            sum(ifNull(prompt_tokens, 0)) AS input_tokens,
            sum(ifNull(completion_tokens, 0)) AS output_tokens
        FROM graph_monetary_spans AS graph_money
        WHERE end_user_id IN (SELECT end_user_id FROM target_end_user)
          AND graph_output_match
        GROUP BY time_bucket
        ORDER BY time_bucket
        """
        # A trace_name leaf looks up the live roots of this user's own traces.
        query = scope_trace_name_roots(
            query,
            "trace_id IN (SELECT trace_id FROM candidate_user_trace_ids)",
        )
        return filtered_window_statement(query, self.params, self.filters)


__all__ = [
    "UserGraphMembershipPlan",
    "UserDetailTimeSeriesQueryBuilderV2",
    "UserTimeSeriesQueryBuilderV2",
]
