"""Bounded ClickHouse dispatch for Observe trace/span graphs."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Any
from uuid import UUID

import structlog
from clickhouse_connect.driver.exceptions import (
    ClickHouseError as ClickHouseConnectError,
)
from clickhouse_driver.errors import Error as ClickHouseDriverError
from django.conf import settings
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError

from tracer.services.annotation_label_source import (
    AnnotationLabelScoresProjectPG,
    AnnotationScoreReadUnavailable,
)
from tracer.services.clickhouse.bounded_graph_reads import (
    GRAPH_CANDIDATE_LIMIT,
    GRAPH_MAX_POINTS,
    BoundedGraphReadError,
    GraphCandidateSample,
)
from tracer.services.clickhouse.eval_logger_table import eval_logger_source
from tracer.services.clickhouse.exact_graph_reads import (
    AnnotationLabelNotAvailableError,
    ExactGraphReadError,
    _annotation_label_ids_for_filters,
    _with_topic_units,
    read_exact_all_system_metrics,
    read_exact_annotation_graph,
    read_exact_eval_graph,
    read_exact_user_system_graph,
)
from tracer.services.clickhouse.graph_action_deadline import (
    graph_action_postgres_budget,
    graph_action_remaining_ms,
)
from tracer.services.clickhouse.graph_metric_statistic import (
    publishes_latency,
    snapshot_names_its_statistic,
    stamps_metric_statistic,
)
from tracer.services.clickhouse.graph_read_cost import (
    estimate_raw_graph_scan_rows,
    estimate_raw_log_graph_scan,
    estimate_user_graph_scan_rows,
    raw_graph_scan_fits_wall,
    raw_graph_scan_window,
    raw_log_membership_fits_wall,
    user_graph_scan_fits_wall,
    user_graph_scan_window,
)
from tracer.services.clickhouse.query_builders.agent_graph import (
    AGENT_GRAPH_PATH_ORDERING_BASIS,
)
from tracer.services.clickhouse.query_builders.base import (
    BaseQueryBuilder,
    long_window_interval,
)
from tracer.services.clickhouse.query_builders.eval_metrics import (
    selected_pass_fail_value as _selected_bool,
)
from tracer.services.clickhouse.query_builders.hourly_aggregate_states import (
    hours_to_replay,
)
from tracer.services.clickhouse.query_builders.time_series import (
    DERIVED_ATTRIBUTE_METRIC_OUTPUT_COLUMNS,
    TimeSeriesQueryBuilder,
    graph_cost_flags_sql,
)
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    ReadDeadlineExceeded,
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.skill_replay_errors import is_skill_replay_overflow
from tracer.services.exact_aggregation_cache import (
    read_or_schedule_exact_snapshot,
)
from tracer.services.trace_bookmarks import (
    SpanGraphBookmarks,
    bookmarked_trace_pairs,
    is_span_bookmark_filter,
)

logger = structlog.get_logger(__name__)

GRAPH_WALL_DEADLINE_MS = settings.GRAPH_BACKGROUND_WALL_MS
GRAPH_QUERY_TIMEOUT_MS = settings.GRAPH_BACKGROUND_WALL_MS
GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS = settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
GRAPH_DECORATION_TIMEOUT_MS = settings.GRAPH_BACKGROUND_WALL_MS
GRAPH_EVENT_LIMIT = settings.GRAPH_EVENT_LIMIT
GRAPH_RESULT_BYTES = settings.DASHBOARD_ROLLUP_MAX_RESULT_BYTES
# Part of the cache identity, not a database schema version. Incrementing this
# prevents a rolling deploy from serving a 30-day cached payload produced by
# the retired hierarchy-as-path projection. 7: retires snapshots whose window
# bounds were read truncated to the whole second. 8: retires snapshots whose
# ``path_edges`` were always empty, before observed sibling order was published.
# An older worker taking a version-8 job mid-deploy ignores the version, so a
# snapshot is also served only when it carries ``path_ordering_basis``
# (``_snapshot_publishes_path_order``). 9: retires snapshots whose nodes
# carried blank span names.
AGENT_GRAPH_PAYLOAD_VERSION = 9
# The same, for the exact system-metric snapshots (observe-system-graph,
# observe-session-system-graph, observe-user-system-graph). The version
# rotates the identity, and with it the cache, alias, refresh-lock and
# refresh-state keys, so no snapshot keyed without it (dev's, whose users
# latency is a mean of per-user means) is ever read. Within a version, a
# latency snapshot is served only when marked "mean"
# (graph_metric_statistic.snapshot_names_its_statistic), which covers an
# older worker taking a current-version job mid-deploy. 4: retires snapshots
# whose fractional-second window bounds were read truncated to the second (a
# default "now" window counted the wrong second at each edge). An older worker
# that takes a current-version job is covered by EXACT_WINDOW_BOUNDS_FIELD. 5: retires
# Sessions cost and token snapshots that summed root spans only; those charts
# now sum the billable usage of every live member span.
# 6: retires snapshots where Month on windows over 90 days was bucketed weekly.
# 7: retires snapshots whose averages were 0 where nothing ran, whose bars
# counted spans as traces, and that ended with a bucket after the window. From
# here on a worker writes its version into the payload (GRAPH_PAYLOAD_VERSION_FIELD),
# which covers an older worker that takes a current-version job.
# 9 (8 is taken by the eval and annotation versions): retires session snapshots
# where first/last message in/not_in compiled to 0 = 1.
# 10: retires snapshots where time_to_first_token and agent_talk_percentage fell
# back to latency.
OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION = 10
# The same, for observe-eval-graph, which used the system version (7) until
# now. 8: also retires Pass/Fail snapshots that plotted the pass rate for a
# "Failed" selection. An older worker stamps 7 into GRAPH_PAYLOAD_VERSION_FIELD,
# so its snapshot is a miss.
OBSERVE_EVAL_GRAPH_PAYLOAD_VERSION = 8
# Annotation graph snapshots. Workers before this constant stamped annotation
# payloads with OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION (7), so this must never
# equal a version they stamped. 8: retires snapshots that trusted the client's
# output_type and plotted a flat 1.0 for every label type.
OBSERVE_ANNOTATION_GRAPH_PAYLOAD_VERSION = 8
# A short-window selector may prove as many as 4,096 trace matches. Decoration
# fans each trace set into child-span reads, so keep the same finite 40-trace
# envelope used by the long-window sampler before any decoration query runs.
GRAPH_TRACE_DECORATION_CANDIDATE_LIMIT = settings.GRAPH_TRACE_DECORATION_CANDIDATE_LIMIT
# Candidate discovery is already capped at forty trace IDs and 4,097 returned
# physical identities. Keep it in one bounded statement to avoid rescanning the
# same project/window once per five traces.
GRAPH_TRACE_ENTITY_BATCH_SIZE = GRAPH_TRACE_DECORATION_CANDIDATE_LIMIT
# A 1,024-identity replay remains well below the 4,096 global sentinel while
# removing the extra metric statement observed for the twelve-trace graph
# sample. Additive sufficient statistics preserve exact cross-batch merges.
GRAPH_SPAN_METRIC_BATCH_SIZE = settings.GRAPH_SPAN_METRIC_BATCH_SIZE
_TRACE_ROLLUP_RESULT_COLUMNS = frozenset(
    {
        "time_bucket",
        "avg_latency",
        "total_tokens",
        "avg_cost",
        "traffic_count",
        "prompt_tokens",
        "completion_tokens",
        "error_rate",
    }
)
_DELETED_HOURS_RESULT_COLUMNS = frozenset({"deleted_hour", "stored_spans"})
# The most an unfiltered graph spends looking for hours that hold deleted spans.
# A window without any is answered by index analysis.
_DELETED_HOURS_QUERY_MS = 2_000
# The most an unfiltered trace graph spends counting the traces of its bars,
# after its line is ready.
_TRACE_COUNT_QUERY_MS = 5_000
# Optional raw trace-ID pruning is worthwhile only for genuinely selective
# positive scalar witnesses. EXPLAIN ESTIMATE is metadata-only and bounded so
# a missing/old ClickHouse capability simply retains the ordinary one-pass
# graph query. The thresholds are intentionally conservative: a selective
# benchmark completed below four seconds at 1.6M estimated rows / 259
# marks, while a 106M-row / 14.6K-mark string witness was slower than one-pass.
_GRAPH_SEED_ESTIMATE_WALL_MS = 2_500
_GRAPH_SEED_ESTIMATE_QUERY_MS = 1_500
_GRAPH_SEED_ESTIMATE_MAX_CANDIDATES = 10
# What a probe statement can fail with and still leave the unseeded read
# correct: any ClickHouse answer from either driver, and transport or deadline
# failures (TimeoutError, including ReadDeadlineExceeded, is an OSError). A
# server that closes the connection mid-response surfaces as a bare EOFError
# from the native reader, which is not an OSError and which the driver does
# not wrap. Anything else is a defect in this code, not an unanswered probe.
_GRAPH_SEED_PROBE_ERRORS = (
    ClickHouseDriverError,
    ClickHouseConnectError,
    OSError,
    EOFError,
)
# Twice _GRAPH_SEED_ESTIMATE_WALL_MS: the shortest wall on which spending the
# whole probe budget still leaves the main read a floor of at least that
# budget. Below it the single-node path does not probe at all rather than
# floor the main read at wall - min(2500, wall - 25), which collapses to 25 ms
# for every wall at or below 2,525 ms.
_GRAPH_SEED_SINGLE_NODE_MIN_WALL_MS = 2 * _GRAPH_SEED_ESTIMATE_WALL_MS
_GRAPH_SEED_MAX_ESTIMATED_ROWS = 10_000_000
_GRAPH_SEED_MAX_ESTIMATED_MARKS = 4_096
_GRAPH_SEED_SCALAR_FILTER_TYPES = frozenset({"boolean", "number", "string", "text"})
# Optional pruning may never spend the read's wall. The probe schedule is the
# one this surface has already run wherever the seed was live: a total budget
# of min(_GRAPH_SEED_ESTIMATE_WALL_MS, wall - 25), a probe launched while at
# least 100 ms of that budget is left, and a per-probe grant of
# min(_GRAPH_SEED_ESTIMATE_QUERY_MS, remaining) - so probes that honour the
# grant they are handed cannot spend more than the budget. On the single-node
# path, where this surface issued no probe at all before, two rules keep the
# real read whole rather than merely non-zero:
#
#   1. no probe is launched at all below _GRAPH_SEED_SINGLE_NODE_MIN_WALL_MS,
#      so a short wall reads exactly the way it read before this seed was
#      un-gated - unseeded, one statement, the full wall; and
#   2. above that threshold the graph statement's requested timeout is floored
#      at wall - budget, which the threshold keeps at or above
#      _GRAPH_SEED_ESTIMATE_WALL_MS, so optional pruning can never hand the
#      real read a 1 ms timeout however long its probes actually took.
#
# Where that floor is the value the service sees is narrower than the floor
# itself. The interactive caller resolves timeout_ms once (views/trace.py ->
# graph_action_remaining_ms) and fetch_system_metric_graph_ch then wraps the
# analytics in _DeadlineBoundGraphAnalytics, which re-clamps EVERY statement
# to ReadDeadline.remaining_ms(...) and raises ReadDeadlineExceeded once fewer
# than 25 ms of the wall are left. So on that route the floor is never what
# reaches the service - the deadline's own remainder is smaller and wins, or
# the deadline raises before the graph statement is issued at all - and the
# request cannot exceed its wall by a probe's overrun. The floor is the value
# that reaches the service only on the unwrapped lane, where
# _fetch_direct_raw_system_metric_graph is called with a raw analytics service
# (tracer/tasks/exact_aggregation.py, wall settings.GRAPH_BACKGROUND_WALL_MS);
# there an overrunning probe does leave the graph statement asking for the
# floor rather than for the wall the request really has left. Blowing the wall
# is the probe's doing either way; this keeps the real read's budget stated
# instead of collapsing it.
_GRAPH_BASE_READ_SETTINGS = {
    # The unfiltered route reads pre-aggregated hourly states, so it is
    # already row-reduced. Four workers keep the interactive scan parallel
    # without leaving concurrency unbounded on the largest reference
    # projects; the filtered routes below share the same ceiling.
    "max_threads": settings.DASHBOARD_TRACE_READ_MAX_THREADS,
    "max_block_size": settings.OBSERVABILITY_LIST_MAX_BLOCK_SIZE,
    "max_memory_usage": settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES,
    "max_bytes_to_read": settings.OBSERVABILITY_LIST_MAX_BYTES,
    "read_overflow_mode": "throw",
    "result_overflow_mode": "throw",
    "timeout_overflow_mode": "throw",
}
GRAPH_READ_SETTINGS = {
    **_GRAPH_BASE_READ_SETTINGS,
    "max_result_rows": GRAPH_MAX_POINTS + 1,
    "max_result_bytes": GRAPH_RESULT_BYTES,
}
GRAPH_EVENT_READ_SETTINGS = {
    **_GRAPH_BASE_READ_SETTINGS,
    "max_result_rows": GRAPH_EVENT_LIMIT + 1,
}
GRAPH_ENTITY_READ_SETTINGS = {
    **_GRAPH_BASE_READ_SETTINGS,
    "max_result_rows": GRAPH_CANDIDATE_LIMIT + 1,
}

SpanIdentity = tuple[str, str, int]
SpanEntityIdentity = tuple[str, str]


@dataclass(frozen=True)
class _GraphRawTraceCandidate:
    predicate: str
    params: dict[str, Any]
    rank: int
    filter_index: int
    unbounded_end: bool = False


def _validated_project_id(project_id: Any) -> str:
    try:
        if project_id in (None, ""):
            raise ValueError
        return str(UUID(str(project_id)))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("A valid project_id is required") from exc


def _active_filters(filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        item
        for item in filters
        if not BaseQueryBuilder.is_datetime_filter(item)
        or BaseQueryBuilder.is_datetime_complement_filter(item)
    ]


# The Traffic chart in the trace view counts roots, not their child spans.
# Reuse the private root leaf so filtered graphs keep any-sibling membership,
# root-only contributions, and the existing one-per-trace/bucket reduction.
# NOT IN [] compiles to 1 = 1: only the private parent/root constraint narrows
# this population. Text is_not_null would incorrectly reject empty kinds.
_TRACE_TRAFFIC_ROOT_FILTER = {
    "column_id": "observation_type",
    "filter_config": {
        "col_type": "INTERNAL_ROOT_METRIC",
        "filter_type": "text",
        "filter_op": "not_in",
        "filter_value": [],
    },
    "_eval_task_trace_root": True,
}


def resolve_graph_bookmarks(
    project_id: str,
    filters: list[dict[str, Any]],
    observe_type: str,
    timeout_ms: int,
) -> tuple[SpanGraphBookmarks, int]:
    """Bind only after project authorization, charging the reader's budget."""
    if observe_type != "span":
        return SpanGraphBookmarks(), timeout_ms
    # Validate every occurrence, including duplicates after a valid leaf.
    requested = False
    for item in filters:
        if is_span_bookmark_filter(item):
            requested = True
    if not requested:
        return SpanGraphBookmarks(), timeout_ms
    deadline = ReadDeadline.start(timeout_ms)
    with graph_action_postgres_budget(deadline):
        pairs, _ = bookmarked_trace_pairs([project_id])
    return SpanGraphBookmarks(tuple(pairs)), graph_action_remaining_ms(deadline)


def _trace_traffic_filters(
    filters: list[dict[str, Any]],
    *,
    metric_id: str,
    observe_type: str,
) -> list[dict[str, Any]]:
    if (
        str(observe_type or "").strip().lower() != "trace"
        or str(metric_id or "").strip().lower() != "traffic"
    ):
        return filters
    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        is_internal_trace_root_filter,
    )

    # Voice already supplies its narrower conversation-root population. The
    # saved identity also already carries this leaf when a worker replays it.
    if any(is_internal_trace_root_filter(item) for item in filters):
        return filters
    return [*filters, _TRACE_TRAFFIC_ROOT_FILTER]


_SELECTIVE_ERROR_STATUS_VALUES = frozenset({"ERROR", "ERRORED", "FAILED"})


def _selective_error_status_seed_values(item: Any) -> tuple[str, ...]:
    from tracer.services.clickhouse.query_builders.filters import (
        is_native_trace_status_filter,
        normalize_filter_op,
        selective_error_status_case_variants,
    )

    if not is_native_trace_status_filter(item):
        return ()
    config = item.get("filter_config") or item.get("filterConfig") or {}
    op = normalize_filter_op(
        str(config.get("filter_op") or config.get("filterOp") or "")
    )
    if op not in {"equals", "in"}:
        return ()
    raw_value = config.get("filter_value", config.get("filterValue"))
    values = raw_value if isinstance(raw_value, (list, tuple)) else [raw_value]
    if not values or any(value is None for value in values):
        return ()
    normalized = {str(value).strip().upper() for value in values}
    if not normalized or not normalized.issubset(_SELECTIVE_ERROR_STATUS_VALUES):
        return ()
    return selective_error_status_case_variants(sorted(normalized))


def _raw_trace_seed_candidates(
    filters: list[dict[str, Any]],
) -> list[_GraphRawTraceCandidate]:
    """Compile generic exhaustive scalar witnesses for optional trace pruning."""

    # Lazy imports avoid pulling the v1/v2 filter cycle into module startup.
    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        UnsupportedFilterShapeError,
        compile_span_filter_plans,
    )
    from tracer.services.clickhouse.v2.query_builders.filters import (
        rewrite_v1_sql_to_v2,
    )

    candidates: list[_GraphRawTraceCandidate] = []
    for filter_index, item in enumerate(filters or []):
        status_seed_values = _selective_error_status_seed_values(item)
        if status_seed_values:
            param_name = f"graph_seed_{filter_index}_status"
            candidates.append(
                _GraphRawTraceCandidate(
                    predicate=f"status IN %({param_name})s",
                    params={param_name: status_seed_values},
                    rank=0,
                    filter_index=filter_index,
                    unbounded_end=True,
                )
            )
            continue
        config = item.get("filter_config") or item.get("filterConfig") or {}
        if not isinstance(config, dict):
            continue
        col_type = str(config.get("col_type") or config.get("colType") or "").upper()
        filter_type = str(
            config.get("filter_type") or config.get("filterType") or ""
        ).lower()
        if (
            col_type != "SPAN_ATTRIBUTE"
            or filter_type not in _GRAPH_SEED_SCALAR_FILTER_TYPES
        ):
            continue
        try:
            plans = compile_span_filter_plans([item])
        except (UnsupportedFilterShapeError, ValueError):
            continue
        if len(plans) != 1:
            continue
        plan = plans[0]
        predicate = rewrite_v1_sql_to_v2(
            str(plan.raw_graph_value_witness_predicate or "")
        ).strip()
        if not predicate or plan.exclude_group_matches:
            continue

        namespaced_params: dict[str, Any] = {}
        for old_name in sorted(plan.params, key=len, reverse=True):
            new_name = f"graph_seed_{filter_index}_{old_name}"
            predicate = predicate.replace(
                f"%({old_name})s",
                f"%({new_name})s",
            )
            namespaced_params[new_name] = plan.params[old_name]
        candidates.append(
            _GraphRawTraceCandidate(
                predicate=predicate,
                params=namespaced_params,
                rank=(
                    int(plan.raw_witness_rank)
                    if plan.raw_witness_rank is not None
                    else 10_000
                ),
                filter_index=filter_index,
            )
        )
    return sorted(candidates, key=lambda item: (item.rank, item.filter_index))


def _graph_parses_raw_log(filters: list[dict[str, Any]]) -> bool:
    """Whether the statement parses every span's raw_log to decide membership.

    Only the Voice chart's "exclude simulation calls" leaf does: it looks for
    simulator phone numbers in each span's raw_log, so the read costs those
    bytes rather than its span count.
    """

    # Lazy import for the same v1/v2 filter cycle as the seed compiler.
    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        is_internal_simulator_call_filter,
    )
    from tracer.services.clickhouse.query_builders.voice_call_list import (
        VAPI_PHONE_NUMBERS,
    )
    from tracer.services.simulator_phones import all_simulator_phone_numbers

    # With no simulator numbers configured the leaf compiles without raw_log
    # extraction (``simulator_call_root_predicate``).
    if not all_simulator_phone_numbers(VAPI_PHONE_NUMBERS):
        return False
    return any(is_internal_simulator_call_filter(item) for item in filters or [])


def _graph_seed_probe_budget_ms(timeout_ms: int) -> int:
    """Total wall the optional seed probes may spend for one graph read.

    This is the rule the seed already ran under wherever it was live, kept
    unchanged so un-gating it cannot move the probe schedule on a cluster
    install: the single-node floor below is derived from the same number.
    """

    return max(
        0,
        min(
            _GRAPH_SEED_ESTIMATE_WALL_MS,
            int(timeout_ms) - 25,
        ),
    )


def _select_raw_trace_seed_candidate(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    start_date: datetime,
    end_date: datetime,
    timeout_ms: int,
) -> tuple[_GraphRawTraceCandidate | None, int]:
    """Use bounded ClickHouse estimates to reject dense witness subqueries.

    ``_GRAPH_SEED_MAX_ESTIMATED_ROWS`` is the plan-time set-cardinality
    ceiling on a single node only, and bounds nothing that is written after
    the probe: the estimate is a granule count taken before the main read, so
    rows inserted between the two are uncounted. The link is also
    source-dependent - this probe reads ``spans`` directly, while the seed
    subquery the builder renders reads ``cluster(<env>, currentDatabase(),
    spans)`` with a ``shardNum()`` predicate whenever the shard-cluster
    setting is non-empty, so on that path estimate and set are taken over
    different sources. What holds unconditionally is the shape: the seed
    groups by ``trace_id`` over the rows it reads.

    Probe spend is bounded by :func:`_graph_seed_probe_budget_ms`. The
    per-probe ``timeout_ms`` and the 32-row/64 KB result caps below are
    *requested* values: the shipped services drop them (``execute_ch_query``
    passes ``timeout_ms=None`` to the client and ``application_read_settings``
    zeroes ``max_execution_time``/``max_result_rows``/``max_result_bytes``),
    which is why ``supports_bounded_speculative_reads`` is ``False`` there.
    It is tolerable for this probe only because ``EXPLAIN ESTIMATE`` is
    answered from part metadata and reads no column data; the wall bound is
    therefore best-effort per probe. What protects the main read is not the
    probe's own timeout but, on the interactive route, the per-statement
    re-clamp in :class:`_DeadlineBoundGraphAnalytics` (every statement is
    asked for ``ReadDeadline.remaining_ms(...)``, and the deadline raises
    below 25 ms) and, on the unwrapped background lane, the graph statement's
    arithmetic floor. On the read path, single-node walls too short for that
    floor to be worth anything do not reach this function at all - see
    ``_GRAPH_SEED_SINGLE_NODE_MIN_WALL_MS``. The interactive routing gate
    calls this function directly and does not apply that floor: there the seed
    is not optional pruning but the last lever before the statement is
    scheduled rather than issued, so it is worth probing on any wall.
    """

    candidates = _raw_trace_seed_candidates(filters)
    total_budget_ms = _graph_seed_probe_budget_ms(timeout_ms)
    if not candidates or total_budget_ms < 100:
        return None, 0

    estimate_started = monotonic()
    probe_count = 0
    for candidate in candidates[:_GRAPH_SEED_ESTIMATE_MAX_CANDIDATES]:
        elapsed_ms = int((monotonic() - estimate_started) * 1000)
        remaining_ms = total_budget_ms - elapsed_ms
        if remaining_ms < 100:
            break
        estimate_params: dict[str, Any] = {
            "graph_seed_project_id": project_id,
            "graph_seed_start_date": start_date - timedelta(days=1),
            **candidate.params,
        }
        end_bound_sql = ""
        if not candidate.unbounded_end:
            estimate_params["graph_seed_end_date"] = end_date + timedelta(days=1)
            end_bound_sql = "\n          AND start_time < %(graph_seed_end_date)s"
        estimate_query = f"""
        EXPLAIN ESTIMATE
        SELECT trace_id
        FROM spans
        PREWHERE project_id = toUUID(%(graph_seed_project_id)s)
          AND start_time >= %(graph_seed_start_date)s{end_bound_sql}
        WHERE is_deleted = 0
          AND ({candidate.predicate})
        GROUP BY trace_id
        """
        probe_count += 1
        try:
            result = analytics.execute_ch_query(
                estimate_query,
                estimate_params,
                timeout_ms=min(_GRAPH_SEED_ESTIMATE_QUERY_MS, remaining_ms),
                settings={
                    **GRAPH_READ_SETTINGS,
                    # Index analysis parallelises over parts, and this probe is
                    # nothing but index analysis: the witness carries
                    # ``indexHint`` over the deployed attribute-value bloom
                    # indexes, so the server reads and evaluates a skip-index
                    # granule for every granule the key condition selects.
                    # Measured on production against the highest-volume
                    # reference tenant, pinning one worker cost 831 ms at
                    # thirty days and 2,777 ms at twelve months - past this
                    # probe's own 1,500 ms budget, which is exactly how a
                    # bounded probe came to time out and hand the read no
                    # bound at all. At the same worker count the graph
                    # statement already uses, the identical estimate takes
                    # 63 ms and 314 ms.
                    "max_threads": settings.DASHBOARD_TRACE_READ_MAX_THREADS,
                    # ``spans`` carries projections the optimizer will route an
                    # estimate to. Admission compares this estimate against the
                    # rows and granules the BASE-table seed subquery would
                    # read, so the estimate has to describe that table.
                    "optimize_use_projections": 0,
                    "max_result_rows": 32,
                    "max_result_bytes": 64 * 1024,
                },
            )
        except _GRAPH_SEED_PROBE_ERRORS as exc:
            # A probe that cannot answer is not a licence to read everything.
            # It means this candidate is unproven, so it is not admitted; the
            # caller decides what an unadmitted candidate implies, and on the
            # interactive route - where the read has already been costed and
            # found unaffordable unseeded - that decision is to schedule the
            # statement rather than issue an unbounded one. Classifying the
            # failure here would propagate ClickHouse codes the narrow
            # read-budget/transport helpers deliberately reject (type
            # mismatch, unknown identifier, no common type).
            logger.warning(
                "graph_seed_probe_degraded",
                probe_index=probe_count,
                error_type=type(exc).__name__,
                exc_info=True,
            )
            continue

        estimate_rows = list(result.data or [])
        if not estimate_rows or any(not isinstance(row, dict) for row in estimate_rows):
            continue
        try:
            rows = sum(max(0, int(row["rows"])) for row in estimate_rows)
            marks = sum(max(0, int(row["marks"])) for row in estimate_rows)
        except (KeyError, TypeError, ValueError):
            continue
        if (
            rows <= _GRAPH_SEED_MAX_ESTIMATED_ROWS
            and marks <= _GRAPH_SEED_MAX_ESTIMATED_MARKS
        ):
            return candidate, probe_count
    return None, probe_count


def degraded_graph_response(
    metric_id: str,
    exc: Exception,
    *,
    sample: GraphCandidateSample | None = None,
    provenance: str | None = None,
) -> dict[str, Any]:
    """Return a stable graph payload without leaking database diagnostics."""

    explicit_code = getattr(exc, "error_code", None)
    if explicit_code in {"deadline_exceeded", "read_budget_exceeded"}:
        error_code = "read_budget_exceeded"
    elif explicit_code == "sample_limit":
        error_code = "sample_limit"
    elif explicit_code == "runtime_read_too_large" or is_skill_replay_overflow(exc):
        # The contract's code for "this read is too large; narrow it". The
        # Skills key budget is a fixed size, so retrying cannot help either.
        error_code = "read_budget_exceeded"
    elif is_read_budget_error(exc):
        error_code = "read_budget_exceeded"
    else:
        error_code = "query_failed"
    response: dict[str, Any] = {
        "metric_name": str(metric_id or ""),
        "data": [],
        "query_complete": False,
        "query_status": "degraded",
        "query_sampled": False,
        "query_exact": False,
        "query_error_code": error_code,
    }
    if sample is not None:
        # Preserve honest progress from the bounded selector.  In particular,
        # a deadline after N of M temporal strata must not collapse into an
        # indistinguishable false-empty response.  The points remain empty
        # until all strata finish, but the caller can show useful progress and
        # retry/narrow the same window.
        response.update(sample.metadata())
        response.update(
            {
                "data": [],
                "query_complete": False,
                "query_status": "degraded",
                "query_sampled": False,
                "query_exact": False,
                "query_error_code": error_code,
            }
        )
    if provenance:
        response["query_provenance"] = provenance
    return response


def _bounded_interactive_read_settings(
    read_settings: dict[str, Any] | None,
) -> dict[str, Any]:
    """Retain finite graph caps while removing source-row ceilings."""

    caps = {
        "max_threads": settings.DASHBOARD_TRACE_READ_MAX_THREADS,
        "max_block_size": settings.OBSERVABILITY_LIST_MAX_BLOCK_SIZE,
        "max_memory_usage": settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES,
        "max_bytes_to_read": settings.OBSERVABILITY_LIST_MAX_BYTES,
        "max_result_rows": GRAPH_MAX_POINTS + 1,
        "max_result_bytes": GRAPH_RESULT_BYTES,
    }
    bounded = dict(caps)
    for key, value in (read_settings or {}).items():
        if key == "max_rows_to_read":
            continue
        if key in caps:
            bounded[key] = min(int(value), int(caps[key]))
        else:
            bounded[key] = value
    bounded.update(
        {
            "read_overflow_mode": "throw",
            "result_overflow_mode": "throw",
            "timeout_overflow_mode": "throw",
        }
    )
    return bounded


class _DeadlineBoundGraphAnalytics:
    """Clamp discovery and decoration to one request-owned wall deadline."""

    def __init__(
        self,
        delegate: Any,
        deadline: ReadDeadline,
    ) -> None:
        self._delegate = delegate
        self._deadline = deadline
        self.supports_per_query_read_settings = bool(
            getattr(delegate, "supports_per_query_read_settings", True)
        )
        from tracer.services.clickhouse.application_read_policy import (
            supports_bounded_speculative_reads,
        )

        self.supports_bounded_speculative_reads = supports_bounded_speculative_reads(
            delegate
        )

    def remaining_read_ms(self, cap_ms: int) -> int:
        """Share the original request wall with non-ClickHouse reads too."""
        return self._deadline.remaining_ms(cap_ms)

    def execute_ch_query(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        timeout_ms: int = GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
        settings: dict[str, Any] | None = None,
    ) -> Any:
        requested_timeout_ms = min(int(timeout_ms), GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS)
        return self._delegate.execute_ch_query(
            query,
            params or {},
            timeout_ms=self.remaining_read_ms(requested_timeout_ms),
            settings=_bounded_interactive_read_settings(settings),
        )


def _remaining_timeout_ms(
    started: float,
    cap_ms: int,
    *,
    wall_deadline_ms: int = GRAPH_WALL_DEADLINE_MS,
) -> int:
    elapsed_ms = (monotonic() - started) * 1000
    remaining_ms = int(wall_deadline_ms - elapsed_ms)
    if remaining_ms < 25:
        raise BoundedGraphReadError("deadline_exceeded")
    return min(cap_ms, remaining_ms)


def _result_metric_value(
    point: dict[str, Any], fields: tuple[str, ...]
) -> float | int | None:
    """``None`` where the point says itself that it has no value."""
    for field in fields:
        value: float | int | None = point.get(field)
        if value is not None:
            return value
    return None if any(field in point for field in fields) else 0


_SYSTEM_METRIC_FIELDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "latency": ("latency", ("value", "latency")),
    "traffic": ("traffic", ("traffic", "value")),
    "tokens": ("tokens", ("value", "tokens")),
    "total_tokens": ("total_tokens", ("value", "tokens")),
    "prompt_tokens": ("prompt_tokens", ("value", "prompt_tokens")),
    "input_tokens": ("input_tokens", ("value", "prompt_tokens")),
    "completion_tokens": (
        "completion_tokens",
        ("value", "completion_tokens"),
    ),
    "output_tokens": ("output_tokens", ("value", "completion_tokens")),
    "cost": ("cost", ("value", "cost")),
    "error_rate": ("error_rate", ("value", "error_rate")),
    "time_to_first_token": (
        "time_to_first_token",
        ("value", "time_to_first_token"),
    ),
    "agent_talk_percentage": (
        "agent_talk_percentage",
        ("value", "agent_talk_percentage"),
    ),
}

_RAW_ONLY_SYSTEM_METRICS = frozenset({"cost", *DERIVED_ATTRIBUTE_METRIC_OUTPUT_COLUMNS})


def _resolved_system_metric(
    ch_data: dict[str, list[dict[str, Any]]], metric_id: str
) -> tuple[str, tuple[str, ...]]:
    """Resolve a requested metric id to the series that will be published."""

    normalized = str(metric_id or "latency").strip().lower()
    return _SYSTEM_METRIC_FIELDS.get(
        normalized,
        (normalized if normalized in ch_data else "latency", ("value", normalized)),
    )


def format_system_metric_graph(
    ch_data: dict[str, list[dict[str, Any]]], metric_id: str
) -> dict[str, Any]:
    metric_key, value_fields = _resolved_system_metric(ch_data, metric_id)
    metric_points = ch_data.get(metric_key, [])
    traffic_points = ch_data.get("traffic", [])
    traffic_by_timestamp = {
        point.get("timestamp"): _result_metric_value(point, ("traffic", "value"))
        for point in traffic_points
    }
    return {
        "metric_name": metric_id,
        "data": [
            {
                "timestamp": point.get("timestamp"),
                "value": _result_metric_value(point, value_fields),
                "primary_traffic": traffic_by_timestamp.get(point.get("timestamp"), 0),
                **(
                    {"cost_coverage": point["cost_coverage"]}
                    if "cost_coverage" in point
                    else {}
                ),
            }
            for point in metric_points
        ],
    }


def _complete_metadata(
    *, started: float, query_count: int, rows_returned: int
) -> dict[str, Any]:
    return {
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        "query_count": query_count,
        "query_elapsed_ms": round((monotonic() - started) * 1000, 3),
        "query_rows_returned": rows_returned,
    }


def _require_rollup_result_shape(
    rows: list[Any],
    columns: list[str],
    *,
    expected_columns: frozenset[str],
) -> None:
    """Reject schema drift instead of formatting it into a successful zero graph."""

    missing = expected_columns.difference(columns)
    if missing:
        raise BoundedGraphReadError("query_failed")
    bucket_index = columns.index("time_bucket")
    for row in rows:
        bucket = (
            row.get("time_bucket")
            if isinstance(row, dict)
            else row[bucket_index]
            if bucket_index < len(row)
            else None
        )
        if bucket is None:
            raise BoundedGraphReadError("query_failed")


def _ensure_point_budget(
    *, start_date: datetime, end_date: datetime, interval: str
) -> None:
    """Reject a zero-filled series that would exceed the graph contract."""

    for index, _ in enumerate(
        BaseQueryBuilder._generate_timestamp_range(start_date, end_date, interval)
    ):
        if index >= GRAPH_MAX_POINTS:
            raise BoundedGraphReadError("sample_limit")


def _validated_raw_graph_interval(
    *, interval: str, start_date: datetime, end_date: datetime
) -> str:
    """Return the interval a raw graph will really bucket on, budget checked.

    Both the statement and the routing decision in front of it have to agree
    on this, or a request the point budget rejects could be scheduled instead
    of refused and wait for a worker that raises the same refusal.
    """

    effective = long_window_interval(str(interval), start_date, end_date)
    _ensure_point_budget(
        start_date=start_date,
        end_date=end_date,
        interval=effective,
    )
    return effective


def _candidate_trace_ids(sample: GraphCandidateSample) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            str(row.get("trace_id")) for row in sample.rows if row.get("trace_id")
        )
    )


def _trace_decoration_row_key(row: dict[str, Any]) -> tuple[datetime, str]:
    start_time = row.get("start_time")
    if not isinstance(start_time, datetime):
        normalized_start = datetime.min
    elif start_time.tzinfo is None:
        normalized_start = start_time
    else:
        normalized_start = start_time.astimezone(UTC).replace(tzinfo=None)
    return normalized_start, str(row.get("trace_id") or "")


def _bounded_trace_decoration_sample(
    sample: GraphCandidateSample,
) -> GraphCandidateSample:
    """Cap trace fan-out to the globally newest finite identity sample."""

    ordered_rows = sorted(
        (row for row in sample.rows if row.get("trace_id")),
        key=_trace_decoration_row_key,
        reverse=True,
    )
    unique_rows: list[dict[str, Any]] = []
    seen_trace_ids: set[str] = set()
    for row in ordered_rows:
        trace_id = str(row["trace_id"])
        if trace_id in seen_trace_ids:
            continue
        seen_trace_ids.add(trace_id)
        unique_rows.append(row)

    if len(unique_rows) <= GRAPH_TRACE_DECORATION_CANDIDATE_LIMIT:
        return sample

    sampling_strata = sample.sampling_strata if sample.sampling_strata > 0 else 1
    sampling_strata_completed = (
        sample.sampling_strata_completed
        if sample.sampling_strata_completed > 0
        else sampling_strata
    )
    return replace(
        sample,
        rows=tuple(unique_rows[:GRAPH_TRACE_DECORATION_CANDIDATE_LIMIT]),
        query_complete=False,
        query_status="sampled",
        query_error_code="sample_limit",
        total_rows_lower_bound=max(sample.total_rows_lower_bound, len(unique_rows)),
        sampling_strategy=(sample.sampling_strategy or "newest_trace_candidates"),
        sampling_strata=sampling_strata,
        sampling_strata_completed=sampling_strata_completed,
    )


def _require_renderable_sample(sample: GraphCandidateSample) -> None:
    """Accept only exact rows or an intentional bounded sample marker.

    A ``sample_limit`` candidate set contains proven matches selected by the
    bounded temporal graph sampler. It is safe to return its diagnostics and
    graph points when metadata proves every declared sampling stratum ran.
    An empty fully-executed sample is also intentional; it does not claim global
    absence. Partial rows from an unclassified or failed query remain a typed
    degraded error.
    """

    if sample.query_complete:
        return
    if (
        sample.query_status == "sampled"
        and sample.sampling_strategy
        and sample.sampling_strata > 0
        and sample.sampling_strata_completed == sample.sampling_strata
    ):
        return
    raise BoundedGraphReadError(sample.query_error_code or "sample_limit")


def enforce_exact_graph_data_contract(
    response: dict[str, Any],
) -> dict[str, Any]:
    """Publish points only for exact or explicitly sampled graph reads.

    Bounded candidate rows are useful internally for proving coverage and for
    exact finite decoration queries. Once any phase reports incomplete
    coverage, aggregating those rows produces a sample. ``query_status`` must
    say ``sampled`` before those values can enter ``data``; every other
    incomplete/degraded response remains empty.
    """

    if response.get("query_status") == "sampled":
        planned = response.get("query_sampling_strata")
        completed = response.get("query_sampling_strata_completed")
        if (
            response.get("query_sampling_strategy")
            and isinstance(planned, int)
            and not isinstance(planned, bool)
            and planned > 0
            and completed == planned
        ):
            return response
        return {
            **response,
            "data": [],
            "query_complete": False,
            "query_status": "degraded",
            "query_sampled": False,
            "query_error_code": response.get("query_error_code") or "sample_limit",
        }
    if (
        response.get("query_complete") is False
        or response.get("query_status") == "degraded"
    ):
        return {**response, "data": []}
    return response


def graph_payload_is_publishable(
    payload: dict[str, Any] | list[dict[str, Any]],
    *,
    allow_sampled: bool,
) -> bool:
    """Accept only complete or explicitly pending graph series.

    ``allow_sampled`` remains in the callable contract while old application
    processes and browser tabs drain, but it is intentionally ignored. Public
    graph endpoints no longer publish sampled points.
    """

    del allow_sampled

    series = payload if isinstance(payload, list) else [payload]
    for item in series:
        if not isinstance(item, dict):
            return False
        status = item.get("query_status")
        complete = item.get("query_complete")
        if status == "sampled":
            return False
        if status == "pending":
            if (
                complete is not False
                or item.get("query_sampled") is not False
                or item.get("query_refreshing") is not True
                or bool(item.get("data"))
            ):
                return False
            continue
        if (
            status != "complete"
            or complete is not True
            or item.get("query_sampled") is not False
            or item.get("error")
        ):
            return False
    return True


# What can reach the scheduling fallback from cache or worker transport. The
# django-redis backend wraps redis failures in ConnectionInterrupted, which is
# not a RedisError; socket-level failures are OSError. Temporal dispatch
# failures are already absorbed and logged inside the snapshot scheduler.
_EXACT_REFRESH_TRANSPORT_ERRORS = (ConnectionInterrupted, RedisError, OSError)


# Payload field a refresh worker writes into the snapshots it computes through
# the exact graph builders, which read a fractional-second request window at
# microsecond precision (exact_datetime_bound_sql). During a rolling deploy an
# older worker can take a refresh job keyed by the current identity (it ignores
# payload_version) and read such a window truncated to the second. It writes
# no field, so its snapshot is a miss for these namespaces and a current worker
# recomputes it. The field is internal: it is removed before a hit is served.
EXACT_WINDOW_BOUNDS_FIELD = "window_bound_precision"
EXACT_WINDOW_BOUNDS_MICROSECOND = "microsecond"
_EXACT_WINDOW_BOUNDS_NAMESPACES = frozenset(
    {"observe-system-graph", "observe-all-system-graphs", "observe-agent-graph"}
)


def stamp_exact_window_bounds(namespace: str, payload: Any) -> Any:
    """Mark a payload a current worker computed, before it is cached."""

    if namespace not in _EXACT_WINDOW_BOUNDS_NAMESPACES or not isinstance(
        payload, dict
    ):
        return payload
    return {**payload, EXACT_WINDOW_BOUNDS_FIELD: EXACT_WINDOW_BOUNDS_MICROSECOND}


def _snapshot_reads_exact_window_bounds(namespace: str, payload: Any) -> bool:
    """Whether a cached snapshot was computed with microsecond window bounds."""

    if namespace not in _EXACT_WINDOW_BOUNDS_NAMESPACES:
        return True
    return (
        isinstance(payload, dict)
        and payload.get(EXACT_WINDOW_BOUNDS_FIELD) == EXACT_WINDOW_BOUNDS_MICROSECOND
    )


def _without_exact_window_bounds(payload: Any) -> Any:
    if isinstance(payload, dict) and EXACT_WINDOW_BOUNDS_FIELD in payload:
        return {
            key: value
            for key, value in payload.items()
            if key != EXACT_WINDOW_BOUNDS_FIELD
        }
    return payload


EVAL_CHOICE_DENOMINATOR_FIELD = "choice_denominator"
EVAL_CHOICE_DENOMINATOR_COMPLETED = "completed"
_EVAL_CHART_NAMESPACES = frozenset({"observe-eval-graph", "observe-eval-chart-series"})


def stamp_eval_choice_denominator(namespace: str, payload: Any) -> Any:
    """Mark eval-chart payloads computed with completed-choice denominators."""

    if namespace == "observe-eval-graph" and isinstance(payload, dict):
        return {
            **payload,
            EVAL_CHOICE_DENOMINATOR_FIELD: EVAL_CHOICE_DENOMINATOR_COMPLETED,
        }
    if namespace == "observe-eval-chart-series" and isinstance(payload, list):
        return [
            (
                {
                    **item,
                    EVAL_CHOICE_DENOMINATOR_FIELD: EVAL_CHOICE_DENOMINATOR_COMPLETED,
                }
                if isinstance(item, dict)
                else item
            )
            for item in payload
        ]
    return payload


def _snapshot_counts_completed_choices(namespace: str, payload: Any) -> bool:
    """Whether a cached eval-chart snapshot uses completed-choice denominators."""

    if namespace not in _EVAL_CHART_NAMESPACES:
        return True
    if namespace == "observe-eval-graph":
        return (
            isinstance(payload, dict)
            and payload.get(EVAL_CHOICE_DENOMINATOR_FIELD)
            == EVAL_CHOICE_DENOMINATOR_COMPLETED
        )
    return isinstance(payload, list) and all(
        isinstance(item, dict)
        and item.get(EVAL_CHOICE_DENOMINATOR_FIELD) == EVAL_CHOICE_DENOMINATOR_COMPLETED
        for item in payload
    )


def _without_eval_choice_denominator(payload: Any) -> Any:
    if isinstance(payload, dict) and EVAL_CHOICE_DENOMINATOR_FIELD in payload:
        return {
            key: value
            for key, value in payload.items()
            if key != EVAL_CHOICE_DENOMINATOR_FIELD
        }
    if isinstance(payload, list):
        return [
            (
                {
                    key: value
                    for key, value in item.items()
                    if key != EVAL_CHOICE_DENOMINATOR_FIELD
                }
                if isinstance(item, dict) and EVAL_CHOICE_DENOMINATOR_FIELD in item
                else item
            )
            for item in payload
        ]
    return payload


EXACT_BUCKET_INTERVAL_FIELD = "bucket_interval_rule"
EXACT_BUCKET_INTERVAL_COARSE_KEPT = "coarse-kept"
_EXACT_BUCKET_INTERVAL_NAMESPACES = frozenset(
    {
        "observe-system-graph",
        "observe-all-system-graphs",
        "observe-session-system-graph",
        "observe-user-system-graph",
        "observe-eval-graph",
        "observe-eval-chart-series",
        "observe-annotation-graph",
    }
)


def stamp_exact_bucket_interval(namespace: str, interval: Any, payload: Any) -> Any:
    """Mark coarse-interval observe payloads with coarse-interval preservation."""

    if namespace not in _EXACT_BUCKET_INTERVAL_NAMESPACES:
        return payload
    if str(interval or "").strip().lower() not in {"month", "year"}:
        return payload
    if namespace == "observe-eval-chart-series" and isinstance(payload, list):
        return [
            (
                {
                    **item,
                    EXACT_BUCKET_INTERVAL_FIELD: EXACT_BUCKET_INTERVAL_COARSE_KEPT,
                }
                if isinstance(item, dict)
                else item
            )
            for item in payload
        ]
    if isinstance(payload, dict):
        return {
            **payload,
            EXACT_BUCKET_INTERVAL_FIELD: EXACT_BUCKET_INTERVAL_COARSE_KEPT,
        }
    return payload


def _snapshot_keeps_coarse_interval(
    namespace: str, identity: dict[str, Any], payload: Any
) -> bool:
    """Reject unstamped month/year snapshots during rolling deploys."""

    if namespace not in _EXACT_BUCKET_INTERVAL_NAMESPACES:
        return True
    if str(identity.get("interval") or "").strip().lower() not in {"month", "year"}:
        return True
    if namespace == "observe-eval-chart-series":
        return isinstance(payload, list) and all(
            isinstance(item, dict)
            and item.get(EXACT_BUCKET_INTERVAL_FIELD)
            == EXACT_BUCKET_INTERVAL_COARSE_KEPT
            for item in payload
        )
    return (
        isinstance(payload, dict)
        and payload.get(EXACT_BUCKET_INTERVAL_FIELD)
        == EXACT_BUCKET_INTERVAL_COARSE_KEPT
    )


def _without_exact_bucket_interval(payload: Any) -> Any:
    if isinstance(payload, dict) and EXACT_BUCKET_INTERVAL_FIELD in payload:
        return {
            key: value
            for key, value in payload.items()
            if key != EXACT_BUCKET_INTERVAL_FIELD
        }
    if isinstance(payload, list):
        return [
            (
                {
                    key: value
                    for key, value in item.items()
                    if key != EXACT_BUCKET_INTERVAL_FIELD
                }
                if isinstance(item, dict) and EXACT_BUCKET_INTERVAL_FIELD in item
                else item
            )
            for item in payload
        ]
    return payload


# Grain of a span-grain Agent Graph snapshot. An older worker ignores the
# identity's ``observe_type`` and would cache a trace-grain graph under the span
# key; without this field its snapshot is a miss. Removed before it is served.
GRAPH_OBSERVE_TYPE_FIELD = "graph_observe_type"


def stamp_graph_observe_type(namespace: str, observe_type: Any, payload: Any) -> Any:
    """Mark a span-grain Agent Graph payload with the grain it was computed in."""

    if namespace != "observe-agent-graph" or observe_type != "span":
        return payload
    if isinstance(payload, dict):
        return {**payload, GRAPH_OBSERVE_TYPE_FIELD: "span"}
    return payload


def _snapshot_matches_observe_type(
    namespace: str, identity: dict[str, Any], payload: Any
) -> bool:
    """Reject an unstamped span-grain Agent Graph snapshot."""

    if namespace != "observe-agent-graph" or identity.get("observe_type") != "span":
        return True
    return isinstance(payload, dict) and payload.get(GRAPH_OBSERVE_TYPE_FIELD) == "span"


def _without_graph_observe_type(payload: Any) -> Any:
    if isinstance(payload, dict) and GRAPH_OBSERVE_TYPE_FIELD in payload:
        return {
            key: value
            for key, value in payload.items()
            if key != GRAPH_OBSERVE_TYPE_FIELD
        }
    return payload


# Payload field in which a refresh worker writes the version of the graphs it
# computes. An older worker ignores the ``payload_version`` of the job it takes
# and writes no field, or its own version, so its snapshot is a miss and a
# current worker recomputes it. The field is removed before a hit is served.
GRAPH_PAYLOAD_VERSION_FIELD = "computed_payload_version"
# Each stamped namespace and the version its identity carries.
_GRAPH_PAYLOAD_VERSIONS: dict[str, int] = {
    "observe-system-graph": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    "observe-session-system-graph": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    "observe-user-system-graph": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    "observe-eval-graph": OBSERVE_EVAL_GRAPH_PAYLOAD_VERSION,
    "observe-eval-chart-series": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    "observe-annotation-graph": OBSERVE_ANNOTATION_GRAPH_PAYLOAD_VERSION,
}


def stamp_graph_payload_version(namespace: str, payload: Any) -> Any:
    """Write the version a worker computes into a payload, before it is cached."""

    version = _GRAPH_PAYLOAD_VERSIONS.get(namespace)
    if version is None:
        return payload
    if isinstance(payload, list):
        return [stamp_graph_payload_version(namespace, item) for item in payload]
    if isinstance(payload, dict):
        return {**payload, GRAPH_PAYLOAD_VERSION_FIELD: version}
    return payload


def _snapshot_has_current_version(namespace: str, payload: Any) -> bool:
    """Whether a worker of this version computed a cached snapshot."""

    version = _GRAPH_PAYLOAD_VERSIONS.get(namespace)
    if version is None:
        return True
    if isinstance(payload, list):
        return all(_snapshot_has_current_version(namespace, item) for item in payload)
    return (
        isinstance(payload, dict)
        and payload.get(GRAPH_PAYLOAD_VERSION_FIELD) == version
    )


def _without_graph_payload_version(payload: Any) -> Any:
    if isinstance(payload, list):
        return [_without_graph_payload_version(item) for item in payload]
    if isinstance(payload, dict) and GRAPH_PAYLOAD_VERSION_FIELD in payload:
        return {
            key: value
            for key, value in payload.items()
            if key != GRAPH_PAYLOAD_VERSION_FIELD
        }
    return payload


def _snapshot_has_monetary_coverage(
    namespace: str, metric_id: str | None, payload: Any
) -> bool:
    """An old worker must not publish a price-only payload under a new cache key."""
    if namespace == "observe-eval-chart-series":
        # The eval chart caches one series per choice as a list and carries no
        # money, so a list of series dicts is covered.
        return isinstance(payload, list) and all(
            isinstance(series, dict) for series in payload
        )
    if not isinstance(payload, dict):
        return False
    if namespace == "observe-agent-graph":
        # Path edges are ordering-only and carry no money by design, so they
        # are not monetary points; requiring coverage there would reject
        # every snapshot with a sibling sequence.
        points = [point for key in ("nodes", "edges") for point in payload.get(key, [])]
    elif namespace == "observe-all-system-graphs":
        points = payload.get("cost", [])
    elif namespace in {"observe-system-graph", "observe-user-system-graph"} and str(
        metric_id or ""
    ).strip().lower() in {"cost", "total_cost", "avg_cost_per_user"}:
        points = payload.get("data", [])
    else:
        return True
    return all(
        isinstance(point, dict) and isinstance(point.get("cost_coverage"), dict)
        for point in points
    )


def _snapshot_publishes_path_order(namespace: str, payload: Any) -> bool:
    """An old worker must not publish always-empty path edges under a new key.

    Such a worker ignores ``payload_version`` and writes no
    ``path_ordering_basis``; its snapshot is a miss a current worker
    recomputes. Other namespaces pass through.
    """
    if namespace != "observe-agent-graph":
        return True
    return (
        isinstance(payload, dict)
        and payload.get("path_ordering_basis") == AGENT_GRAPH_PATH_ORDERING_BASIS
    )


def _refuse_large_topic(project_id: str, filters: list[dict[str, Any]]) -> None:
    """Before a chart that is read here and now: of a topic with more units
    than a chart reads it raises ``observe_filter.TopicTooLarge``, as
    ``read_or_schedule_exact_snapshot`` does for the charts that are kept."""

    from tracer.services.topics.observe_filter import refuse_too_large

    refuse_too_large(project_id, filters)


def _read_or_refresh_exact_graph(
    *,
    namespace: str,
    identity: dict[str, Any],
    refresh: bool,
    pending_payload: Any,
    organization_id: str | None = None,
    workspace_id: str | None = None,
    schedule_on_miss: bool = True,
    revalidate_open_window: bool = False,
) -> Any:
    """Return immediately while a deduplicated exact refresh runs out of band.

    ``revalidate_open_window`` lets an old open-window hit refresh its own
    identity in the background (see ``read_or_schedule_exact_snapshot``). The
    cache-only probes pass ``not refresh``: an explicit refresh re-calls with
    ``refresh=True`` right after, and a probe claim would make that call find
    its own claim and reconcile it against Temporal.
    """

    if organization_id is not None:
        identity["organization_id"] = str(organization_id)
    if workspace_id is not None:
        identity["workspace_id"] = str(workspace_id)
    metric_id = identity.get("metric_id")
    served = read_or_schedule_exact_snapshot(
        namespace,
        identity,
        refresh=refresh,
        pending_payload=pending_payload,
        schedule_on_miss=schedule_on_miss,
        revalidate_open_window=revalidate_open_window,
        # A stale worker's missing companion is a miss, never a free price
        # or an empty path.
        accept_snapshot=lambda payload: (
            snapshot_names_its_statistic(namespace, metric_id, payload)
            and _snapshot_has_monetary_coverage(namespace, metric_id, payload)
            and _snapshot_publishes_path_order(namespace, payload)
            and _snapshot_reads_exact_window_bounds(namespace, payload)
            and _snapshot_counts_completed_choices(namespace, payload)
            and _snapshot_keeps_coarse_interval(namespace, identity, payload)
            and _snapshot_matches_observe_type(namespace, identity, payload)
            and _snapshot_has_current_version(namespace, payload)
        ),
    )
    return _without_graph_observe_type(
        _without_graph_payload_version(
            _without_exact_bucket_interval(
                _without_eval_choice_denominator(_without_exact_window_bounds(served))
            )
        )
    )


def _pending_graph_payload(metric_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "metric_name": str(metric_id or ""),
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
        "query_refreshing": True,
        **extra,
    }


def _span_identity(row: dict[str, Any]) -> SpanIdentity | None:
    trace_id = str(row.get("trace_id") or "")
    span_id = str(row.get("id") or "")
    start_time = row.get("start_time")
    if not trace_id or not span_id or not isinstance(start_time, datetime):
        return None
    utc_start = (
        start_time.replace(tzinfo=UTC)
        if start_time.tzinfo is None
        else start_time.astimezone(UTC)
    )
    delta = utc_start - datetime(1970, 1, 1, tzinfo=UTC)
    start_us = (
        delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds
    )
    return trace_id, span_id, start_us


def _span_entities(rows: tuple[dict[str, Any], ...]) -> tuple[SpanEntityIdentity, ...]:
    """Return trace-scoped score/logger keys at the external-table boundary."""

    return tuple(
        dict.fromkeys(
            (str(row.get("trace_id")), str(row.get("id")))
            for row in rows
            if row.get("trace_id") and row.get("id")
        )
    )


def _span_identity_dates(identities: tuple[SpanIdentity, ...]) -> tuple[date, ...]:
    """Return exact partition dates for immutable physical span identities."""

    return tuple(
        sorted(
            {
                datetime.fromtimestamp(identity[2] // 1_000_000, tz=UTC).date()
                for identity in identities
            }
        )
    )


def _external_entity_scope(
    entities: tuple[SpanEntityIdentity, ...],
    *,
    entities_param: str,
) -> tuple[str, dict[str, Any]]:
    """Scope logger/score rows without trusting bare span IDs.

    ``tracer_eval_logger`` has no project column and migration 0075 guarantees
    both IDs for span/trace targets. Score rows can be legacy-null, but a bare
    OTel span ID cannot prove trace ownership. Both paths therefore fail closed
    unless the external row carries the trace-scoped pair.
    """

    if not entities:
        return "0 = 1", {}
    predicate = (
        "(NOT isNull(trace_id) AND "
        f"(toString(trace_id), observation_span_id) IN %({entities_param})s)"
    )
    return predicate, {entities_param: entities}


def _finite_trace_span_candidates(
    *,
    analytics: Any,
    sample: GraphCandidateSample,
    project_id: str,
    started: float,
    timeout_cap_ms: int,
) -> tuple[tuple[SpanIdentity, ...], bool, int, int]:
    """Seed a finite identity superset for the sampled traces.

    Scope predicates intentionally belong only to this physical seed.  Every
    caller must replay the returned identities against all physical versions before a
    row can contribute to a graph.
    """

    bounded_sample = _bounded_trace_decoration_sample(sample)
    trace_candidates_truncated = bounded_sample is not sample
    trace_ids = _candidate_trace_ids(bounded_sample)
    if not trace_ids:
        return (), False, 0, 0
    query = """
    SELECT trace_id, id, start_time
    FROM spans
    PREWHERE project_id = toUUID(%(graph_project_id)s)
      AND trace_id IN %(graph_trace_ids)s
      AND start_time >= %(graph_start_date)s
      AND start_time < %(graph_end_date)s
    GROUP BY trace_id, id, start_time
    ORDER BY start_time DESC, id DESC, trace_id DESC
    LIMIT %(graph_entity_limit)s
    """
    identities: list[SpanIdentity] = []
    rows_returned = 0
    query_count = 0
    truncated = trace_candidates_truncated
    for batch_offset in range(0, len(trace_ids), GRAPH_TRACE_ENTITY_BATCH_SIZE):
        trace_batch = trace_ids[
            batch_offset : batch_offset + GRAPH_TRACE_ENTITY_BATCH_SIZE
        ]
        result = analytics.execute_ch_query(
            query,
            {
                "graph_project_id": project_id,
                "graph_trace_ids": trace_batch,
                "graph_start_date": sample.window_start,
                "graph_end_date": sample.window_end,
                "graph_entity_limit": GRAPH_CANDIDATE_LIMIT + 1,
            },
            timeout_ms=_remaining_timeout_ms(started, timeout_cap_ms),
            settings=GRAPH_ENTITY_READ_SETTINGS,
        )
        batch_rows = list(result.data or [])
        query_count += 1
        rows_returned += len(batch_rows)
        truncated = truncated or len(batch_rows) > GRAPH_CANDIDATE_LIMIT
        identities.extend(
            identity
            for row in batch_rows[: GRAPH_CANDIDATE_LIMIT + 1]
            if (identity := _span_identity(row)) is not None
        )

    ordered_identities = sorted(
        dict.fromkeys(identities),
        key=lambda identity: (identity[2], identity[1], identity[0]),
        reverse=True,
    )
    truncated = truncated or len(ordered_identities) > GRAPH_CANDIDATE_LIMIT
    return (
        tuple(ordered_identities[:GRAPH_CANDIDATE_LIMIT]),
        truncated,
        query_count,
        rows_returned,
    )


def _trace_system_metric_query(
    *,
    sample: GraphCandidateSample,
    span_identities: tuple[SpanIdentity, ...],
    interval: str,
    project_id: str,
) -> tuple[str, dict[str, Any]]:
    """Aggregate every live span belonging to a finite candidate trace set."""

    trace_ids = tuple(dict.fromkeys(identity[0] for identity in span_identities))
    if not trace_ids or not span_identities:
        return "", {}
    bucket_fn = BaseQueryBuilder.time_bucket_expr(interval)
    query = f"""
    SELECT
        {bucket_fn}(latest_start_time) AS time_bucket,
        sum(toFloat64(latest_latency_ms)) AS graph_latency_sum,
        count(latest_latency_ms) AS graph_latency_count,
        sum(latest_total_tokens) AS total_tokens,
        sum(latest_cost) AS graph_cost_sum,
        sumIf(latest_cost, latest_cost_flags.1) AS cost_known_subtotal,
        countIf(latest_cost_flags.1) AS known_cost_fact_count,
        countIf(latest_cost_flags.2) AS unknown_cost_fact_count,
        count(latest_cost) AS graph_cost_count,
        count() AS traffic_count,
        sum(latest_prompt_tokens) AS prompt_tokens,
        sum(latest_completion_tokens) AS completion_tokens,
        countIf(upper(latest_status) IN ('ERROR', 'ERRORED', 'FAILED'))
            AS graph_error_count
    FROM (
        SELECT
            id AS grouped_id,
            trace_id AS grouped_trace_id,
            start_time AS latest_start_time,
            argMax(latency_ms, _version) AS latest_latency_ms,
            argMax(tuple(if(attrs_string['fi.usage.contribution'] = 'none', 0, cost), {graph_cost_flags_sql()}), _version) AS latest_cost_state,
            latest_cost_state.1 AS latest_cost,
            latest_cost_state.2 AS latest_cost_flags,
            argMax(total_tokens, _version) AS latest_total_tokens,
            argMax(prompt_tokens, _version) AS latest_prompt_tokens,
            argMax(completion_tokens, _version) AS latest_completion_tokens,
            argMax(status, _version) AS latest_status,
            argMax(is_deleted, _version) AS latest_is_deleted
        FROM spans
        PREWHERE project_id = toUUID(%(graph_project_id)s)
          AND toDate(start_time) IN %(graph_span_dates)s
          AND trace_id IN %(graph_trace_ids)s
          AND id IN %(graph_span_ids)s
        WHERE (
            trace_id,
            id,
            toUnixTimestamp64Micro(start_time)
        ) IN %(graph_span_identities)s
        GROUP BY trace_id, id, start_time
    )
    WHERE latest_is_deleted = 0
      AND latest_start_time >= %(graph_start_date)s
      AND latest_start_time < %(graph_end_date)s
    GROUP BY time_bucket
    ORDER BY time_bucket
    LIMIT %(graph_point_limit)s
    """
    return query, {
        "graph_project_id": project_id,
        "graph_span_dates": _span_identity_dates(span_identities),
        "graph_trace_ids": trace_ids,
        "graph_span_ids": tuple(
            dict.fromkeys(identity[1] for identity in span_identities)
        ),
        "graph_span_identities": span_identities,
        "graph_start_date": sample.window_start,
        "graph_end_date": sample.window_end,
        "graph_point_limit": GRAPH_MAX_POINTS + 1,
    }


def _fetch_trace_system_metrics(
    *,
    analytics: Any,
    sample: GraphCandidateSample,
    project_id: str,
    interval: str,
    started: float,
    timeout_ms: int,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Aggregate all metrics for a finite set of trace candidates once."""

    sample = _bounded_trace_decoration_sample(sample)
    _ensure_point_budget(
        start_date=sample.window_start,
        end_date=sample.window_end,
        interval=interval,
    )
    (
        span_identities,
        span_ids_truncated,
        identity_query_count,
        identity_rows_returned,
    ) = _finite_trace_span_candidates(
        analytics=analytics,
        sample=sample,
        project_id=project_id,
        started=started,
        timeout_cap_ms=timeout_ms,
    )
    bucket_totals: dict[datetime, dict[str, float]] = {}
    metric_query_count = 0
    metric_rows_returned = 0
    for batch_offset in range(0, len(span_identities), GRAPH_SPAN_METRIC_BATCH_SIZE):
        identity_batch = span_identities[
            batch_offset : batch_offset + GRAPH_SPAN_METRIC_BATCH_SIZE
        ]
        query, params = _trace_system_metric_query(
            sample=sample,
            span_identities=identity_batch,
            interval=interval,
            project_id=project_id,
        )
        if not query:
            continue
        result = analytics.execute_ch_query(
            query,
            params,
            timeout_ms=min(timeout_ms, _remaining_timeout_ms(started, timeout_ms)),
            settings=GRAPH_READ_SETTINGS,
        )
        partial_rows = list(result.data or [])
        partial_columns = list(result.columns or [])
        metric_query_count += 1
        metric_rows_returned += len(partial_rows)
        column_indexes = {name: index for index, name in enumerate(partial_columns)}

        def value(
            row: Any,
            name: str,
            default: Any = 0,
            indexes: dict[str, int] = column_indexes,
        ) -> Any:
            if isinstance(row, dict):
                return row.get(name, default)
            index = indexes.get(name)
            return row[index] if index is not None and index < len(row) else default

        for row in partial_rows:
            time_bucket = value(row, "time_bucket", None)
            if not isinstance(time_bucket, (date, datetime)):
                raise AssertionError("trace metric query returned an invalid bucket")
            # ClickHouse returns ``Date`` for calendar buckets such as
            # ``toStartOfMonth`` while hour buckets arrive as ``DateTime``.
            # Normalize both valid wire types before merging metric batches so
            # the exact trace reducer and zero-fill formatter share one key
            # type.  Do not coerce strings/nulls: those still indicate schema
            # drift and must fail before publication.
            time_bucket = BaseQueryBuilder._normalize_timestamp(time_bucket, interval)
            traffic = float(value(row, "traffic_count", 0) or 0)
            totals = bucket_totals.setdefault(
                time_bucket,
                {
                    "latency_sum": 0.0,
                    "latency_count": 0.0,
                    "total_tokens": 0.0,
                    "cost_sum": 0.0,
                    "cost_count": 0.0,
                    "cost_known_subtotal": 0.0,
                    "known_cost_fact_count": 0,
                    "unknown_cost_fact_count": 0,
                    "traffic": 0.0,
                    "prompt_tokens": 0.0,
                    "completion_tokens": 0.0,
                    "error_count": 0.0,
                },
            )
            # Real queries return additive sufficient statistics. The fallback
            # names keep deterministic unit fakes and older shadow evidence
            # readable while exercising the same exact weighted merge.
            totals["latency_sum"] += float(
                value(
                    row,
                    "graph_latency_sum",
                    float(value(row, "avg_latency", 0) or 0) * traffic,
                )
                or 0
            )
            totals["latency_count"] += float(
                value(row, "graph_latency_count", traffic) or 0
            )
            totals["total_tokens"] += float(value(row, "total_tokens", 0) or 0)
            totals["cost_sum"] += float(
                value(
                    row,
                    "graph_cost_sum",
                    float(value(row, "avg_cost", 0) or 0) * traffic,
                )
                or 0
            )
            for field in (
                "cost_known_subtotal",
                "known_cost_fact_count",
                "unknown_cost_fact_count",
            ):
                totals[field] += value(row, field, 0) or 0
            totals["cost_count"] += float(value(row, "graph_cost_count", traffic) or 0)
            totals["traffic"] += traffic
            totals["prompt_tokens"] += float(value(row, "prompt_tokens", 0) or 0)
            totals["completion_tokens"] += float(
                value(row, "completion_tokens", 0) or 0
            )
            totals["error_count"] += float(
                value(
                    row,
                    "graph_error_count",
                    float(value(row, "error_rate", 0) or 0) * traffic / 100.0,
                )
                or 0
            )

    rows: list[dict[str, Any]] = []
    for time_bucket, totals in sorted(bucket_totals.items()):
        traffic = totals["traffic"]
        rows.append(
            {
                "time_bucket": time_bucket,
                "avg_latency": (
                    totals["latency_sum"] / totals["latency_count"]
                    if totals["latency_count"]
                    else 0.0
                ),
                "total_tokens": totals["total_tokens"],
                "avg_cost": (
                    totals["cost_sum"] / totals["cost_count"]
                    if totals["cost_count"]
                    else 0.0
                ),
                "cost_known_subtotal": float(totals["cost_known_subtotal"]),
                "known_cost_fact_count": int(totals["known_cost_fact_count"]),
                "unknown_cost_fact_count": int(totals["unknown_cost_fact_count"]),
                "traffic_count": int(traffic),
                "prompt_tokens": totals["prompt_tokens"],
                "completion_tokens": totals["completion_tokens"],
                "error_rate": (
                    totals["error_count"] * 100.0 / traffic if traffic else 0.0
                ),
            }
        )
    columns = [
        "time_bucket",
        "avg_latency",
        "total_tokens",
        "avg_cost",
        "traffic_count",
        "prompt_tokens",
        "completion_tokens",
        "error_rate",
        "cost_known_subtotal",
        "known_cost_fact_count",
        "unknown_cost_fact_count",
    ]
    if len(rows) > GRAPH_MAX_POINTS:
        raise BoundedGraphReadError("sample_limit")

    formatter = TimeSeriesQueryBuilder(
        project_id=project_id,
        filters=[],
        interval=interval,
    )
    formatter.start_date = sample.window_start
    formatter.end_date = sample.window_end
    metrics = formatter.format_result(rows, columns)
    metadata = _decoration_metadata(
        sample=sample,
        truncated=span_ids_truncated,
        started=started,
        query_count=sample.query_count + identity_query_count + metric_query_count,
        rows_returned=(
            sample.rows_returned + identity_rows_returned + metric_rows_returned
        ),
    )
    if metadata.get("query_status") == "degraded":
        metrics = {key: [] for key in metrics}
    return metrics, metadata


def _fetch_trace_system_metric_graph(
    *,
    analytics: Any,
    sample: GraphCandidateSample,
    project_id: str,
    interval: str,
    metric_id: str,
    started: float,
    timeout_ms: int,
) -> dict[str, Any]:
    """Preserve trace-graph semantics by aggregating all child spans."""

    metrics, metadata = _fetch_trace_system_metrics(
        analytics=analytics,
        sample=sample,
        project_id=project_id,
        interval=interval,
        started=started,
        timeout_ms=timeout_ms,
    )
    response = format_system_metric_graph(metrics, metric_id)
    response.update(metadata)
    return enforce_exact_graph_data_contract(response)


def _hours_holding_deleted_spans(
    *,
    analytics: Any,
    builder: TimeSeriesQueryBuilder,
    timeout_ms: int,
) -> tuple[datetime, ...]:
    """The hours of an unfiltered graph to read from the latest live spans.

    The hourly states count a deleted span, and a moved one at both its old and
    its new hour (``hourly_aggregate_states``). A look that fails or runs out of
    time leaves the graph on the states alone, as approximate as its payload
    says, instead of failing it.
    """

    query, params = builder.build_deleted_hours_query()
    cap_ms = max(1, min(int(timeout_ms), _DELETED_HOURS_QUERY_MS))
    try:
        # The server holds this one to its cap: ``timeout_ms`` alone does not
        # stop an application read.
        result = analytics.execute_ch_query(
            query,
            params,
            timeout_ms=cap_ms,
            settings=GRAPH_READ_SETTINGS,
            server_execution_cap_ms=cap_ms,
        )
    except _GRAPH_SEED_PROBE_ERRORS as exc:
        logger.warning(
            "graph_deleted_hours_unavailable",
            error_type=type(exc).__name__,
        )
        return ()
    if not _DELETED_HOURS_RESULT_COLUMNS.issubset(result.columns or ()):
        logger.warning("graph_deleted_hours_unavailable", error_type="result_shape")
        return ()
    return hours_to_replay(result.data or ())


def _rollup_with_hours_replayed(
    *,
    analytics: Any,
    builder: TimeSeriesQueryBuilder,
    exact_hours: tuple[datetime, ...],
    timeout_ms: int,
) -> Any | None:
    """The unfiltered graph with ``exact_hours`` read from the latest live spans.

    Unlike the hourly states, those hours cost what they hold, so the server is
    held to ``timeout_ms``. ``None`` where the read fails or runs out of it: the
    caller then reads the states alone.
    """

    builder.exact_hours = exact_hours
    query, params = builder.build()
    try:
        return analytics.execute_ch_query(
            query,
            params,
            timeout_ms=timeout_ms,
            settings=GRAPH_READ_SETTINGS,
            server_execution_cap_ms=timeout_ms,
        )
    except _GRAPH_SEED_PROBE_ERRORS as exc:
        logger.warning(
            "graph_deleted_hours_replay_unavailable",
            hours=len(exact_hours),
            error_type=type(exc).__name__,
        )
        return None


def _root_traffic_query(
    *, project_id: str, interval: str, start_date: datetime, end_date: datetime
) -> tuple[str, dict[str, Any]]:
    """The traces that began in each bucket of an unfiltered window.

    Hourly states have no parent dimension. With no membership filters, read
    just the root projection's scalar columns in the output window; do not scan
    children or materialize money/Maps. The other columns are 0: only the
    traffic of the answer is used.
    """

    query = f"""
            SELECT
                {BaseQueryBuilder.time_bucket_expr(interval)}(start_time) AS time_bucket,
                0 AS avg_latency,
                0 AS total_tokens,
                0 AS avg_cost,
                uniqExact(trace_id) AS traffic_count,
                0 AS prompt_tokens,
                0 AS completion_tokens,
                0 AS error_rate
            FROM spans
            PREWHERE project_id = toUUID(%(project_id)s)
              AND start_time >= %(start_date)s
              AND start_time < %(end_date)s
            WHERE is_deleted = 0
              AND (parent_span_id IS NULL OR parent_span_id = '')
            GROUP BY time_bucket
            ORDER BY time_bucket
            """
    return query, {
        "project_id": project_id,
        "start_date": start_date,
        "end_date": end_date,
    }


def _trace_traffic_beside_rollup(
    *, analytics: Any, builder: TimeSeriesQueryBuilder, started: float, wall_ms: int
) -> tuple[list[dict[str, Any]], int]:
    """The bars of a trace graph whose line comes from the hourly states, and
    the number of reads they took.

    Those count spans, so the traces are read beside them. The line waits for
    this read, so it is costed first, as the Traffic chart's is, and the server
    stops it at ``_TRACE_COUNT_QUERY_MS``. Where it does not fit or fails the
    bars have no value; the line stands.
    """

    assert builder.start_date is not None and builder.end_date is not None
    query, params = _root_traffic_query(
        project_id=str(builder.project_id),
        interval=builder.interval,
        start_date=builder.start_date,
        end_date=builder.end_date,
    )
    rows: list[Any] = []
    fill: int | None = None
    query_count = 0
    try:
        estimated_rows = estimate_raw_graph_scan_rows(
            analytics=analytics,
            project_id=str(builder.project_id),
            scan_start=builder.start_date,
            scan_end=builder.end_date,
            timeout_ms=_remaining_timeout_ms(
                started, _TRACE_COUNT_QUERY_MS, wall_deadline_ms=wall_ms
            ),
            root_only=True,
        )
        timeout_ms = _remaining_timeout_ms(
            started, _TRACE_COUNT_QUERY_MS, wall_deadline_ms=wall_ms
        )
        if raw_graph_scan_fits_wall(estimated_rows, remaining_ms=timeout_ms):
            query_count = 1
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=timeout_ms,
                settings=GRAPH_READ_SETTINGS,
                server_execution_cap_ms=timeout_ms,
            )
            rows = list(result.data or [])
            _require_rollup_result_shape(
                rows,
                list(result.columns or []),
                expected_columns=_TRACE_ROLLUP_RESULT_COLUMNS,
            )
            fill = 0
    except (*_GRAPH_SEED_PROBE_ERRORS, BoundedGraphReadError) as exc:
        logger.warning("graph_trace_count_unavailable", error_type=type(exc).__name__)
        rows = []
    traffic = builder.format_time_series(
        rows=[
            (row["time_bucket"], row["traffic_count"])
            if isinstance(row, dict)
            else (row[0], row[4])
            for row in rows
        ],
        columns=["time_bucket", "traffic"],
        interval=builder.interval,
        start_date=builder.start_date,
        end_date=builder.end_date,
        fill=fill,
    )
    return traffic, query_count


def _fetch_rollup_system_metric_graph(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    metric_id: str,
    observe_type: str,
    timeout_ms: int,
) -> dict[str, Any]:
    """Serve the main-compatible date-only system graph in one request.

    ``spans``'s own hourly aggregate states are the fast path for an empty
    filter set or a positive date window. Relational, attribute,
    complement-datetime, eval, and annotation filters are handled by the
    bounded candidate dispatcher.
    """

    started = monotonic()
    # Bind the normalized window explicitly and pass no filters to the query
    # builder. This is a physical-source invariant: even if the general
    # builder learns another filter shape later, this interactive route can
    # only emit the bounded aggregate-state query and can never fall back to
    # an unbounded per-row ``spans`` scan.
    start_date, end_date = BaseQueryBuilder.parse_time_range(filters, strict=True)
    if start_date is not None and end_date is not None:
        interval = long_window_interval(interval, start_date, end_date)
    builder = TimeSeriesQueryBuilder(
        project_id=project_id,
        filters=[],
        interval=interval,
        observe_type=observe_type,
        start_date=start_date,
        end_date=end_date,
    )
    query, params = builder.build()
    interactive_deadline_ms = max(
        1,
        min(int(timeout_ms), GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS),
    )
    if start_date is not None and end_date is not None and start_date >= end_date:
        rows: list[Any] = []
        columns: list[str] = []
        query_count = 0
    else:
        exact_hours = _hours_holding_deleted_spans(
            analytics=analytics,
            builder=builder,
            timeout_ms=interactive_deadline_ms // 4,
        )
        query_count = 1
        result = None
        if exact_hours:
            # At most half the wall, so the states alone can still be read.
            result = _rollup_with_hours_replayed(
                analytics=analytics,
                builder=builder,
                exact_hours=exact_hours,
                timeout_ms=_remaining_timeout_ms(
                    started,
                    max(1, interactive_deadline_ms // 2),
                    wall_deadline_ms=interactive_deadline_ms,
                ),
            )
            query_count += 1
        if result is None:
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=_remaining_timeout_ms(
                    started,
                    interactive_deadline_ms,
                    wall_deadline_ms=interactive_deadline_ms,
                ),
                settings=GRAPH_READ_SETTINGS,
            )
            query_count += 1
        rows = list(result.data or [])
        columns = list(result.columns or [])
        _require_rollup_result_shape(
            rows,
            columns,
            expected_columns=_TRACE_ROLLUP_RESULT_COLUMNS,
        )
    metrics = builder.format_result(rows, columns, gaps=True)
    if observe_type == "trace" and query_count:
        metrics["traffic"], traffic_query_count = _trace_traffic_beside_rollup(
            analytics=analytics,
            builder=builder,
            started=started,
            wall_ms=interactive_deadline_ms,
        )
        query_count += traffic_query_count
    response = format_system_metric_graph(metrics, metric_id)
    response.update(
        _complete_metadata(
            started=started,
            query_count=query_count,
            rows_returned=len(rows),
        )
    )
    response.update(
        {
            # ``spans``'s aggregate projections are built per physical part,
            # with no latest-version reduction: unmerged versions are counted,
            # and so are deleted spans in hours the replay could not take. No
            # series on this route is proven latest-live, so none is
            # published as exact.
            "query_provenance": "materialized_rollup",
            "query_exact": False,
        }
    )
    return enforce_exact_graph_data_contract(response)


def _fetch_direct_raw_system_metric_graph(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    metric_id: str,
    observe_type: str,
    timeout_ms: int,
    seed: tuple[_GraphRawTraceCandidate | None, int] | None = None,
) -> dict[str, Any]:
    """Run one complete bounded graph statement (latest-state for cost).

    ``seed`` hands over a candidate the caller has already probed, with the
    number of probes it spent. The interactive route probes before it decides
    which lane runs this statement, so passing the result through keeps one
    request to one set of probes. The background worker passes nothing and
    probes here exactly as it always has.
    """

    started = monotonic()
    if observe_type == "trace":
        # Both lanes and the snapshot's identity name the topic a Trace list is
        # opened on; the statement is of its traces.
        filters = _with_topic_units(project_id, filters, started, timeout_ms)
    filters = _trace_traffic_filters(
        filters,
        metric_id=metric_id,
        observe_type=observe_type,
    )
    root_traffic_only = str(
        metric_id or ""
    ).strip().lower() == "traffic" and _active_filters(filters) == [
        _TRACE_TRAFFIC_ROOT_FILTER
    ]
    start_date, end_date = BaseQueryBuilder.parse_time_range(filters, strict=True)
    if start_date is None or end_date is None:
        raise ValueError("filtered graph requires a bounded time range")
    interval = _validated_raw_graph_interval(
        interval=interval,
        start_date=start_date,
        end_date=end_date,
    )
    seed_candidate: _GraphRawTraceCandidate | None = None
    seed_probe_count = 0
    shard_cluster = settings.DASHBOARD_TRACE_REPLICA_SHARD_CLUSTER
    # Seed admission is a cost decision taken from ClickHouse estimates, not a
    # deployment topology decision: a single-node install pays the same
    # full-window scan a sharded one does. The builder still renders the
    # topology-appropriate source and set operator for the selected candidate.
    # Where the seed was already live the wall plays no part in admission, so
    # the gate stays exactly what that install runs. On the single-node path a
    # wall too short to leave the main read a real floor is not probed at all:
    # timeout_ms is the wall the caller already resolved and almost nothing has
    # elapsed here, so the gate is a stated threshold rather than a racing one.
    seed_wall_admits = bool(shard_cluster) or (
        int(timeout_ms) >= _GRAPH_SEED_SINGLE_NODE_MIN_WALL_MS
    )
    if seed is not None:
        seed_candidate, seed_probe_count = seed
    elif start_date < end_date and observe_type == "trace" and seed_wall_admits:
        seed_candidate, seed_probe_count = _select_raw_trace_seed_candidate(
            analytics=analytics,
            project_id=project_id,
            filters=filters,
            start_date=start_date,
            end_date=end_date,
            timeout_ms=timeout_ms,
        )
    builder = TimeSeriesQueryBuilder(
        project_id=project_id,
        filters=filters,
        interval=interval,
        exact_snapshot=True,
        resolve_span_versions=str(metric_id or "").strip().lower() == "cost",
        raw_replica_shard_cluster=shard_cluster,
        raw_replica_shard_count=settings.DASHBOARD_TRACE_REPLICA_SHARD_COUNT,
        observe_type=observe_type,
        start_date=start_date,
        end_date=end_date,
        annotation_label_ids=_annotation_label_ids_for_filters(project_id, filters),
        raw_trace_candidate_predicate=(
            seed_candidate.predicate if seed_candidate is not None else ""
        ),
        raw_trace_candidate_params=(
            seed_candidate.params if seed_candidate is not None else None
        ),
        raw_trace_candidate_unbounded_end=(
            seed_candidate.unbounded_end if seed_candidate is not None else False
        ),
        metric_id=metric_id,
    )
    empty_window = start_date >= end_date
    if empty_window:
        rows: list[Any] = []
        columns: list[str] = []
        query_count = 0
    else:
        if root_traffic_only:
            query, params = _root_traffic_query(
                project_id=project_id,
                interval=interval,
                start_date=start_date,
                end_date=end_date,
            )
        else:
            query, params = builder.build()
        elapsed_ms = int((monotonic() - started) * 1000)
        # On the single-node path, where this surface issued no probe at all
        # before, probe spend never shrinks the main statement below the wall
        # minus the probe budget: optional pruning cannot hand the real read a
        # 1 ms timeout. The launch threshold above keeps that floor at
        # _GRAPH_SEED_ESTIMATE_WALL_MS or more, since a wall short enough for
        # the floor to collapse toward 25 ms is never probed. On the
        # interactive route this kwarg is re-clamped per statement by
        # _DeadlineBoundGraphAnalytics, so the floor is an upper bound there
        # rather than the value the service sees; it is the value the service
        # sees on the unwrapped background lane. Where the seed was already
        # live the schedule and this kwarg stay exactly what that install runs
        # today - the plain remainder - so un-gating moves nothing there.
        seed_probe_floor_ms = (
            int(timeout_ms) - _graph_seed_probe_budget_ms(timeout_ms)
            if seed_probe_count and not shard_cluster
            else 1
        )
        try:
            result = analytics.execute_ch_query(
                query,
                params,
                timeout_ms=max(1, seed_probe_floor_ms, int(timeout_ms) - elapsed_ms),
                settings=GRAPH_READ_SETTINGS,
            )
        except Exception as exc:
            if not is_skill_replay_overflow(exc):
                raise
            # A larger wall (or the background lane) cannot change a key cap.
            raise BoundedGraphReadError("runtime_read_too_large") from exc
        rows = list(result.data or [])
        columns = list(result.columns or [])
        expected_columns = _TRACE_ROLLUP_RESULT_COLUMNS
        derived_output_column = DERIVED_ATTRIBUTE_METRIC_OUTPUT_COLUMNS.get(
            str(metric_id or "").strip().lower()
        )
        if derived_output_column is not None:
            expected_columns = expected_columns | {derived_output_column}
        _require_rollup_result_shape(
            rows,
            columns,
            expected_columns=expected_columns,
        )
        query_count = seed_probe_count + 1
    response = format_system_metric_graph(
        builder.format_result(rows, columns, gaps=True),
        metric_id,
    )
    response.update(
        _complete_metadata(
            started=started,
            query_count=query_count,
            rows_returned=len(rows),
        )
    )
    response.update(
        {
            # The full bounded window is read without sampling, but physical
            # ReplacingMergeTree versions are intentionally not collapsed on
            # this latency-critical path, except for monetary series. Monetary
            # coverage is separate from the existing scan-provenance contract.
            "query_provenance": (
                "exact_snapshot" if empty_window else "bounded_candidates"
            ),
            "query_exact": empty_window,
        }
    )
    return enforce_exact_graph_data_contract(response)


@dataclass(frozen=True)
class _GraphReadUnaffordable:
    """This statement is not admitted to the interactive wall.

    ``estimated_rows`` is the index's own answer, carried forward because the
    next question - whether the BACKGROUND wall can absorb it either - is the
    same arithmetic against a different deadline, and asking it once from one
    probe is cheaper and more honest than probing again.

    ``None`` means the read could not be costed at all. That is a reason to
    schedule, never a reason to issue the statement inline and never on its own
    a reason to refuse: an uncosted read goes to the bounded worker, which can
    survive being wrong about it.

    ``raw_log_marks`` is the granule count of a statement that parses raw_log,
    carried for the same reason: the background wall is costed with it too.
    """

    estimated_rows: int | None
    raw_log_marks: int | None = None


def _affordable_raw_graph_seed(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    observe_type: str,
    interactive_deadline_ms: int,
) -> tuple[_GraphRawTraceCandidate | None, int] | _GraphReadUnaffordable | None:
    """Decide, before the statement, whether this wall can run it at all.

    Three outcomes, in the order the evidence arrives:

    * the unseeded scan fits the wall - return ``None``, which is the read
      path's own word for "no decision taken here". It then probes and seeds
      for optional pruning exactly as it does today, because a read that fits
      is still worth making faster and this function has not looked;
    * it does not fit, but a compiler-proven positive witness is selective
      enough to be admitted - return that candidate with the probes it cost,
      so the statement issues with its trace-ID set, reads a fraction of the
      window, and never pays for the same probes twice;
    * it does not fit, or could not be costed at all, and no candidate is
      admitted - return the unaffordable sentinel. Spending the wall to prove
      what the index already said, and publishing nothing, is what this
      function exists to stop; and a read nobody could cost is the one least
      safe to issue on the wall that cannot survive being wrong about it.

    Both probes read part metadata and no parts. They are charged to the same
    request deadline the statement is, so one request stays on one budget.
    """

    start_date, end_date = BaseQueryBuilder.parse_time_range(filters, strict=True)
    scan_window = raw_graph_scan_window(start_date, end_date)
    if scan_window is None:
        return None
    root_traffic_only = _active_filters(filters) == [_TRACE_TRAFFIC_ROOT_FILTER]
    # raw_graph_scan_window returned a window, so both dates are set.
    if root_traffic_only and start_date is not None and end_date is not None:
        scan_window = (start_date, end_date)
    # Refuse a series the graph contract cannot carry before routing it: a
    # scheduled request would otherwise wait for a worker that raises the
    # identical refusal.
    _validated_raw_graph_interval(
        interval=interval,
        start_date=start_date,
        end_date=end_date,
    )
    parses_raw_log = _graph_parses_raw_log(filters)
    estimated_rows: int | None = None
    raw_log_marks: int | None = None
    try:
        if parses_raw_log:
            estimate = estimate_raw_log_graph_scan(
                analytics=analytics,
                project_id=project_id,
                scan_start=scan_window[0],
                scan_end=scan_window[1],
                timeout_ms=analytics.remaining_read_ms(interactive_deadline_ms),
            )
            if estimate is not None:
                estimated_rows, raw_log_marks = estimate
        else:
            estimated_rows = estimate_raw_graph_scan_rows(
                analytics=analytics,
                project_id=project_id,
                scan_start=scan_window[0],
                scan_end=scan_window[1],
                timeout_ms=analytics.remaining_read_ms(interactive_deadline_ms),
                **({"root_only": True} if root_traffic_only else {}),
            )
        if raw_graph_scan_fits_wall(
            estimated_rows,
            remaining_ms=analytics.remaining_read_ms(interactive_deadline_ms),
            raw_log_marks=raw_log_marks,
        ):
            return None
        if observe_type != "trace" or parses_raw_log:
            # A span graph compiles no trace-ID witness, so there is no second
            # lever to try: the window is the read. A raw_log parse has none
            # either: a witness narrows spans, not the granules they share, and
            # a seed admits up to _GRAPH_SEED_MAX_ESTIMATED_MARKS of them.
            return _GraphReadUnaffordable(estimated_rows, raw_log_marks)
        seed_candidate, seed_probe_count = _select_raw_trace_seed_candidate(
            analytics=analytics,
            project_id=project_id,
            filters=filters,
            start_date=start_date,
            end_date=end_date,
            timeout_ms=analytics.remaining_read_ms(interactive_deadline_ms),
        )
    except ReadDeadlineExceeded:
        # The request wall is already gone. That is the plainest possible
        # proof that this statement cannot run on it.
        return _GraphReadUnaffordable(estimated_rows, raw_log_marks)
    if seed_candidate is None:
        return _GraphReadUnaffordable(estimated_rows)
    return seed_candidate, seed_probe_count


def _schedule_unaffordable_graph_read(
    *,
    metric_id: str,
    verdict: _GraphReadUnaffordable,
    identity: dict[str, Any],
    pending_payload: dict[str, Any],
    refresh: bool,
    organization_id: str | None,
    workspace_id: str | None,
    namespace: str = "observe-system-graph",
    fits_wall: Any = raw_graph_scan_fits_wall,
) -> dict[str, Any]:
    """Hand a read the interactive wall cannot run to the background lane.

    ``namespace`` is the exact-refresh lane the worker dispatches on and
    ``fits_wall`` the affordability rule for the statement that lane runs;
    the defaults are the raw filtered graph's; the users graph and the eval and
    annotation charts pass their own.

    The background lane is a wider wall, not an unbounded one, so the same
    arithmetic is asked again against the deadline the worker would actually
    have. Only a scan the index PROVES will outlast ``GRAPH_BACKGROUND_WALL_MS``
    too is refused outright; a read that could not be costed is scheduled,
    because the worker's wall is exactly the place an unknown read belongs and
    the worker costs it again there against its own deadline.

    Scheduling never re-enqueues behind a failed refresh: ``refresh`` is the
    user's own flag, so a cold miss schedules once, a poll after a failed
    refresh gets that sanitized failed envelope back from the cache without
    starting a second full-window scan, and an explicit user refresh is what
    retries. The worker's own cost gate then makes an unaffordable read
    terminal in one attempt rather than in one attempt per poll.
    """

    unaffordable = BoundedGraphReadError("read_budget_exceeded", retryable=True)
    # Unknown is not "too big": it is "not costed here". Route it to the wider
    # wall rather than refusing a read that may well fit. A raw_log parse is
    # priced by its granules on this wall as on the interactive one.
    raw_log_cost = (
        {}
        if verdict.raw_log_marks is None
        else {"raw_log_marks": verdict.raw_log_marks}
    )
    schedulable = verdict.estimated_rows is None or fits_wall(
        verdict.estimated_rows,
        remaining_ms=GRAPH_WALL_DEADLINE_MS,
        **raw_log_cost,
    )
    if organization_id and schedulable:
        try:
            scheduled = _read_or_refresh_exact_graph(
                namespace=namespace,
                identity=dict(identity),
                refresh=refresh,
                pending_payload=pending_payload,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
            if not (
                isinstance(scheduled, dict)
                and scheduled.get("query_refresh_failed") is True
                and scheduled.get("query_status") != "complete"
            ):
                return scheduled
            # The worker has already tried this read and could not finish it,
            # and the cache is right not to re-enqueue it on a poll. What it
            # hands back is a PENDING envelope carrying that failure, and the
            # browser polls a pending envelope - so returning it would be a
            # spinner the cache can never complete. An explicit user refresh
            # still retries; until then this read has a terminal answer and
            # the user is owed it.
            logger.info("graph_unaffordable_refresh_already_failed")
        except Exception:
            # Cache/worker transport availability must not turn a routing
            # decision into a raw API exception.
            logger.info("graph_unaffordable_schedule_unavailable", exc_info=True)
    # Either there is no background lane to hand this read to, or no wall the
    # product owns is wide enough for it. The index has already proved the
    # read cannot complete, so returning the degraded payload now rather than
    # in thirty seconds costs the user nothing and costs the cluster one
    # full-window scan - or one per poll - less.
    return degraded_graph_response(
        metric_id,
        unaffordable,
        provenance="read_cost_gate",
    )


class _BackgroundWallGraphAnalytics:
    """Charge the worker's probes to the worker's own wall.

    The interactive wrapper cannot be reused here: it clamps every statement to
    ``GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS``, which is the wall the background lane
    exists to escape. This one adds the single method the cost gate needs -
    ``remaining_read_ms`` against ``GRAPH_BACKGROUND_WALL_MS`` - and delegates
    everything else, statements included, untouched.
    """

    def __init__(self, delegate: Any, deadline: ReadDeadline) -> None:
        self._delegate = delegate
        self._deadline = deadline

    def remaining_read_ms(self, cap_ms: int) -> int:
        return self._deadline.remaining_ms(cap_ms)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


def fetch_background_raw_system_metric_graph(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    metric_id: str,
    observe_type: str,
) -> dict[str, Any]:
    """Run one filtered graph statement on the BACKGROUND wall, cost-gated.

    The interactive gate removed the unbounded read from one door. This closes
    the other: the worker entered the identical raw statement with no cost check
    at all, and its own seed probe swallows a failure and issues the unseeded
    full-window read - the production defect, wearing the worker's wall instead
    of the browser's. Gating here rather than at any caller covers EVERY way the
    worker is reached: the cold-miss schedule, the front-door explicit refresh
    (which is not costed before it enqueues), and the post-failure schedule.

    The background wall is wide, not infinite. A read the index PROVES it cannot
    absorb raises instead of running, which the refresh activity turns into a
    sanitized failed state - one attempt, terminal - rather than 180 s of scan
    that publishes nothing and is asked for again on the next poll.

    A read that could not be costed is a different case and runs here. "Absence
    of proof means schedule" has to end somewhere, and this is where it ends:
    the worker is the lane an uncosted read was scheduled to, its wall is
    bounded, and a read that outlasts it costs one deduplicated attempt and a
    terminal state - not a user's whole request, and not a scan per poll. What
    the principle forbids is issuing an uncosted read on the wall that cannot
    survive being wrong about it, and that wall is the interactive one.

    The probes are charged to the same 180 s deadline the statement is, so the
    statement's own budget is the remainder: a few hundred milliseconds of
    metadata reads, stated rather than hidden.
    """

    filters = _trace_traffic_filters(
        filters,
        metric_id=metric_id,
        observe_type=observe_type,
    )
    bounded_analytics = _BackgroundWallGraphAnalytics(
        analytics,
        ReadDeadline.start(GRAPH_WALL_DEADLINE_MS),
    )
    seed = _affordable_raw_graph_seed(
        analytics=bounded_analytics,
        project_id=project_id,
        filters=filters,
        interval=interval,
        observe_type=observe_type,
        interactive_deadline_ms=GRAPH_WALL_DEADLINE_MS,
    )
    if isinstance(seed, _GraphReadUnaffordable):
        if seed.estimated_rows is not None:
            logger.info(
                "graph_background_read_refused_by_cost_gate",
                estimated_rows=int(seed.estimated_rows),
                raw_log_marks=seed.raw_log_marks,
            )
            raise BoundedGraphReadError("read_budget_exceeded", retryable=True)
        # Uncosted, and no admitted witness. Run it unseeded on this bounded
        # wall without paying for the probes a second time.
        logger.info("graph_background_read_uncosted_on_bounded_wall")
        seed = (None, 0)
    return _fetch_direct_raw_system_metric_graph(
        analytics=bounded_analytics,
        project_id=project_id,
        filters=filters,
        interval=interval,
        metric_id=metric_id,
        observe_type=observe_type,
        timeout_ms=bounded_analytics.remaining_read_ms(GRAPH_WALL_DEADLINE_MS),
        seed=seed,
    )


# Every call here is a system metric; a blank id publishes latency.
@stamps_metric_statistic("trace", lambda call: call.get("metric_id") or "")
def fetch_system_metric_graph_ch(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    metric_id: str,
    observe_type: str = "trace",
    timeout_ms: int = GRAPH_QUERY_TIMEOUT_MS,
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Read an unfiltered rollup or an exact synchronous filtered graph.

    An unfiltered LATENCY request is the exception to the rollup: it takes
    the filtered path below with its empty filter set. The rollup reads
    ``spans``'s hourly aggregate states, which hold latency only as t-digest
    states over every physically inserted row; they carry no latency sum, so
    they cannot publish the mean the filtered path publishes. On the exact
    path a chart with no filter equals the same chart with a filter that
    matches every span, and its Traffic bars come from the same statement.
    Cost also takes the bounded path: hourly states do not carry monetary
    coverage or latest winners. Trace Traffic also uses the bounded path:
    hourly states count spans, not roots. Span Traffic and other metrics keep
    the rollup, with its known over-count of re-versioned rows; the hours that
    hold a deleted span are read from the latest live spans instead.
    """

    project_id = _validated_project_id(project_id)
    filters = list(filters or [])
    normalized_observe_type = str(observe_type or "trace").strip().lower()
    if normalized_observe_type not in {"trace", "span"}:
        raise ValueError("observe_type must be trace or span")
    bookmarks, timeout_ms = resolve_graph_bookmarks(
        project_id, filters, normalized_observe_type, timeout_ms
    )
    # Scope before route selection and cache identity construction. Old
    # span-grained snapshots must not satisfy a root-grained Traffic request;
    # existing workers understand this private leaf during rolling deploys.
    filters = _trace_traffic_filters(
        filters,
        metric_id=metric_id,
        observe_type=normalized_observe_type,
    )
    # Hourly states contain neither current-row cost flags nor attribute-derived
    # metrics (TTFT, agent talk %). Route those through the bounded/cached path.
    if (
        not _active_filters(filters)
        and not publishes_latency("trace", metric_id)
        and str(metric_id or "").strip().lower() not in _RAW_ONLY_SYSTEM_METRICS
    ):
        if not bool(getattr(analytics, "supports_per_query_read_settings", True)):
            return degraded_graph_response(
                str(metric_id or ""),
                BoundedGraphReadError("query_failed", retryable=True),
                provenance="server_read_policy_unavailable",
            )
        return _fetch_rollup_system_metric_graph(
            analytics=analytics,
            project_id=project_id,
            filters=filters,
            interval=interval,
            metric_id=str(metric_id or ""),
            observe_type=normalized_observe_type,
            timeout_ms=timeout_ms,
        )
    bounded_time_range = BaseQueryBuilder.analyze_bounded_datetime_filters(
        filters,
        strict=True,
    )
    if bounded_time_range.empty:
        return _fetch_direct_raw_system_metric_graph(
            analytics=analytics,
            project_id=project_id,
            filters=bookmarks.expand(filters),
            interval=interval,
            metric_id=str(metric_id or ""),
            observe_type=normalized_observe_type,
            timeout_ms=timeout_ms,
        )
    # Observe charts are interactive. Compile all filters into one raw physical
    # spans scan and fold trace membership in ClickHouse, instead of running the
    # serial candidate/classifier/replay reader. A cache-only probe prevents a
    # running heavy refresh from being duplicated by every browser poll. True
    # cold misses still try the direct path first; only a proven read-budget
    # failure is handed to the existing deduplicated background worker.
    identity = {
        "project_id": project_id,
        "filters": filters,
        "interval": interval,
        "metric_id": str(metric_id or ""),
        "observe_type": normalized_observe_type,
        **bookmarks.identity_fields,
        "payload_version": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    }
    pending_payload = _pending_graph_payload(str(metric_id or ""))
    cached = _read_or_refresh_exact_graph(
        namespace="observe-system-graph",
        identity=dict(identity),
        refresh=False,
        pending_payload=pending_payload,
        organization_id=organization_id,
        workspace_id=workspace_id,
        schedule_on_miss=False,
        revalidate_open_window=not refresh,
    )
    if (
        isinstance(cached, dict)
        and cached.get("query_status") == "complete"
        and graph_payload_is_publishable(cached, allow_sampled=False)
    ):
        if refresh and organization_id:
            return _read_or_refresh_exact_graph(
                namespace="observe-system-graph",
                identity=dict(identity),
                refresh=True,
                pending_payload=pending_payload,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
        return cached
    if isinstance(cached, dict) and cached.get("query_refreshing") is True:
        return cached
    if refresh and organization_id:
        return _read_or_refresh_exact_graph(
            namespace="observe-system-graph",
            identity=dict(identity),
            refresh=True,
            pending_payload=pending_payload,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )

    interactive_deadline_ms = min(
        int(timeout_ms),
        GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
    )
    if interactive_deadline_ms <= 0:
        raise ValueError("graph timeout must be positive")
    bounded_analytics = _DeadlineBoundGraphAnalytics(
        analytics,
        ReadDeadline.start(interactive_deadline_ms),
    )
    seed = _affordable_raw_graph_seed(
        analytics=bounded_analytics,
        project_id=project_id,
        filters=filters,
        interval=interval,
        observe_type=normalized_observe_type,
        interactive_deadline_ms=interactive_deadline_ms,
    )
    if isinstance(seed, _GraphReadUnaffordable):
        # Nothing ran in the foreground, so the background worker - which owns
        # the same statement under GRAPH_BACKGROUND_WALL_MS instead of this
        # interactive wall - is its first and only execution.
        return _schedule_unaffordable_graph_read(
            metric_id=str(metric_id or ""),
            verdict=seed,
            identity=identity,
            pending_payload=pending_payload,
            refresh=refresh,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
    try:
        response = _fetch_direct_raw_system_metric_graph(
            analytics=bounded_analytics,
            project_id=project_id,
            filters=bookmarks.expand(filters),
            interval=interval,
            metric_id=str(metric_id or ""),
            observe_type=normalized_observe_type,
            timeout_ms=interactive_deadline_ms,
            seed=seed,
        )
        return response
    except ExactGraphReadError as exc:
        degraded = degraded_graph_response(
            str(metric_id or ""), exc, provenance="bounded_candidates"
        )
    except Exception as exc:
        if not (is_read_budget_error(exc) or is_clickhouse_query_error(exc)):
            raise
        degraded = degraded_graph_response(
            str(metric_id or ""), exc, provenance="bounded_candidates"
        )
    if organization_id:
        try:
            return _read_or_refresh_exact_graph(
                namespace="observe-system-graph",
                identity=dict(identity),
                refresh=True,
                pending_payload=pending_payload,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
        except Exception:
            # The direct failure is already sanitized. Cache/worker transport
            # availability must not turn it into a raw API exception.
            return degraded
    return degraded


def fetch_agent_graph_ch(
    *,
    project_id: str,
    filters: list[dict[str, Any]],
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
    observe_type: str = "trace",
) -> dict[str, Any]:
    """Read or schedule one exact Agent Graph snapshot.

    Agent topology is an aggregation, not a list.  A cold request therefore
    returns an explicit non-renderable pending envelope; a manual refresh keeps
    the last fully exact snapshot visible until its atomic replacement lands.
    ``observe_type`` is the grain of the grid the filters come from.
    """

    project_id = _validated_project_id(project_id)
    normalized_filters = list(filters or [])
    identity: dict[str, Any] = {
        "project_id": project_id,
        "filters": normalized_filters,
        "payload_version": AGENT_GRAPH_PAYLOAD_VERSION,
    }
    # Only span grain is keyed, so every Traces-tab identity stays unchanged.
    if observe_type == "span":
        identity["observe_type"] = "span"
        bookmarks, _ = resolve_graph_bookmarks(
            project_id,
            normalized_filters,
            observe_type,
            GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
        )
        identity.update(bookmarks.identity_fields)
    return _read_or_refresh_exact_graph(
        namespace="observe-agent-graph",
        identity=identity,
        refresh=bool(refresh),
        pending_payload={
            "nodes": [],
            "edges": [],
            "path_edges": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
            "query_refreshing": True,
        },
        organization_id=organization_id,
        workspace_id=workspace_id,
        # The toolbar window is hour-stable, so a revisit replays this
        # identity: an old open-window hit is served and refreshed in the
        # background. An explicit refresh already schedules.
        revalidate_open_window=not refresh,
    )


def fetch_all_system_metrics_ch(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    timeout_ms: int = GRAPH_QUERY_TIMEOUT_MS,
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Read the complete exact project-chart metric bundle synchronously."""

    del refresh, organization_id, workspace_id
    project_id = _validated_project_id(project_id)
    filters = list(filters or [])
    interactive_deadline_ms = min(
        int(timeout_ms),
        GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
    )
    if interactive_deadline_ms <= 0:
        raise ValueError("graph timeout must be positive")
    bounded_analytics = _DeadlineBoundGraphAnalytics(
        analytics,
        ReadDeadline.start(interactive_deadline_ms),
    )
    try:
        response = read_exact_all_system_metrics(
            analytics=bounded_analytics,
            project_id=project_id,
            filters=filters,
            interval=interval,
        )
        response.update(
            {
                "query_provenance": "exact_snapshot",
                "query_exact": True,
            }
        )
        return response
    except ExactGraphReadError as exc:
        degraded = degraded_graph_response(
            "",
            exc,
            provenance="exact_snapshot",
        )
    except Exception as exc:
        if not (
            is_read_budget_error(exc)
            or is_clickhouse_query_error(exc)
            # A Skills filter over more load keys than one exact replay admits
            # is a size refusal, not a server error: degrade like a budget.
            or is_skill_replay_overflow(exc)
        ):
            raise
        degraded = degraded_graph_response(
            "",
            exc,
            provenance="exact_snapshot",
        )
    return {
        **{
            "latency": [],
            "tokens": [],
            "cost": [],
            "traffic": [],
        },
        **{key: value for key, value in degraded.items() if key.startswith("query_")},
    }


def _affordable_user_graph_read(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interactive_deadline_ms: int,
) -> _GraphReadUnaffordable | None:
    """Decide, before the statement, whether this wall can run the users graph.

    The same question ``_affordable_raw_graph_seed`` asks of a filtered graph,
    at this statement's own cost per row and over the identity-hour window it
    actually scans. ``None`` means the read is proven to fit and the path
    continues exactly as before; the sentinel means it is not, or could not be
    costed, and the read goes to the bounded worker without spending the wall
    it is about to expire on. There is no second lever here: the users graph
    compiles no trace witness, so the window is the read.

    An unbounded or empty window is not decided here: the reader refuses or
    answers those itself without a statement, and this function must not
    raise anything the reader would not.
    """

    try:
        analyzed = BaseQueryBuilder.analyze_bounded_datetime_filters(
            filters, strict=True
        )
    except Exception:  # noqa: BLE001 - the reader raises the same, in its own words
        return None
    if analyzed.empty or analyzed.start is None or analyzed.end is None:
        return None
    scan_start, scan_end = user_graph_scan_window(analyzed.start, analyzed.end)
    estimated_rows: int | None = None
    try:
        estimated_rows = estimate_user_graph_scan_rows(
            analytics=analytics,
            project_id=project_id,
            scan_start=scan_start,
            scan_end=scan_end,
            timeout_ms=analytics.remaining_read_ms(interactive_deadline_ms),
        )
        if user_graph_scan_fits_wall(
            estimated_rows,
            remaining_ms=analytics.remaining_read_ms(interactive_deadline_ms),
        ):
            return None
    except ReadDeadlineExceeded:
        # The request wall is already gone - a probe that stalled past it, or
        # a wall that had expired before the probe was even issued. That is
        # the plainest possible proof that this statement cannot run on it,
        # and the same verdict the raw gate returns: schedule, never scan, and
        # never let the deadline escape as an exception the view would turn
        # into a 503 refusal. ``estimated_rows`` carries whatever the probe managed to
        # answer so the background wall is costed from it, not re-probed.
        return _GraphReadUnaffordable(estimated_rows)
    return _GraphReadUnaffordable(estimated_rows)


def _affordable_raw_log_membership_read(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interactive_deadline_ms: int,
) -> _GraphReadUnaffordable | None:
    """Decide whether this wall can run an eval/annotation read's raw_log parse.

    Those charts compile the Voice simulator toggle into a ``spans FINAL``
    membership over the whole window that parses every span's raw_log - see
    ``_RAW_LOG_MEMBERSHIP_GRANULE_SCAN_MS``. ``None`` means the read carries no
    such parse, or is proven to fit, and the path continues exactly as before;
    the sentinel sends it to the bounded worker, as ``_affordable_user_graph_read``
    does for the users graph. An unbounded or empty window is left to the reader.
    """

    if not _graph_parses_raw_log(filters):
        return None
    try:
        analyzed = BaseQueryBuilder.analyze_bounded_datetime_filters(
            filters, strict=True
        )
    except Exception:  # noqa: BLE001 - the reader raises the same, in its own words
        return None
    if analyzed.empty or analyzed.start is None or analyzed.end is None:
        return None
    # The membership reads complete identity hours, the users graph's window.
    scan_start, scan_end = user_graph_scan_window(analyzed.start, analyzed.end)
    estimated_rows: int | None = None
    raw_log_marks: int | None = None
    try:
        estimate = estimate_raw_log_graph_scan(
            analytics=analytics,
            project_id=project_id,
            scan_start=scan_start,
            scan_end=scan_end,
            timeout_ms=analytics.remaining_read_ms(interactive_deadline_ms),
        )
        if estimate is not None:
            estimated_rows, raw_log_marks = estimate
        if raw_log_membership_fits_wall(
            estimated_rows,
            remaining_ms=analytics.remaining_read_ms(interactive_deadline_ms),
            raw_log_marks=raw_log_marks,
        ):
            return None
    except ReadDeadlineExceeded:
        return _GraphReadUnaffordable(estimated_rows, raw_log_marks)
    return _GraphReadUnaffordable(estimated_rows, raw_log_marks)


@stamps_metric_statistic("users", lambda call: call.get("metric_id") or "")
def fetch_user_system_metric_graph_ch(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    metric_id: str,
    timeout_ms: int = GRAPH_QUERY_TIMEOUT_MS,
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Read one exact user-grain graph snapshot, or schedule it out of band.

    The aggregate user graph is one ordered latest-state pass over the whole
    window, and on the largest tenants that pass outlives the interactive wall.
    This surface therefore keeps the same read-or-schedule contract the other
    exact Observe graphs use: a cache-only probe first; a cost gate that hands
    a read the index says this wall cannot run to the worker WITHOUT spending
    the wall (and refuses outright, in the time the probe takes, one that no
    wall the product owns can absorb); the unchanged direct read while the
    read is proven to fit; and one deduplicated background refresh - never a
    second interactive attempt - should a read predicted to fit still fail.
    The background lane runs the identical statement under the worker's own
    wall and the graph thread budget this reader already carries.
    """

    project_id = _validated_project_id(project_id)
    filters = list(filters or [])
    normalized_metric_id = str(metric_id or "")
    identity = {
        "project_id": project_id,
        "filters": filters,
        "interval": interval,
        "metric_id": normalized_metric_id,
        "payload_version": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    }
    pending_payload = _pending_graph_payload(normalized_metric_id)
    if organization_id:
        # Without a resolved tenant scope there is no snapshot identity and the
        # worker could not re-authorize the project, so the cache is not
        # consulted and the direct read remains the only possible answer.
        cached = _read_or_refresh_exact_graph(
            namespace="observe-user-system-graph",
            identity=dict(identity),
            refresh=False,
            pending_payload=pending_payload,
            organization_id=organization_id,
            workspace_id=workspace_id,
            schedule_on_miss=False,
            revalidate_open_window=not refresh,
        )
        if (
            isinstance(cached, dict)
            and cached.get("query_status") == "complete"
            and graph_payload_is_publishable(cached, allow_sampled=False)
        ):
            if refresh:
                return _read_or_refresh_exact_graph(
                    namespace="observe-user-system-graph",
                    identity=dict(identity),
                    refresh=True,
                    pending_payload=pending_payload,
                    organization_id=organization_id,
                    workspace_id=workspace_id,
                )
            return cached
        if isinstance(cached, dict) and cached.get("query_refreshing") is True:
            # A refresh for this identity is already executing. Every poll of
            # the same window waits on that job instead of starting a duplicate
            # statement of its own.
            return cached
    # A cold identity - manual refresh included - still tries the interactive
    # read first, so tenants whose window fits the wall keep the synchronous
    # answer they have today.
    interactive_deadline_ms = min(
        int(timeout_ms),
        GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
    )
    if interactive_deadline_ms <= 0:
        raise ValueError("graph timeout must be positive")
    bounded_analytics = _DeadlineBoundGraphAnalytics(
        analytics,
        ReadDeadline.start(interactive_deadline_ms),
    )
    verdict = _affordable_user_graph_read(
        analytics=bounded_analytics,
        project_id=project_id,
        filters=filters,
        interactive_deadline_ms=interactive_deadline_ms,
    )
    if isinstance(verdict, _GraphReadUnaffordable):
        # Nothing ran in the foreground, so the background worker - which owns
        # the same statement under GRAPH_BACKGROUND_WALL_MS instead of this
        # interactive wall - is its first and only execution.
        return _schedule_unaffordable_graph_read(
            metric_id=normalized_metric_id,
            verdict=verdict,
            identity=identity,
            pending_payload=pending_payload,
            refresh=refresh,
            organization_id=organization_id,
            workspace_id=workspace_id,
            namespace="observe-user-system-graph",
            fits_wall=user_graph_scan_fits_wall,
        )
    try:
        response = read_exact_user_system_graph(
            analytics=bounded_analytics,
            project_id=project_id,
            filters=filters,
            interval=interval,
            metric_id=normalized_metric_id,
        )
        response.update(
            {
                "query_provenance": "exact_snapshot",
                "query_exact": True,
            }
        )
        return enforce_exact_graph_data_contract(response)
    except ExactGraphReadError as exc:
        degraded = degraded_graph_response(
            normalized_metric_id,
            exc,
            provenance="exact_snapshot",
        )
    except Exception as exc:
        if not (is_read_budget_error(exc) or is_clickhouse_query_error(exc)):
            raise
        degraded = degraded_graph_response(
            normalized_metric_id,
            exc,
            provenance="exact_snapshot",
        )
    if organization_id:
        try:
            return _read_or_refresh_exact_graph(
                namespace="observe-user-system-graph",
                identity=dict(identity),
                refresh=True,
                pending_payload=pending_payload,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
        except _EXACT_REFRESH_TRANSPORT_ERRORS as exc:
            # The direct failure is already sanitized. Cache/worker transport
            # availability must not turn it into a raw API exception.
            logger.warning(
                "user_graph_exact_refresh_scheduling_degraded",
                metric_id=normalized_metric_id,
                error_type=type(exc).__name__,
                exc_info=True,
            )
            return degraded
    return degraded


def normalize_eval_graph_output_type(req_data_config: dict[str, Any]) -> str:
    raw = req_data_config.get("eval_output_type")
    if raw in (None, ""):
        raw = req_data_config.get("output_type", "SCORE")
    normalized = str(raw).strip().lower().replace("-", "_").replace("/", "_")
    normalized = "_".join(normalized.split())
    if normalized in {"bool", "pass_fail", "passfail"}:
        return "PASS_FAIL"
    if normalized in {"str_list", "choice", "choices"}:
        return "CHOICES"
    return "SCORE"


def _eval_entity_scope(
    sample: GraphCandidateSample, observe_type: str
) -> tuple[str, dict[str, Any]]:
    if observe_type == "span":
        span_entities = _span_entities(sample.rows)
        return _external_entity_scope(
            span_entities,
            entities_param="graph_span_entities",
        )

    trace_ids = tuple(
        str(row.get("trace_id")) for row in sample.rows if row.get("trace_id")
    )
    return "toString(trace_id) IN %(graph_trace_ids)s", {"graph_trace_ids": trace_ids}


def _finite_eval_rows(
    *,
    analytics: Any,
    sample: GraphCandidateSample,
    observe_type: str,
    eval_config_id: str,
    started: float,
) -> tuple[list[dict[str, Any]], bool, int, int]:
    table, _ = eval_logger_source()
    version = "_version" if table.endswith("_v2") else "_peerdb_version"
    if table.endswith("_v2"):
        deleted_projection = "is_deleted AS graph_is_deleted"
        live_predicate = "graph_is_deleted = 0"
    else:
        deleted_projection = (
            "_peerdb_is_deleted AS graph_is_deleted, deleted AS graph_soft_deleted"
        )
        live_predicate = (
            "graph_is_deleted = 0 AND "
            "(graph_soft_deleted = 0 OR graph_soft_deleted IS NULL)"
        )
    # Neither eval-logger schema has a tracer project column. Project and
    # window ownership are therefore proven by the finite CH25 span/trace
    # identities in ``sample`` before this config-scoped logger read runs.
    entity_predicate, entity_params = _eval_entity_scope(sample, observe_type)
    if not entity_params or not any(entity_params.values()):
        return [], False, 0, 0
    query = f"""
    SELECT created_at, output_bool, output_float, output_str, output_str_list, error
    FROM (
        SELECT
            created_at,
            trace_id,
            observation_span_id,
            output_bool,
            output_float,
            output_str,
            output_str_list,
            error,
            {deleted_projection}
        FROM {table}
        PREWHERE custom_eval_config_id = toUUID(%(graph_eval_config_id)s)
          AND created_at >= %(graph_start_date)s - INTERVAL 7 DAY
          AND created_at < %(graph_end_date)s + INTERVAL 7 DAY
        WHERE {entity_predicate}
        ORDER BY {version} DESC
        LIMIT 1 BY id
    )
    WHERE {live_predicate}
      AND created_at >= %(graph_start_date)s
      AND created_at < %(graph_end_date)s
      AND {entity_predicate}
    ORDER BY created_at
    LIMIT %(graph_event_limit)s
    """
    params = {
        **entity_params,
        "graph_eval_config_id": str(eval_config_id),
        "graph_start_date": sample.window_start,
        "graph_end_date": sample.window_end,
        "graph_event_limit": GRAPH_EVENT_LIMIT + 1,
    }
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=_remaining_timeout_ms(started, GRAPH_DECORATION_TIMEOUT_MS),
        settings=GRAPH_EVENT_READ_SETTINGS,
    )
    rows = list(result.data or [])
    truncated = len(rows) > GRAPH_EVENT_LIMIT
    return rows[:GRAPH_EVENT_LIMIT], truncated, 1, len(rows)


def _json_choices(row: dict[str, Any]) -> list[str]:
    raw = row.get("output_str_list")
    if isinstance(raw, list):
        return [str(value) for value in raw]
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = []
        if isinstance(parsed, list):
            return [str(value) for value in parsed]
    fallback = row.get("output_str")
    return [str(fallback)] if fallback not in (None, "", "ERROR") else []


def _zero_filled_points(
    *,
    sample: GraphCandidateSample,
    interval: str,
    values: dict[datetime, tuple[float, int]],
) -> list[dict[str, Any]]:
    if sample.window_start >= sample.window_end:
        return []
    timestamps = list(
        BaseQueryBuilder._generate_timestamp_range(
            sample.window_start, sample.window_end, interval
        )
    )
    if len(timestamps) > GRAPH_MAX_POINTS:
        raise BoundedGraphReadError("sample_limit")
    return [
        {
            "timestamp": timestamp.isoformat(),
            "value": round(values.get(timestamp, (0.0, 0))[0], 9),
            "primary_traffic": values.get(timestamp, (0.0, 0))[1],
        }
        for timestamp in timestamps
    ]


def _eval_bucket_values(
    rows: list[dict[str, Any]],
    *,
    interval: str,
    output_type: str,
    selected: Any = None,
) -> dict[datetime, tuple[float, int]]:
    """Reduce one finite eval-event set into one chart series."""

    states: dict[datetime, dict[str, Any]] = {}
    selected_choice = str(selected) if selected not in (None, "") else None
    for row in rows:
        if row.get("error") or str(row.get("output_str") or "") == "ERROR":
            continue
        created_at = row.get("created_at")
        if not isinstance(created_at, datetime):
            continue
        bucket = BaseQueryBuilder._normalize_timestamp(created_at, interval)
        state = states.setdefault(bucket, {"sum": 0.0, "count": 0})
        if output_type == "PASS_FAIL" and row.get("output_bool") is not None:
            matched = bool(row.get("output_bool")) == _selected_bool(selected)
            state["sum"] += 100.0 if matched else 0.0
            state["count"] += 1
        elif output_type == "CHOICES":
            row_choices = _json_choices(row)
            if row_choices:
                state["sum"] += 100.0 if selected_choice in row_choices else 0.0
                state["count"] += 1
        elif row.get("output_float") is not None:
            state["sum"] += float(row["output_float"]) * 100.0
            state["count"] += 1
    return {
        bucket: (state["sum"] / max(state["count"], 1), state["count"])
        for bucket, state in states.items()
    }


def _decoration_metadata(
    *,
    sample: GraphCandidateSample,
    truncated: bool,
    started: float,
    query_count: int,
    rows_returned: int,
) -> dict[str, Any]:
    """Describe exact decoration reads without presenting a sample as complete."""

    complete = sample.query_complete and not truncated
    sampled = sample.query_status == "sampled"
    metadata = sample.metadata()
    metadata.update(
        {
            "query_complete": complete,
            "query_status": (
                "sampled" if sampled else "complete" if complete else "degraded"
            ),
            "query_count": query_count,
            "query_elapsed_ms": round((monotonic() - started) * 1000, 3),
            "query_rows_returned": rows_returned,
        }
    )
    if complete:
        metadata.pop("query_error_code", None)
    elif sampled:
        metadata["query_error_code"] = sample.query_error_code or "sample_limit"
    else:
        metadata["query_error_code"] = "sample_limit"
    return metadata


def _finite_eval_graph(
    *,
    analytics: Any,
    sample: GraphCandidateSample,
    observe_type: str,
    interval: str,
    req_data_config: dict[str, Any],
    started: float,
) -> dict[str, Any]:
    if str(observe_type or "").strip().lower() == "trace":
        sample = _bounded_trace_decoration_sample(sample)
    metric_id = str(req_data_config.get("id") or "")
    output_type = normalize_eval_graph_output_type(req_data_config)
    selected = req_data_config.get("value")
    choices = list(req_data_config.get("choices") or [])
    selected_choice = str(selected) if selected not in (None, "") else None
    if output_type == "CHOICES" and selected_choice is None and choices:
        selected_choice = str(choices[0])

    rows, truncated, event_query_count, event_rows_returned = _finite_eval_rows(
        analytics=analytics,
        sample=sample,
        observe_type=observe_type,
        eval_config_id=metric_id,
        started=started,
    )
    values = _eval_bucket_values(
        rows,
        interval=interval,
        output_type=output_type,
        selected=selected_choice if output_type == "CHOICES" else selected,
    )
    metadata = _decoration_metadata(
        sample=sample,
        truncated=truncated,
        started=started,
        query_count=sample.query_count + event_query_count,
        rows_returned=sample.rows_returned + event_rows_returned,
    )
    return enforce_exact_graph_data_contract(
        {
            "metric_name": metric_id,
            "data": _zero_filled_points(
                sample=sample,
                interval=interval,
                values=values,
            ),
            **metadata,
        }
    )


def fetch_eval_graph_ch(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    req_data_config: dict[str, Any],
    observe_type: str = "trace",
    timeout_ms: int = GRAPH_QUERY_TIMEOUT_MS,
    refresh: bool = False,
    aggregation_context: str = "trace",
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    project_id = _validated_project_id(project_id)
    filters = list(filters or [])
    normalized_observe_type = str(observe_type or "trace").strip().lower()
    normalized_aggregation_context = str(aggregation_context or "trace").strip().lower()
    if normalized_aggregation_context not in {"trace", "session", "user"}:
        raise ValueError("unsupported eval graph aggregation context")
    bookmarks, timeout_ms = resolve_graph_bookmarks(
        project_id, filters, normalized_observe_type, timeout_ms
    )
    interactive_deadline_ms = min(
        int(timeout_ms),
        GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
    )
    if interactive_deadline_ms <= 0:
        raise ValueError("graph timeout must be positive")
    bounded_analytics = _DeadlineBoundGraphAnalytics(
        analytics,
        ReadDeadline.start(interactive_deadline_ms),
    )
    unaffordable = _affordable_raw_log_membership_read(
        analytics=bounded_analytics,
        project_id=project_id,
        filters=filters,
        interactive_deadline_ms=interactive_deadline_ms,
    )
    if unaffordable is not None:
        metric_id = str(req_data_config.get("id") or "")
        return _schedule_unaffordable_graph_read(
            metric_id=metric_id,
            verdict=unaffordable,
            identity={
                "project_id": project_id,
                "filters": filters,
                "interval": interval,
                "req_data_config": req_data_config,
                "observe_type": normalized_observe_type,
                "aggregation_context": normalized_aggregation_context,
                **bookmarks.identity_fields,
                "payload_version": OBSERVE_EVAL_GRAPH_PAYLOAD_VERSION,
            },
            pending_payload=_pending_graph_payload(metric_id),
            refresh=refresh,
            organization_id=organization_id,
            workspace_id=workspace_id,
            namespace="observe-eval-graph",
            fits_wall=raw_log_membership_fits_wall,
        )
    _refuse_large_topic(project_id, filters)
    try:
        response = read_exact_eval_graph(
            analytics=bounded_analytics,
            project_id=project_id,
            filters=bookmarks.expand(filters),
            interval=interval,
            req_data_config=req_data_config,
            observe_type=normalized_observe_type,
            aggregation_context=normalized_aggregation_context,
        )
    except ExactGraphReadError as exc:
        return degraded_graph_response(
            str(req_data_config.get("id") or ""),
            exc,
            provenance="exact_snapshot",
        )
    except Exception as exc:
        if not (is_read_budget_error(exc) or is_clickhouse_query_error(exc)):
            raise
        return degraded_graph_response(
            str(req_data_config.get("id") or ""),
            exc,
            provenance="exact_snapshot",
        )
    if not isinstance(response, dict):
        raise ExactGraphReadError("eval graph returned an invalid payload")
    response.update({"query_provenance": "exact_snapshot", "query_exact": True})
    return enforce_exact_graph_data_contract(response)


def fetch_eval_chart_series_ch(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    req_data_config: dict[str, Any],
    eval_name: str,
    refresh: bool = False,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return a cached complete exact eval-chart series bundle."""

    project_id = _validated_project_id(project_id)
    filters = list(filters or [])
    identity = {
        "project_id": project_id,
        "filters": filters,
        "interval": interval,
        "req_data_config": req_data_config,
        "eval_name": eval_name,
        "payload_version": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    }
    return _read_or_refresh_exact_graph(
        namespace="observe-eval-chart-series",
        identity=identity,
        refresh=bool(refresh),
        pending_payload=[
            _pending_graph_payload(
                str(req_data_config.get("id") or ""),
                id=str(req_data_config.get("id") or ""),
                name=str(eval_name or ""),
            )
        ],
        organization_id=organization_id,
        workspace_id=workspace_id,
    )


def _finite_trace_span_ids(
    *,
    analytics: Any,
    sample: GraphCandidateSample,
    project_id: str,
    started: float,
) -> tuple[tuple[SpanIdentity, ...], bool, int, int]:
    """Resolve finite trace-span candidates against their global latest state."""

    (
        candidate_span_identities,
        truncated,
        seed_query_count,
        seed_rows_returned,
    ) = _finite_trace_span_candidates(
        analytics=analytics,
        sample=sample,
        project_id=project_id,
        started=started,
        timeout_cap_ms=GRAPH_DECORATION_TIMEOUT_MS,
    )
    bounded_sample = _bounded_trace_decoration_sample(sample)
    trace_ids = _candidate_trace_ids(bounded_sample)
    if not trace_ids or not candidate_span_identities:
        return (), truncated, seed_query_count, seed_rows_returned
    query = """
    SELECT grouped_trace_id AS trace_id, grouped_id AS id, latest_start_time AS start_time
    FROM (
        SELECT
            id AS grouped_id,
            trace_id AS grouped_trace_id,
            start_time AS latest_start_time,
            argMax(is_deleted, _version) AS latest_is_deleted
        FROM spans
        PREWHERE project_id = toUUID(%(graph_project_id)s)
          AND toDate(start_time) IN %(graph_span_dates)s
          AND trace_id IN %(graph_trace_ids)s
          AND id IN %(graph_span_ids)s
        WHERE (
            trace_id,
            id,
            toUnixTimestamp64Micro(start_time)
        ) IN %(graph_span_identities)s
        GROUP BY trace_id, id, start_time
    )
    WHERE latest_is_deleted = 0
      AND latest_start_time >= %(graph_start_date)s
      AND latest_start_time < %(graph_end_date)s
    ORDER BY latest_start_time DESC, grouped_id DESC, grouped_trace_id DESC
    LIMIT %(graph_entity_limit)s
    """
    result = analytics.execute_ch_query(
        query,
        {
            "graph_project_id": project_id,
            "graph_span_dates": _span_identity_dates(candidate_span_identities),
            "graph_trace_ids": trace_ids,
            "graph_span_ids": tuple(
                dict.fromkeys(identity[1] for identity in candidate_span_identities)
            ),
            "graph_span_identities": candidate_span_identities,
            "graph_start_date": sample.window_start,
            "graph_end_date": sample.window_end,
            "graph_entity_limit": GRAPH_CANDIDATE_LIMIT + 1,
        },
        timeout_ms=_remaining_timeout_ms(started, GRAPH_DECORATION_TIMEOUT_MS),
        settings=GRAPH_ENTITY_READ_SETTINGS,
    )
    rows = list(result.data or [])
    span_identities = tuple(
        dict.fromkeys(
            identity for row in rows if (identity := _span_identity(row)) is not None
        )
    )
    return (
        span_identities,
        truncated,
        seed_query_count + 1,
        seed_rows_returned + len(rows),
    )


def _annotation_entity_scope(
    sample: GraphCandidateSample,
    observe_type: str,
    trace_span_identities: tuple[SpanIdentity, ...],
) -> tuple[str, dict[str, Any]]:
    if observe_type == "span":
        span_entities = _span_entities(sample.rows)
        return _external_entity_scope(
            span_entities,
            entities_param="graph_span_entities",
        )

    trace_ids = tuple(
        str(row.get("trace_id")) for row in sample.rows if row.get("trace_id")
    )
    predicates: list[str] = []
    params: dict[str, Any] = {}
    if trace_ids:
        predicates.append("toString(trace_id) IN %(graph_trace_ids)s")
        params["graph_trace_ids"] = trace_ids
    if trace_span_identities:
        span_entities = tuple(
            dict.fromkeys(
                (identity[0], identity[1]) for identity in trace_span_identities
            )
        )
        span_predicate, span_params = _external_entity_scope(
            span_entities,
            entities_param="graph_span_entities",
        )
        predicates.append(span_predicate)
        params.update(span_params)
    return "(" + " OR ".join(predicates) + ")", params


def _finite_annotation_rows(
    *,
    analytics: Any,
    sample: GraphCandidateSample,
    project_id: str,
    observe_type: str,
    trace_span_identities: tuple[SpanIdentity, ...],
    label_id: str,
    started: float,
) -> tuple[list[dict[str, Any]], bool, int, int]:
    _entity_predicate, entity_params = _annotation_entity_scope(
        sample, observe_type, trace_span_identities
    )
    if not entity_params or not any(entity_params.values()):
        return [], False, 0, 0
    # Score is authoritative in PostgreSQL.  The legacy CDC score table is not
    # co-located with direct-write CH25 spans, so a V2 query must never try to
    # join the two clusters.  CH25 has already supplied a finite, project-
    # scoped candidate set; replay only those exact identities against the
    # denormalized Score.tracer_project_id index.
    _remaining_timeout_ms(started, GRAPH_DECORATION_TIMEOUT_MS)
    try:
        rows = AnnotationLabelScoresProjectPG().annotation_rows_for_candidates(
            project_id=project_id,
            label_id=str(label_id),
            start_date=sample.window_start,
            end_date=sample.window_end,
            trace_ids=tuple(entity_params.get("graph_trace_ids") or ()),
            span_entities=tuple(entity_params.get("graph_span_entities") or ()),
            limit=GRAPH_EVENT_LIMIT + 1,
        )
    except AnnotationScoreReadUnavailable:
        raise BoundedGraphReadError("read_budget_exceeded") from None
    except Exception as exc:
        # Database availability/time-budget failures are a retryable graph
        # boundary, never a raw internal error response.  Programming defects
        # remain visible to the outer sanitized 500 handler.
        from django.db import DatabaseError

        if isinstance(exc, DatabaseError):
            raise BoundedGraphReadError("read_budget_exceeded") from None
        raise
    truncated = len(rows) > GRAPH_EVENT_LIMIT
    return rows[:GRAPH_EVENT_LIMIT], truncated, 1, len(rows)


def fetch_annotation_graph_ch(
    *,
    analytics: Any,
    project_id: str,
    filters: list[dict[str, Any]],
    interval: str,
    req_data_config: dict[str, Any],
    observe_type: str,
    timeout_ms: int = GRAPH_QUERY_TIMEOUT_MS,
    refresh: bool = False,
    aggregation_context: str = "trace",
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    project_id = _validated_project_id(project_id)
    filters = list(filters or [])
    label_id = str(req_data_config.get("id") or "")
    if not label_id:
        raise AnnotationLabelNotAvailableError(
            "Annotation label is not available for this project"
        )
    try:
        UUID(label_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise AnnotationLabelNotAvailableError(
            "Annotation label is not available for this project"
        ) from exc
    normalized_observe_type = str(observe_type or "trace").strip().lower()
    normalized_aggregation_context = str(aggregation_context or "trace").strip().lower()
    if normalized_aggregation_context not in {"trace", "session", "user"}:
        raise ValueError("unsupported annotation graph aggregation context")
    bookmarks, timeout_ms = resolve_graph_bookmarks(
        project_id, filters, normalized_observe_type, timeout_ms
    )
    interactive_deadline_ms = min(
        int(timeout_ms),
        GRAPH_INTERACTIVE_QUERY_TIMEOUT_MS,
    )
    if interactive_deadline_ms <= 0:
        raise ValueError("graph timeout must be positive")
    bounded_analytics = _DeadlineBoundGraphAnalytics(
        analytics,
        ReadDeadline.start(interactive_deadline_ms),
    )
    unaffordable = _affordable_raw_log_membership_read(
        analytics=bounded_analytics,
        project_id=project_id,
        filters=filters,
        interactive_deadline_ms=interactive_deadline_ms,
    )
    if unaffordable is not None:
        return _schedule_unaffordable_graph_read(
            metric_id=label_id,
            verdict=unaffordable,
            identity={
                "project_id": project_id,
                "filters": filters,
                "interval": interval,
                # The reader derives output_type from the label; keep it out
                # of the cache key.
                "req_data_config": {
                    key: value
                    for key, value in req_data_config.items()
                    if key != "output_type"
                },
                "observe_type": normalized_observe_type,
                "aggregation_context": normalized_aggregation_context,
                **bookmarks.identity_fields,
                "payload_version": OBSERVE_ANNOTATION_GRAPH_PAYLOAD_VERSION,
            },
            pending_payload=_pending_graph_payload(label_id),
            refresh=refresh,
            organization_id=organization_id,
            workspace_id=workspace_id,
            namespace="observe-annotation-graph",
            fits_wall=raw_log_membership_fits_wall,
        )
    _refuse_large_topic(project_id, filters)
    try:
        response = read_exact_annotation_graph(
            analytics=bounded_analytics,
            project_id=project_id,
            filters=bookmarks.expand(filters),
            interval=interval,
            req_data_config=req_data_config,
            observe_type=normalized_observe_type,
            aggregation_context=normalized_aggregation_context,
        )
    except ExactGraphReadError as exc:
        return degraded_graph_response(label_id, exc, provenance="exact_snapshot")
    except Exception as exc:
        if not (is_read_budget_error(exc) or is_clickhouse_query_error(exc)):
            raise
        return degraded_graph_response(label_id, exc, provenance="exact_snapshot")
    response.update({"query_provenance": "exact_snapshot", "query_exact": True})
    return enforce_exact_graph_data_contract(response)


__all__ = [
    "AnnotationLabelNotAvailableError",
    "GRAPH_READ_SETTINGS",
    "GRAPH_WALL_DEADLINE_MS",
    "degraded_graph_response",
    "enforce_exact_graph_data_contract",
    "graph_payload_is_publishable",
    "fetch_all_system_metrics_ch",
    "fetch_agent_graph_ch",
    "fetch_annotation_graph_ch",
    "fetch_eval_chart_series_ch",
    "fetch_eval_graph_ch",
    "fetch_system_metric_graph_ch",
    "fetch_user_system_metric_graph_ch",
    "format_system_metric_graph",
    "normalize_eval_graph_output_type",
    "resolve_graph_bookmarks",
]
