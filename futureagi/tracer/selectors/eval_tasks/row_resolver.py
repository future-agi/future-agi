"""Resolve an eval task's desired (in-scope) row set, deterministically.

The "did the row set change?" axis of the reconciler — the counterpart to the
config hash. Resolves the in-scope identity ids (span / trace / session ids, per
the task's row_type) in deterministic order. Historical span/trace membership
is kept bounded and fully buffered before any batch is yielded, so a failed
proof can never create a partial task; other row types retain streaming reads.

Selection reuses the UI list builders' filter compilation (the same builders
``list_spans_observe`` / ``list_voice_calls`` / ``list_traces_of_session`` /
``list_sessions`` use) so the eval set matches the list endpoints for the same
filters; on top of that filtered id set we apply deterministic hash sampling and
the row limit. The entry FKs are batch-resolved by the materializer later.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from math import ceil
from typing import TYPE_CHECKING, Any

import structlog

from tfc.routers import primary_required
from tracer.models.eval_task import RowType, RunType
from tracer.services.clickhouse.query_builders.session_list import ResolvedSpanSource
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_query_error,
    is_read_budget_error,
)
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.eval_tasks.cursor_policy import CONTINUOUS_MIN_PROOF_WINDOW
from tracer.utils.filter_operators import (
    normalize_col_type,
    normalize_filter_type,
    split_comma_joined_uuid_members,
)

if TYPE_CHECKING:
    from tracer.models.eval_task import EvalTask

logger = structlog.get_logger(__name__)

# row_type → (UI list builder query type, identity column the builder emits).
_BUILDER_BY_ROW_TYPE = {
    "spans": ("SPAN_LIST", "id"),
    "voiceCalls": ("VOICE_CALL_LIST", "id"),
    "traces": ("TRACE_LIST", "trace_id"),
    "sessions": ("SESSION_LIST", "session_id"),
}

# Historical reconciliation is background workflow work. Give its completely
# buffered proof a two-minute aggregate envelope while keeping every
# statement/query/result/resource cap below unchanged.
_EVAL_TASK_HISTORICAL_READ_SECONDS = 120.0
_EVAL_TASK_MAX_READ_ATTEMPTS = 128
# Seed pages are identity-only and capped at the shared production-proven 512
# rows. Classifiers remain separately chunked to 200 physical identities.
_EVAL_TASK_MAX_CANDIDATES = 512
_EVAL_TASK_CLASSIFY_BATCH_SIZE = 200
_EVAL_TASK_TRACE_MEMBERSHIP_BATCH_SIZE = 100
_EVAL_TASK_TRACE_WITNESS_BATCH_SIZE = 100
_EVAL_TASK_TRACE_WITNESS_QUERY_RESERVE = 16
_EVAL_TASK_TRACE_WITNESS_SECONDS_RESERVE = 14.0
_EVAL_TASK_TRACE_WITNESS_WIDE_WALL_MS_PER_QUERY = 500
_EVAL_TASK_BUFFERED_ID_LIMIT = 10_000
_EVAL_TASK_WORKFLOW_EXACT_THRESHOLD = 10_000
_EVAL_TASK_STATEMENT_BUDGET_ERROR_CODES = frozenset(
    {"query_budget_exceeded", "scan_budget_exceeded"}
)
_EVAL_TASK_WORKFLOW_ESCALATION_ERROR_CODES = _EVAL_TASK_STATEMENT_BUDGET_ERROR_CODES | {
    "deadline_exceeded"
}
# Reconciliation has a three-hour activity timeout. Keep ten minutes outside
# the ClickHouse proof for Python buffering, witness validation, materializer
# hand-off, heartbeats, and scheduler jitter.
_EVAL_TASK_WORKFLOW_EXACT_SECONDS = 170 * 60.0
_EVAL_TASK_WORKFLOW_MAX_SEED_ATTEMPTS = 16_384
_EVAL_TASK_WORKFLOW_MAX_QUERY_COUNT = 32_768
# A 100k selected prefix uses 10k ten-ID classifiers plus one final classifier
# for the exact ``has_more`` sentinel. The sentinel must remain classified;
# dropping it would make list/task boundaries data-dependent and inexact.
_EVAL_TASK_WORKFLOW_MAX_WITNESS_QUERIES = 10_001
_EVAL_TASK_STREAM_READ_SETTINGS = {
    "max_execution_time": 10,
    "timeout_overflow_mode": "throw",
    "max_threads": 2,
    "max_memory_usage": 36 * 1024 * 1024 * 1024,
    "max_bytes_to_read": 36 * 1024 * 1024 * 1024,
    "read_overflow_mode": "throw",
}
_EVAL_TASK_FILTER_CLASSIFY_QUERY_TIMEOUT_MS = 3_000
_EVAL_TASK_FILTER_CLASSIFY_WALL_MS_PER_QUERY = 3_500
_EVAL_TASK_CONTINUOUS_CLASSIFY_FIXED_WALL_MS = 5_000
_EVAL_TASK_CONTINUOUS_MAX_CLASSIFY_QUERIES = 1_000
# Continuous reconciliation is a heartbeating background activity, not an HTTP
# request.  Its candidate proof can legitimately need several bounded reads,
# especially for eval/annotation-dependent voice filters. Use an explicit
# two-minute aggregate allowance for this background proof, while retaining the
# 30-second per-statement and 128-statement caps in ``continuous_candidates``.
_EVAL_TASK_CONTINUOUS_DISCOVERY_SECONDS = 120.0
_EVAL_TASK_CONTINUOUS_SAMPLING_SECONDS = 120.0
_EVAL_TASK_RECONCILE_ACTIVITY_SECONDS = 3 * 60 * 60
_EVAL_TASK_CONTINUOUS_ACTIVITY_RESERVE_SECONDS = 5 * 60
_EVAL_TASK_CONTINUOUS_CLASSIFY_MAX_WALL_MS = (
    _EVAL_TASK_RECONCILE_ACTIVITY_SECONDS
    - _EVAL_TASK_CONTINUOUS_ACTIVITY_RESERVE_SECONDS
) * 1_000
_EVAL_TASK_FILTER_CLASSIFY_READ_SETTINGS = {
    "max_execution_time": 3,
    "timeout_overflow_mode": "throw",
    "max_threads": 1,
    "max_block_size": 2_048,
    "max_memory_usage": 36 * 1024 * 1024 * 1024,
    "max_bytes_to_read": 36 * 1024 * 1024 * 1024,
    "read_overflow_mode": "throw",
    "result_overflow_mode": "throw",
}
_EVAL_TASK_TRACE_WITNESS_EXTRA_READ_SETTINGS: dict[str, int] = {}
_SAFE_READ_BUDGET_MESSAGE = (
    "Evaluation task row selection exceeded its read budget. "
    "Narrow the time range and retry."
)
_SAFE_ROW_LIMIT_MESSAGE = (
    "This evaluation task is too large for safe row selection. "
    "Reduce the row limit and retry."
)
_SAFE_AMBIGUOUS_SPAN_MESSAGE = (
    "Evaluation task row selection could not safely distinguish one or more "
    "spans. Narrow the filters and retry."
)
_SAFE_UNSUPPORTED_FILTER_MESSAGE = (
    "Evaluation task row selection contains a filter that cannot be resolved "
    "safely. Update the filters and retry."
)
_SAFE_ANNOTATION_METADATA_MESSAGE = (
    "Evaluation task annotation metadata is temporarily unavailable. Retry."
)
_SAFE_EVAL_METADATA_MESSAGE = (
    "Evaluation task evaluation metadata is temporarily unavailable. Retry."
)


class EvalTaskReadBudgetExceeded(RuntimeError):
    """Transient safe error when exact membership cannot be proven in budget."""


class EvalTaskSelectionRejected(EvalTaskReadBudgetExceeded):
    """Deterministic task/filter contract rejection that retries cannot fix."""


def _annotation_label_ids_for_filters(
    project_id: str,
    ui_filters: list[dict[str, Any]],
) -> tuple[str, ...]:
    """Return project labels required by annotation-completeness filters.

    All public tracing surfaces define ``has_annotation=false`` as "missing at
    least one configured label". Without the label ids the shared compiler
    falls back to "has no Score", which would make eval-task membership differ
    from the list the user filtered.
    """

    needs_completeness = any(
        (item.get("column_id") or item.get("columnId")) == "has_annotation"
        for item in ui_filters
        if isinstance(item, dict)
    )
    if not needs_completeness:
        return ()

    from django.db import DatabaseError

    from tracer.services.annotation_label_source import AnnotationScoreReadUnavailable
    from tracer.utils.helper import get_annotation_labels_for_project

    try:
        return tuple(
            str(label.id)
            for label in get_annotation_labels_for_project(project_id)
            if getattr(label, "id", None)
        )
    except (AnnotationScoreReadUnavailable, DatabaseError):
        raise EvalTaskReadBudgetExceeded(_SAFE_ANNOTATION_METADATA_MESSAGE) from None


def _eval_config_ids_for_filters(
    project_id: str,
    ui_filters: list[Any],
) -> tuple[str, ...] | None:
    """Resolve one authoritative project config set for eval membership.

    Trace and voice classifiers may execute many finite candidate batches.
    Resolve their project fence once per task selection instead of making the
    filter compiler repeat the same PostgreSQL lookup for every batch. ``None``
    means no has-eval predicate is present; an explicit empty tuple is a known
    empty project set and preserves positive-false/negative-true semantics.
    """

    for item in ui_filters:
        if not isinstance(item, dict):
            continue
        if (item.get("column_id") or item.get("columnId")) != "has_eval":
            continue
        config = item.get("filter_config") or item.get("filterConfig")
        if not isinstance(config, dict) or not config:
            continue
        # Explicit sources take precedence over native column names in translate().
        col_type = config.get("col_type") or config.get("colType")
        if col_type in {
            "SPAN_ATTRIBUTE",
            "EVAL_METRIC",
            "ANNOTATION",
            "SKILL",
            "METRIC_FIELD",
            "metric",
        } or str(item.get("property_id") or "").startswith("metric_field:"):
            continue
        return project_eval_config_ids(project_id)
    return None


def project_eval_config_ids(
    project_id: str, *, include_retired: bool = False
) -> tuple[str, ...]:
    from django.db import DatabaseError

    from tracer.models.custom_eval_config import CustomEvalConfig

    try:
        # Primary: a config created or deleted moments ago changes the fence,
        # and the reconcile pass that consumes it advances the task cursor.
        # A retired config still owns its result deletions, but cannot
        # satisfy an active membership predicate.
        configs = (
            CustomEvalConfig.all_objects
            if include_retired
            else CustomEvalConfig.objects
        )
        return tuple(
            str(config_id)
            for config_id in configs.filter(project_id=project_id)
            .using("default")
            .values_list("id", flat=True)
        )
    except DatabaseError:
        raise EvalTaskReadBudgetExceeded(_SAFE_EVAL_METADATA_MESSAGE) from None


@primary_required
def _eval_filter_metadata_for_filters(
    project_id: str,
    ui_filters: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Freeze eval-value metadata once for every classifier in one proof.

    ``None`` means no EVAL_METRIC leaf is present and retains the public
    builders' compatibility fallback. An explicit mapping is authoritative;
    each malformed or project-external identifier is represented by a known
    empty config set and therefore remains a deterministic no-match.

    Runs on the primary: the frozen metadata decides which rows the pass
    materializes before the cursor moves past them, so a config the user just
    created must not read as a no-match from a lagging replica. Ordinary
    filter browsing calls ``resolve_eval_filter_metadata`` directly and stays
    replica-eligible.
    """

    eval_ids_in_order: list[str] = []
    for item in ui_filters:
        if not isinstance(item, dict):
            continue
        config = item.get("filter_config") or item.get("filterConfig") or {}
        if not isinstance(config, dict):
            continue
        col_type = str(config.get("col_type") or config.get("colType") or "").upper()
        column_id = item.get("column_id") or item.get("columnId")
        if col_type == "EVAL_METRIC" and column_id:
            eval_ids_in_order.append(str(column_id))
    eval_ids = tuple(dict.fromkeys(eval_ids_in_order))
    if not eval_ids:
        return None

    from django.db import DatabaseError

    from tracer.services.clickhouse.query_builders.filters import (
        resolve_eval_filter_metadata,
    )

    try:
        return {
            eval_id: resolve_eval_filter_metadata(eval_id, [str(project_id)])
            for eval_id in eval_ids
        }
    except DatabaseError:
        raise EvalTaskReadBudgetExceeded(_SAFE_EVAL_METADATA_MESSAGE) from None


@dataclass(frozen=True)
class TraceFilterWitness:
    """Latest-state child identity that proved one trace filter leaf."""

    trace_id: str
    filter_ordinal: int
    column_id: str
    col_type: str
    project_id: str
    span_id: str
    start_time: datetime


@dataclass(frozen=True)
class ResolvedRowSet:
    """One completely-buffered desired-state proof.

    ``candidate_ids`` is C (logical rows affected by the frozen arrival/change
    window); ``matched_ids`` is M (the sampled subset of C matching latest full
    state). Historical and cursor-null passes are full-state proofs. Normal
    continuous passes are deltas, where only C may be removed/requeued.
    ``covered_through`` is the exclusive arrival ceiling actually proven by a
    continuous delta. It may precede the requested wall-clock ceiling when a
    stale cursor is caught up through bounded subwindows. ``window_floor`` is
    the inclusive arrival floor a continuous pass read from; it is reported in
    the per-pass log only.
    """

    candidate_ids: tuple[str, ...]
    matched_ids: tuple[str, ...]
    full_state: bool
    trace_filter_witnesses: tuple[TraceFilterWitness, ...] = ()
    covered_through: datetime | None = None
    # Diagnostic only: two proofs of the same rows compare equal regardless.
    window_floor: datetime | None = field(default=None, compare=False)


@dataclass(frozen=True)
class _BoundedHistoricalResult:
    ids: tuple[str, ...]
    trace_filter_witnesses: tuple[TraceFilterWitness, ...] = ()


def _trace_any_span_filter_descriptors(
    ui_filters: list[dict[str, Any]],
    *,
    project_id: str | None = None,
) -> tuple[tuple[str, str], ...]:
    """Return ``(column_id, col_type)`` in classifier witness order.

    ``project_id`` is the task's project: the compiler uses it to decide
    whether a JSON filter on a promoted content key must refuse."""

    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        partition_trace_filter_plans,
    )

    descriptors: list[tuple[str, str]] = []
    for item in ui_filters:
        if not isinstance(item, dict):
            continue
        column_id = item.get("column_id") or item.get("columnId")
        try:
            # The compiler itself skips native windows. A raw attribute with
            # the same name still occupies a classifier witness ordinal.
            # Candidate residuals (e.g. native trace tags) project no witness.
            plans, _ = partition_trace_filter_plans([item], project_ids=project_id)
        except (TypeError, ValueError):
            continue
        for plan in plans:
            if plan.scope != "any":
                continue
            config = item.get("filter_config") or item.get("filterConfig") or {}
            descriptors.append(
                (
                    str(column_id),
                    str(config.get("col_type") or config.get("colType") or ""),
                )
            )
    return tuple(descriptors)


def _trace_filter_witnesses_from_rows(
    rows: Iterable[dict[str, Any]],
    *,
    ui_filters: list[dict[str, Any]],
    project_id: str,
) -> tuple[TraceFilterWitness, ...]:
    descriptors = _trace_any_span_filter_descriptors(ui_filters, project_id=project_id)
    witnesses: list[TraceFilterWitness] = []
    seen: set[tuple[str, int]] = set()
    for row in rows:
        trace_id = str(row.get("trace_id") or "")
        if not trace_id:
            continue
        for ordinal, (column_id, col_type) in enumerate(descriptors):
            raw_identity = row.get(f"filter_witness_{ordinal}")
            if not isinstance(raw_identity, (list, tuple)) or len(raw_identity) != 2:
                continue
            span_id = str(raw_identity[0] or "")
            start_time = raw_identity[1]
            if not span_id or not isinstance(start_time, datetime):
                continue
            identity = (trace_id, ordinal)
            if identity in seen:
                continue
            seen.add(identity)
            witnesses.append(
                TraceFilterWitness(
                    trace_id=trace_id,
                    filter_ordinal=ordinal,
                    column_id=column_id,
                    col_type=col_type,
                    project_id=str(project_id),
                    span_id=span_id,
                    start_time=start_time,
                )
            )
    return tuple(witnesses)


def _validated_trace_filter_witnesses(
    rows: Iterable[dict[str, Any]],
    *,
    ui_filters: list[dict[str, Any]],
    project_id: str,
) -> tuple[TraceFilterWitness, ...]:
    """Return a complete exact witness matrix or fail the buffered selection."""

    buffered_rows = list(rows)
    descriptors = _trace_any_span_filter_descriptors(ui_filters, project_id=project_id)
    if not descriptors or not buffered_rows:
        return ()
    trace_ids = [str(row.get("trace_id") or "") for row in buffered_rows]
    if any(not trace_id for trace_id in trace_ids) or len(set(trace_ids)) != len(
        trace_ids
    ):
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
    witnesses = _trace_filter_witnesses_from_rows(
        buffered_rows,
        ui_filters=ui_filters,
        project_id=project_id,
    )
    if {(witness.trace_id, witness.filter_ordinal) for witness in witnesses} != {
        (trace_id, ordinal)
        for trace_id in trace_ids
        for ordinal in range(len(descriptors))
    }:
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
    return witnesses


def _normalized_trace_replay_identity(
    row: dict[str, Any], *, project_id: str
) -> tuple[str, str, str, datetime] | None:
    """Return the immutable canonical-root identity used across both phases."""

    trace_id = str(row.get("trace_id") or "")
    root_span_id = str(row.get("root_span_id") or "")
    start_time = row.get("start_time")
    if not trace_id or not root_span_id or not isinstance(start_time, datetime):
        return None
    normalized_start = (
        start_time.astimezone(UTC).replace(tzinfo=None)
        if start_time.tzinfo is not None
        else start_time
    )
    return (
        str(row.get("project_id") or project_id),
        trace_id,
        root_span_id,
        normalized_start,
    )


def _replay_historical_trace_filter_witnesses(
    analytics,
    *,
    builder,
    rows: list[dict[str, Any]],
    phase_one_query_count: int,
    read_started: float,
    ui_filters: list[dict[str, Any]],
    project_id: str,
    witness_batch_size: int,
    witness_wall_ms_per_query: int,
    witness_read_settings: dict[str, Any],
    max_query_count: int = _EVAL_TASK_MAX_READ_ATTEMPTS,
    total_deadline_seconds: float = _EVAL_TASK_HISTORICAL_READ_SECONDS,
    aggregate_deadline_only: bool = False,
) -> list[dict[str, Any]]:
    """Replay only proven traces to attach exact any-span filter witnesses.

    The first phase proves membership/order without expensive ``argMinIf``
    witness projections. This phase replays the final matched prefix in the
    production-qualified builder batch. Custom Map/JSON attributes therefore
    remain on the ten-trace envelope while built-ins may retain wider batches.
    It is fully buffered and compares the immutable project/trace/root/start
    identity before returning anything, so a concurrent latest-state change
    fails closed rather than targeting a stale span in the evaluation mapping.
    """

    descriptors = _trace_any_span_filter_descriptors(ui_filters, project_id=project_id)
    if not rows or not descriptors:
        return rows

    if witness_batch_size < 1 or witness_wall_ms_per_query < 1:
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    required_queries = ceil(len(rows) / witness_batch_size)
    if required_queries > _EVAL_TASK_WORKFLOW_MAX_WITNESS_QUERIES:
        raise EvalTaskSelectionRejected(_SAFE_READ_BUDGET_MESSAGE)
    if phase_one_query_count + required_queries > max_query_count:
        raise EvalTaskSelectionRejected(_SAFE_READ_BUDGET_MESSAGE)

    expected_by_trace: dict[str, tuple[str, str, str, datetime]] = {}
    for row in rows:
        identity = _normalized_trace_replay_identity(row, project_id=project_id)
        if identity is None or identity[1] in expected_by_trace:
            raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
        expected_by_trace[identity[1]] = identity

    total_deadline = read_started + total_deadline_seconds
    # Ordinary historical reads reserve one full per-query wall allowance for
    # every exact replay batch. The aggregate-only option is a finite background
    # fail-safe for mechanically bounded workloads; it is not evidence that a
    # dense 100k production workload will complete within the activity wall.
    # Every statement remains capped and the buffered proof still fails
    # atomically at the aggregate deadline.
    remaining_before_replay_ms = int((total_deadline - time.monotonic()) * 1000)
    if remaining_before_replay_ms < _EVAL_TASK_FILTER_CLASSIFY_QUERY_TIMEOUT_MS:
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
    if (
        not aggregate_deadline_only
        and remaining_before_replay_ms < required_queries * witness_wall_ms_per_query
    ):
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)

    replayed_rows: list[dict[str, Any]] = []
    trace_ids = list(expected_by_trace)
    for offset in range(0, len(trace_ids), witness_batch_size):
        remaining_ms = int((total_deadline - time.monotonic()) * 1000)
        if remaining_ms < _EVAL_TASK_FILTER_CLASSIFY_QUERY_TIMEOUT_MS:
            raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
        batch = trace_ids[offset : offset + witness_batch_size]
        try:
            query, query_params = builder.build_filter_match_query(
                batch,
                include_filter_witnesses=True,
            )
        except (TypeError, ValueError):
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE) from None
        if not query:
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
        try:
            result = analytics.execute_ch_query(
                query,
                query_params,
                timeout_ms=_EVAL_TASK_FILTER_CLASSIFY_QUERY_TIMEOUT_MS,
                settings={
                    **witness_read_settings,
                    "max_result_rows": len(batch),
                },
            )
        except (TypeError, ValueError):
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE) from None
        except Exception as exc:
            if (
                not isinstance(exc, TimeoutError)
                and not is_read_budget_error(exc)
                and not is_clickhouse_query_error(exc)
            ):
                raise
            raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE) from None
        replayed_rows.extend(result.data or [])

    replayed_by_trace: dict[str, dict[str, Any]] = {}
    for row in replayed_rows:
        identity = _normalized_trace_replay_identity(row, project_id=project_id)
        if identity is None or identity[1] in replayed_by_trace:
            raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
        if expected_by_trace.get(identity[1]) != identity:
            raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
        replayed_by_trace[identity[1]] = row
    if set(replayed_by_trace) != set(expected_by_trace):
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)

    _validated_trace_filter_witnesses(
        replayed_rows,
        ui_filters=ui_filters,
        project_id=project_id,
    )

    return [replayed_by_trace[trace_id] for trace_id in expected_by_trace]


def iter_desired_rows(
    task: EvalTask, *, batch_size: int = 10_000, ceiling: datetime | None = None
) -> Iterator[list[str]]:
    """Compatibility iterator over one already-buffered membership proof."""

    resolved = resolve_desired_rows(task, ceiling=ceiling)
    yield from _iter_id_batches(list(resolved.matched_ids), batch_size=batch_size)


# Filter keys that may accompany an explicit id list; anything else means the
# task is a real filter query and takes the bounded proof below. A
# date_range is not one: this read doesn't apply it, so a task with ids and a
# range keeps the bounded proof, which does.
_EXPLICIT_ID_COMPANIONS = frozenset({"project_id"})


def _explicit_id_rows(
    task: EvalTask, *, limit: int | None, sampling_rate: float
) -> ResolvedRowSet | None:
    """Rows of a historical task that names its sessions or traces outright
    (Instant eval asks about exactly the rows a person picked) or spans. One ClickHouse
    read confirms the ids belong to the project; the time-sliced bounded proof,
    which exists to page through filter matches, would only add latency here
    and its 30-day default window would drop older rows the person chose."""
    if task.run_type != RunType.HISTORICAL or sampling_rate < 100:
        return None
    filters = task.filters or {}
    key = {
        RowType.SESSIONS: "session_id",
        RowType.TRACES: "trace_id",
        RowType.SPANS: "span_id",
    }.get(task.row_type)
    if key is None:
        return None
    raw = filters.get(key)
    if not isinstance(raw, list | tuple) or not raw:
        return None
    others = {k for k, v in filters.items() if v not in (None, "", [], {})} - {key}
    if others - _EXPLICIT_ID_COMPANIONS:
        return None
    wanted = list(dict.fromkeys(str(v) for v in raw if v not in (None, "")))
    project_id = str(task.project_id)
    with get_reader() as reader:
        if task.row_type == RowType.SESSIONS:
            # Only these sessions (and their remap groups) are read, never the
            # project's spans; each comes back under the id it was asked by.
            present = {
                str(root.trace_session_id)
                for root in reader.roots_by_session_ids(wanted, project_id=project_id)
            }
        elif task.row_type == RowType.TRACES:
            present = set(
                reader.root_ids_by_trace_ids(wanted, project_ids=[project_id])
            )
        else:
            present = {
                str(row["id"])
                for row in reader.list_by_ids(
                    wanted, include_heavy=False, project_id=project_id, columns=["id"]
                )
            }
    ids = tuple(i for i in wanted if i in present)
    # The limit counts rows that exist: cutting before the presence check
    # returned fewer than `limit` when some ids were gone.
    if limit:
        ids = ids[: int(limit)]
    return ResolvedRowSet(ids, ids, True)


def resolve_desired_rows(
    task: EvalTask, *, ceiling: datetime | None = None
) -> ResolvedRowSet:
    """Resolve C and M once, without yielding or writing partial results."""

    # Row limit applies to historical tasks only; continuous runs forever.
    limit = task.spans_limit if task.run_type == RunType.HISTORICAL else None
    sampling_rate = task.sampling_rate if task.sampling_rate is not None else 100.0

    if task.run_type == RunType.CONTINUOUS:
        return _resolve_continuous_rows(
            task,
            ceiling=ceiling,
            sampling_rate=float(sampling_rate),
        )

    # An Instant eval run picked its rows (a hash-ordered sample of a view, or
    # rows handed over) and stored them with their facets; it reads those.
    from tracer.services.instant_eval_rows import resolve_instant_rows

    instant = resolve_instant_rows(task)
    if instant is not None:
        return ResolvedRowSet(instant, instant, True)

    # A strict datetime complement can make the requested interval provably
    # empty (for example ``is_null`` on non-nullable start_time). Preserve the
    # compatibility SQL for non-empty requests, but do zero CH reads when the
    # filter algebra already proves an empty result.
    from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder

    historical_ui_filters = _task_ui_filters(
        task.filters or {}, row_type=task.row_type, bounded_trace_root=True
    )
    if BaseQueryBuilder.analyze_bounded_datetime_filters(
        historical_ui_filters, strict=True
    ).empty:
        return ResolvedRowSet((), (), True)

    explicit = _explicit_id_rows(task, limit=limit, sampling_rate=float(sampling_rate))
    if explicit is not None:
        return explicit

    if (
        task.row_type
        in (RowType.SPANS, RowType.TRACES, RowType.SESSIONS, RowType.VOICE_CALLS)
        and task.run_type == RunType.HISTORICAL
        and limit is not None
    ):
        if float(sampling_rate) <= 0:
            return ResolvedRowSet((), (), True)

        from tracer.services.clickhouse.v2.query_service import (
            V2AnalyticsQueryService,
        )

        bounded_result = _resolve_bounded_historical_span_ids(
            V2AnalyticsQueryService(),
            sql=None,
            params=None,
            project_id=str(task.project_id),
            salt=str(task.id),
            sampling_rate=float(sampling_rate),
            filters=task.filters or {},
            limit=int(limit),
            batch_size=_EVAL_TASK_BUFFERED_ID_LIMIT,
            row_type=task.row_type,
            include_trace_filter_witnesses=True,
        )
        if not isinstance(bounded_result, _BoundedHistoricalResult):
            # Preserve compatibility with test/fallback selectors that return
            # the historical list shape and therefore cannot supply witnesses.
            bounded_result = _BoundedHistoricalResult(
                tuple(str(value) for value in bounded_result)
            )
        return ResolvedRowSet(
            bounded_result.ids,
            bounded_result.ids,
            True,
            bounded_result.trace_filter_witnesses,
        )

    sql, params = _build_sample_query(
        project_id=str(task.project_id),
        row_type=task.row_type,
        salt=str(task.id),
        sampling_rate=float(sampling_rate),
        filters=task.filters or {},
        limit=limit,
    )
    resolved_ids = _resolve_buffered_legacy_ids(
        sql,
        params,
        batch_size=min(_EVAL_TASK_BUFFERED_ID_LIMIT, 10_000),
        limit=int(limit or _EVAL_TASK_BUFFERED_ID_LIMIT),
    )
    resolved = tuple(resolved_ids)
    return ResolvedRowSet(resolved, resolved, True)


def _continuous_classifier_budget_ms(
    *, candidate_count: int, classify_size: int
) -> tuple[int, int | None]:
    """Preflight one finite exact-classification envelope.

    Fast-path discovery is capped at 10k public candidates. A custom-attribute
    trace classifier may safely process only ten identities per statement, so
    a legitimate pass can require 1,000 fully bounded reads. Reserve transport
    headroom separately from the 3 s server deadline. The caller escalates a
    validated candidate set exceeding this preflight to the shared workflow
    budget, which measures actual queries and time without widening statements.
    Return ``None`` for the wall budget when workflow escalation is needed.
    """

    if candidate_count < 0 or classify_size < 1:
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    required_queries = ceil(candidate_count / classify_size) if candidate_count else 0
    budget_ms = (
        _EVAL_TASK_CONTINUOUS_CLASSIFY_FIXED_WALL_MS
        + required_queries * _EVAL_TASK_FILTER_CLASSIFY_WALL_MS_PER_QUERY
    )
    if (
        required_queries > _EVAL_TASK_CONTINUOUS_MAX_CLASSIFY_QUERIES
        or budget_ms > _EVAL_TASK_CONTINUOUS_CLASSIFY_MAX_WALL_MS
    ):
        return required_queries, None
    return required_queries, budget_ms


def _recommended_filter_classify_batch_size(builder: Any, *, maximum: int) -> int:
    """Return a positive builder recommendation without widening ``maximum``."""

    if maximum < 1:
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    recommendation = getattr(builder, "recommended_filter_classify_batch_size", None)
    if not callable(recommendation):
        return maximum
    recommended = recommendation()
    if recommended is None:
        return maximum
    if isinstance(recommended, bool) or not isinstance(recommended, int):
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    if recommended < 1:
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    return min(maximum, recommended)


def _filter_classifier_read_settings(builder: Any) -> dict[str, Any]:
    """Return strict per-statement caps plus a validated block recommendation."""

    settings: dict[str, Any] = {**_EVAL_TASK_FILTER_CLASSIFY_READ_SETTINGS}
    recommendation = getattr(builder, "recommended_filter_classify_read_settings", None)
    if not callable(recommendation):
        return settings
    recommended = recommendation()
    if recommended is None:
        return settings
    allowed_recommendations = {
        "max_block_size",
        "preferred_max_column_in_block_size_bytes",
    }
    if not isinstance(recommended, dict) or set(recommended) - allowed_recommendations:
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    for setting_name in allowed_recommendations:
        recommended_value = recommended.get(setting_name)
        if recommended_value is None:
            continue
        if isinstance(recommended_value, bool) or not isinstance(
            recommended_value, int
        ):
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
        if recommended_value < 1:
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
        existing_value = settings.get(setting_name)
        # A recommendation may tighten an application-qualified default but
        # can never relax it for an eval/task classifier.
        settings[setting_name] = (
            min(existing_value, recommended_value)
            if existing_value is not None
            else recommended_value
        )
    return settings


_SESSION_USER_PRESENCE_OPS = frozenset({"is_null", "is_not_null"})
_SESSION_USER_LOOKUP_TIMEOUT_MS = 30_000
_CLICKHOUSE_CLIENT_LOGGER = "tracer.services.clickhouse.client"
# Set while a session task's user labels are looked up.
_session_user_lookup: ContextVar[bool] = ContextVar(
    "session_user_lookup", default=False
)


def _without_user_lookup_failures(record: logging.LogRecord) -> bool:
    # The ClickHouse client logs a failed read with the server's error text,
    # and that text can quote the labels bound into the lookup. Its other
    # records name only the statement's placeholders.
    return record.levelno < logging.ERROR or not _session_user_lookup.get()


def _session_user_labels(ui_filters: list[dict[str, Any]]) -> tuple[str, ...]:
    """The user labels a session task's native User ID filters name, checked
    before any read.

    An operator the Sessions view can't apply is refused, and so is a positive
    selection that names no user: read as the Sessions view reads it, that
    filter would be dropped and every session would match.
    """

    from tracer.services.instant_eval_rows import _USER_OPS
    from tracer.services.user_filter_capabilities import is_native_user_id_filter
    from tracer.utils.filters import FilterEngine

    labels: dict[str, None] = {}
    for item in ui_filters:
        if not is_native_user_id_filter(item):
            continue
        _, config = FilterEngine._normalize_filter_params(item)
        op = config.get("filter_op") or "in"
        if op not in _USER_OPS:
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
        if op in _SESSION_USER_PRESENCE_OPS:
            continue
        values = config.get("filter_value")
        values = values if isinstance(values, list) else [values]
        values = [str(value) for value in values if value not in (None, "")]
        if not values and op in ("in", "equals"):
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
        labels.update(dict.fromkeys(values))
    return tuple(labels)


def _read_session_user_ids(
    analytics: Any,
    project_id: str,
    labels: tuple[str, ...],
    *,
    cap_ms: int,
) -> dict[str, list[str]]:
    """Every label's user ids in this project, from one read.

    Labels are external user identifiers, so the read runs with the driver's
    statement logging, the client's failure record and the query span
    suppressed, and a failure keeps only its error class. A timeout or brief
    ClickHouse outage is retried later, as one in discovery is; any other
    failure is raised. Either way the cursor never moves past sessions the
    filter could not be checked against.
    """

    from tracer.services.clickhouse.client import _quiet_retained_driver

    found: dict[str, list[str]] = {label: [] for label in labels}
    if not labels:
        return found
    # Filter at the emitter: ancestor logger filters don't see propagated
    # records. Adding the same filter again is a no-op.
    logging.getLogger(_CLICKHOUSE_CLIENT_LOGGER).addFilter(
        _without_user_lookup_failures
    )
    lookup = _session_user_lookup.set(True)
    try:
        with _quiet_retained_driver():
            result = analytics.execute_ch_query(
                "SELECT user_id, toString(end_user_id) AS end_user_id "
                "FROM end_users FINAL "
                "WHERE project_id = toUUID(%(project_id)s) AND is_deleted = 0 "
                "AND user_id IN %(labels)s",
                {"project_id": str(project_id), "labels": tuple(labels)},
                timeout_ms=cap_ms,
                settings={},
                server_execution_cap_ms=cap_ms,
            )
    except Exception as exc:  # noqa: BLE001 - every failure is re-raised as one of two errors that carry no query text
        # Stands in for the client's failure record: class, code and count only.
        logger.warning(
            "eval_task_session_user_lookup_failed",
            error_type=type(exc).__name__,
            error_code=getattr(exc, "code", None),
            label_count=len(labels),
        )
        if (
            not isinstance(exc, TimeoutError)
            and not is_read_budget_error(exc)
            and not is_clickhouse_query_error(exc)
        ):
            raise RuntimeError(f"User lookup failed: {type(exc).__name__}") from None
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE) from None
    finally:
        _session_user_lookup.reset(lookup)
    for row in result.data or []:
        ids = found.get(str(row.get("user_id")))
        if ids is not None and row.get("end_user_id"):
            ids.append(str(row["end_user_id"]))
    return found


def _combined_session_user_leaves(
    leaves: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Resolved User ID leaves as the session classifier must read them.

    The classifier answers a presence check alone and ignores any user id
    leaf beside it. A user id leaf already requires a user, so "has a user"
    beside one adds nothing; "has no user" beside one, or both presence checks
    together, matches no session.
    """

    from tracer.services.clickhouse.query_builders.base import NIL_UUID

    presence = {
        leaf["filter_config"]["filter_op"]
        for leaf in leaves
        if leaf["filter_config"]["filter_op"] in _SESSION_USER_PRESENCE_OPS
    }
    by_id = [
        leaf
        for leaf in leaves
        if leaf["filter_config"]["filter_op"] not in _SESSION_USER_PRESENCE_OPS
    ]
    if not presence or (not by_id and len(presence) == 1):
        return leaves
    if presence == {"is_not_null"}:
        return by_id
    return [
        {
            "column_id": "end_user_id",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": [NIL_UUID],
            },
        }
    ]


def _resolve_session_user_filters(
    analytics: Any,
    project_id: str,
    ui_filters: list[dict[str, Any]],
    *,
    budget: Any | None = None,
) -> list[dict[str, Any]]:
    """A session task's native User ID filters, read as the Sessions view and
    Ask read them: each user label resolved to that project's user ids on
    every pass, so a user first seen after the task was saved is still
    matched. The session builder can't read the label itself.

    The lookup takes one statement of ``budget`` (the workflow's shared read
    budget) when there is one, and one bounded statement otherwise.
    """

    from tracer.services.instant_eval_rows import _session_user_filters
    from tracer.services.user_filter_capabilities import is_native_user_id_filter

    native = [item for item in ui_filters if is_native_user_id_filter(item)]
    if not native:
        return ui_filters
    labels = _session_user_labels(native)
    found: dict[str, list[str]] = {}
    if labels:
        cap_ms = (
            budget.timeout_ms()
            if budget is not None
            else _SESSION_USER_LOOKUP_TIMEOUT_MS
        )
        found = _read_session_user_ids(analytics, project_id, labels, cap_ms=cap_ms)
    leaves = _session_user_filters(
        project_id, native, lookup=lambda label: found.get(label, [])
    )
    return [
        *(item for item in ui_filters if not is_native_user_id_filter(item)),
        *_combined_session_user_leaves(leaves),
    ]


def _resolve_continuous_rows(
    task: EvalTask,
    *,
    ceiling: datetime | None,
    sampling_rate: float,
) -> ResolvedRowSet:
    """Resolve an arrival delta C, then classify C against complete latest M."""

    from tracer.selectors.eval_tasks.continuous_candidates import (
        ContinuousCandidateOverflow,
        ContinuousCandidateQueryCapExceeded,
        ContinuousCandidateReadError,
        ContinuousWorkflowReadBudget,
        discover_continuous_candidates,
        sample_public_ids,
    )
    from tracer.services.clickhouse.v2.dispatch import get_v2_class
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    floor = _continuous_floor(task)
    if floor is None:
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    frozen_ceiling = ceiling or datetime.now(UTC)
    if frozen_ceiling.tzinfo is None:
        frozen_ceiling = frozen_ceiling.replace(tzinfo=UTC)
    if floor.tzinfo is None:
        floor = floor.replace(tzinfo=UTC)
    full_state = task.continuous_cursor is None
    ui_filters = _task_ui_filters(
        task.filters or {},
        row_type=task.row_type,
        bounded_trace_root=True,
        include_legacy_date_range=False,
    )
    from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder

    if BaseQueryBuilder.analyze_bounded_datetime_filters(ui_filters, strict=True).empty:
        # This is a global predicate proof, not merely an empty arrival delta.
        # Mark it FULL so reconciliation can remove every pending stale row
        # without issuing any ClickHouse query.
        return ResolvedRowSet((), (), True, window_floor=floor)
    analytics = V2AnalyticsQueryService()
    try:
        if task.row_type == RowType.SESSIONS:
            # Checked before any read; the labels are resolved only once a
            # candidate needs classifying.
            _session_user_labels(ui_filters)
        # Discovery reads the saved filters. Resolved user ids would hide the
        # user changes a User ID filter depends on, such as a label moving to
        # another user.
        discover = partial(
            discover_continuous_candidates,
            analytics,
            project_id=str(task.project_id),
            row_type=task.row_type,
            filters=ui_filters,
            floor=floor,
            ceiling=frozen_ceiling,
            salt=str(task.id),
            sampling_rate=sampling_rate,
            deadline_seconds=_EVAL_TASK_CONTINUOUS_DISCOVERY_SECONDS,
        )
        workflow_budget = None
        try:
            candidates = discover(
                minimum_ceiling=(
                    floor + CONTINUOUS_MIN_PROOF_WINDOW if not full_state else None
                ),
            )
        except (ContinuousCandidateOverflow, ContinuousCandidateQueryCapExceeded):
            # A small filtered result can still require reading a dense arrival
            # window. Restart its complete proof with keyset pages under one
            # background-workflow budget; never publish the fast path's prefix.
            workflow_budget = ContinuousWorkflowReadBudget(
                row_type=task.row_type,
                deadline_seconds=_EVAL_TASK_WORKFLOW_EXACT_SECONDS,
            )
            candidates = discover(workflow_budget=workflow_budget)
        if not candidates.classifier_ids:
            return ResolvedRowSet(
                candidates.public_ids,
                (),
                full_state,
                covered_through=candidates.covered_through,
                window_floor=floor,
            )
        if task.row_type == RowType.SESSIONS:
            ui_filters = _resolve_session_user_filters(
                analytics,
                str(task.project_id),
                ui_filters,
                budget=workflow_budget,
            )

        query_type, key_field = _BUILDER_BY_ROW_TYPE[task.row_type]
        builder_kwargs: dict[str, Any] = {
            "project_id": str(task.project_id),
            "filters": ui_filters,
            "bounded_internal_scan": True,
        }
        annotation_label_ids = _annotation_label_ids_for_filters(
            str(task.project_id), ui_filters
        )
        # Continuous reconciliation classifies finite identity batches.
        # Resolve annotation completeness once for the operation and preserve
        # an explicit empty project label set as authoritative.  Otherwise
        # span/session builders collapse ``[]`` into unknown metadata and
        # ``has_annotation`` silently degrades to a simple Score-existence
        # check instead of matching the public all-configured-label contract.
        builder_kwargs["annotation_label_ids"] = list(annotation_label_ids)
        eval_config_ids = _eval_config_ids_for_filters(str(task.project_id), ui_filters)
        if eval_config_ids is not None and task.row_type in {
            RowType.SPANS,
            RowType.TRACES,
            RowType.SESSIONS,
            RowType.VOICE_CALLS,
        }:
            # Continuous reconciliation may classify hundreds of finite
            # batches. Resolve the project fence once for the operation and
            # reuse it instead of falling back to PostgreSQL during every SQL
            # compilation. An explicit empty list remains authoritative.
            builder_kwargs["eval_config_ids"] = list(eval_config_ids)
        eval_filter_metadata = _eval_filter_metadata_for_filters(
            str(task.project_id), ui_filters
        )
        if eval_filter_metadata is not None:
            builder_kwargs["eval_filter_metadata"] = eval_filter_metadata
        if task.row_type in (RowType.SPANS, RowType.TRACES):
            builder_kwargs["bounded_identity_only"] = True
        if task.row_type == RowType.TRACES:
            builder_kwargs["bounded_bulk_scan"] = True
        builder = get_v2_class(query_type)(**builder_kwargs)
        if not builder.supports_bounded_filter_scan():
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)

        classify_size = _EVAL_TASK_CLASSIFY_BATCH_SIZE
        classify_size = _recommended_filter_classify_batch_size(
            builder,
            maximum=classify_size,
        )
        required_queries, classify_budget_ms = _continuous_classifier_budget_ms(
            candidate_count=len(candidates.classifier_ids),
            classify_size=classify_size,
        )
        if workflow_budget is None:
            if classify_budget_ms is None:
                # Validated small classifier batches can exceed the fast
                # preflight even when discovery itself fits. Keep its complete
                # candidate proof and escalate classification as well.
                workflow_budget = ContinuousWorkflowReadBudget(
                    row_type=task.row_type,
                    deadline_seconds=_EVAL_TASK_WORKFLOW_EXACT_SECONDS,
                )
                workflow_budget.record_rows(
                    [{"id": value} for value in candidates.public_ids]
                )
            else:
                deadline = time.monotonic() + classify_budget_ms / 1_000
        if workflow_budget is not None:
            # Large scans consume actual bounded statements/time, sharing the
            # discovery envelope instead of multiplying a worst-case timeout
            # estimate by every candidate or resetting budgets for each page.
            deadline = workflow_budget.deadline
        classify_read_settings = _filter_classifier_read_settings(builder)
        matched: list[str] = []
        matched_rows: list[dict[str, Any]] = []
        executed_queries = 0
        for offset in range(0, len(candidates.classifier_ids), classify_size):
            remaining_ms = int((deadline - time.monotonic()) * 1_000)
            # Do not start an exact classifier with a token timeout that has no
            # realistic chance to finish. A failed final batch invalidates the
            # whole buffered proof, so fail closed before adding more CH load.
            if remaining_ms < _EVAL_TASK_FILTER_CLASSIFY_QUERY_TIMEOUT_MS:
                raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
            batch = list(candidates.classifier_ids[offset : offset + classify_size])
            query, params = builder.build_filter_match_query(
                batch,
                candidate_full_state=True,
            )
            if not query:
                raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
            if workflow_budget is not None:
                workflow_budget.timeout_ms()
            try:
                result = analytics.execute_ch_query(
                    query,
                    params,
                    timeout_ms=_EVAL_TASK_FILTER_CLASSIFY_QUERY_TIMEOUT_MS,
                    settings={
                        **classify_read_settings,
                        "max_result_rows": len(batch),
                        "result_overflow_mode": "throw",
                    },
                )
            except Exception as exc:
                if (
                    not isinstance(exc, TimeoutError)
                    and not is_read_budget_error(exc)
                    and not is_clickhouse_query_error(exc)
                ):
                    raise
                raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE) from None
            executed_queries += 1
            result_key = (
                "root_span_id" if task.row_type == RowType.VOICE_CALLS else key_field
            )
            result_rows = list(result.data or [])
            if workflow_budget is not None:
                workflow_budget.record_rows(result_rows)
            matched_rows.extend(result_rows)
            matched.extend(
                str(row[result_key])
                for row in result_rows
                if row.get(result_key) not in (None, "")
            )

        if executed_queries != required_queries:
            raise EvalTaskSelectionRejected(_SAFE_READ_BUDGET_MESSAGE)

        matched_ids = tuple(sorted(dict.fromkeys(matched)))
        if task.row_type == RowType.VOICE_CALLS:
            matched_ids = sample_public_ids(
                analytics,
                matched_ids,
                salt=str(task.id),
                sampling_rate=sampling_rate,
                deadline_seconds=_EVAL_TASK_CONTINUOUS_SAMPLING_SECONDS,
                workflow_budget=workflow_budget,
            )
        # A classifier may only admit public identities proved by C. This also
        # fences malformed/multi-root output before reconciliation can write.
        candidate_public = set(candidates.public_ids)
        matched_ids = tuple(value for value in matched_ids if value in candidate_public)
        witnesses: tuple[TraceFilterWitness, ...] = ()
        if task.row_type == RowType.TRACES:
            matched_set = set(matched_ids)
            matched_witness_rows = [
                row
                for row in matched_rows
                if str(row.get("trace_id") or "") in matched_set
            ]
            # Child-attribute eval binding is part of the exact membership
            # proof. Never admit a trace while silently dropping a missing or
            # malformed witness from a later classifier batch.
            witnesses = _validated_trace_filter_witnesses(
                matched_witness_rows,
                ui_filters=ui_filters,
                project_id=str(task.project_id),
            )
        return ResolvedRowSet(
            candidates.public_ids,
            matched_ids,
            full_state,
            witnesses,
            covered_through=candidates.covered_through,
            window_floor=floor,
        )
    except EvalTaskReadBudgetExceeded:
        raise
    except ContinuousCandidateOverflow:
        raise EvalTaskSelectionRejected(_SAFE_ROW_LIMIT_MESSAGE) from None
    except ContinuousCandidateQueryCapExceeded:
        raise EvalTaskSelectionRejected(_SAFE_READ_BUDGET_MESSAGE) from None
    except ContinuousCandidateReadError:
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE) from None
    except (TypeError, ValueError):
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE) from None


def _resolve_bounded_historical_span_ids(
    analytics,
    *,
    sql: str | None,
    params: dict[str, Any] | None,
    project_id: str,
    salt: str,
    sampling_rate: float,
    filters: dict,
    limit: int,
    batch_size: int,
    row_type: str = RowType.SPANS,
    include_trace_filter_witnesses: bool = False,
    workflow_exact: bool = False,
) -> list[str] | _BoundedHistoricalResult:
    """Resolve a complete historical span/trace/session/voice set with bounded reads.

    Adjacent time slices produce only candidate identities. Every candidate is
    then reclassified against global latest state before it can be returned.
    The complete prefix stays buffered until the reader proves it; a timeout,
    query cap, unsupported filter, or incomplete scan raises a sanitized error
    and never leaks a partial task row set.
    """

    def resolved_result(
        ids: Iterable[str],
        rows: Iterable[dict[str, Any]] = (),
        *,
        ui_filters: list[dict[str, Any]] | None = None,
    ) -> list[str] | _BoundedHistoricalResult:
        normalized_ids = tuple(str(value) for value in ids)
        if not include_trace_filter_witnesses:
            return list(normalized_ids)
        witnesses: tuple[TraceFilterWitness, ...] = ()
        if row_type == RowType.TRACES and ui_filters is not None:
            witnesses = _validated_trace_filter_witnesses(
                rows,
                ui_filters=ui_filters,
                project_id=str(project_id),
            )
        return _BoundedHistoricalResult(normalized_ids, witnesses)

    if limit <= 0:
        return resolved_result(())
    if row_type not in (
        RowType.SPANS,
        RowType.TRACES,
        RowType.SESSIONS,
        RowType.VOICE_CALLS,
    ):
        raise ValueError(
            "Bounded historical resolution supports spans, traces, sessions, "
            "and voice calls"
        )
    if not 0 <= float(sampling_rate) <= 100:
        raise ValueError("sampling_rate must be between 0 and 100")

    from tracer.selectors.trace_filter_reads import (
        bounded_numbered_page_depth_exceeded,
        read_bounded_filter_page,
    )
    from tracer.services.clickhouse.v2.dispatch import get_v2_class

    ui_filters = _task_ui_filters(
        filters,
        row_type=row_type,
        bounded_trace_root=True,
    )
    annotation_label_ids = _annotation_label_ids_for_filters(
        str(project_id), ui_filters
    )
    eval_config_ids = _eval_config_ids_for_filters(str(project_id), ui_filters)
    eval_filter_metadata = _eval_filter_metadata_for_filters(
        str(project_id), ui_filters
    )
    # Exactly 10k already exceeds the interactive 128-query proof for the
    # shape-specific classifiers (and for trace witness replay). Route the
    # boundary value through the background-workflow contract as well.
    workflow_exact = workflow_exact or limit >= _EVAL_TASK_WORKFLOW_EXACT_THRESHOLD
    bounded_limit = int(limit)

    query_type, key_field = _BUILDER_BY_ROW_TYPE[row_type]
    # Voice classifiers are candidate-scoped by trace, but the public task
    # identity is the canonical conversation root span returned as
    # ``root_span_id``. The bounded reader therefore keysets/de-duplicates on
    # trace_id and maps only fully classified rows to task IDs below.
    reader_key_field = "trace_id" if row_type == RowType.VOICE_CALLS else key_field
    trace_any_span_witnesses = bool(
        row_type == RowType.TRACES
        and include_trace_filter_witnesses
        and _trace_any_span_filter_descriptors(ui_filters, project_id=str(project_id))
    )
    trace_witness_required = trace_any_span_witnesses
    builder_kwargs: dict[str, Any] = {
        "project_id": str(project_id),
        "filters": ui_filters,
        "bounded_internal_scan": True,
        "bounded_identity_only": True,
        "bounded_bulk_scan": row_type == RowType.TRACES,
        "bounded_sampling_salt": str(salt),
        "bounded_sampling_rate": float(sampling_rate),
        "annotation_label_ids": list(annotation_label_ids),
    }
    if eval_config_ids is not None and row_type in {
        RowType.SPANS,
        RowType.TRACES,
        RowType.SESSIONS,
        RowType.VOICE_CALLS,
    }:
        builder_kwargs["eval_config_ids"] = list(eval_config_ids)
    if eval_filter_metadata is not None:
        builder_kwargs["eval_filter_metadata"] = eval_filter_metadata
    if row_type == RowType.TRACES:
        # Interactive trace tasks first prove membership/order without the
        # expensive child-witness projection, then replay only their selected
        # prefix. A workflow task switches this flag below after the exact
        # envelope cutover has been calculated from the same safe batch shape.
        builder_kwargs["bounded_include_filter_witnesses"] = False
    builder = get_v2_class(query_type)(
        **builder_kwargs,
    )
    if not builder.supports_bounded_filter_scan():
        # Never fall back to the broad compatibility statement for a filter
        # the latest-state candidate classifier cannot prove. In particular,
        # eval/annotation predicates must remain candidate-scoped.
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)

    try:
        start_date, end_date = builder.parse_time_range(ui_filters)
    except (TypeError, ValueError):
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE) from None
    if not isinstance(start_date, datetime) or not isinstance(end_date, datetime):
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    if start_date >= end_date:
        return resolved_result(())
    # Missing bounds are relative to utcnow(), including one-sided and
    # complement filters. Freeze both edges for every builder call and any
    # workflow escalation, retaining the original predicates and exclusions.
    ui_filters = [
        *ui_filters,
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [start_date, end_date],
            },
        },
    ]
    builder.filters = ui_filters
    builder_kwargs["filters"] = ui_filters

    classify_batch_size = _recommended_filter_classify_batch_size(
        builder,
        maximum=_EVAL_TASK_CLASSIFY_BATCH_SIZE,
    )
    trace_witness_batch_size = _EVAL_TASK_TRACE_WITNESS_BATCH_SIZE
    trace_witness_wall_ms_per_query = _EVAL_TASK_TRACE_WITNESS_WIDE_WALL_MS_PER_QUERY
    trace_witness_read_settings: dict[str, Any] = {}
    if trace_witness_required:
        trace_witness_batch_size = _recommended_filter_classify_batch_size(
            builder,
            maximum=_EVAL_TASK_TRACE_WITNESS_BATCH_SIZE,
        )
        trace_witness_wall_ms_per_query = (
            _EVAL_TASK_FILTER_CLASSIFY_WALL_MS_PER_QUERY
            if trace_witness_batch_size < _EVAL_TASK_TRACE_WITNESS_BATCH_SIZE
            else _EVAL_TASK_TRACE_WITNESS_WIDE_WALL_MS_PER_QUERY
        )
        trace_witness_read_settings = {
            **_filter_classifier_read_settings(builder),
            **_EVAL_TASK_TRACE_WITNESS_EXTRA_READ_SETTINGS,
        }
        classify_batch_size = min(
            classify_batch_size,
            _EVAL_TASK_TRACE_MEMBERSHIP_BATCH_SIZE,
        )
        # Route before phase one whenever the requested prefix cannot fit both
        # the interactive statement reserve and its production-qualified wall
        # reserve. Custom attributes use ten identities per statement and must
        # therefore enter the workflow envelope much earlier than built-ins.
        witness_queries_for_limit = ceil(bounded_limit / trace_witness_batch_size)
        workflow_exact = workflow_exact or (
            witness_queries_for_limit > _EVAL_TASK_TRACE_WITNESS_QUERY_RESERVE
            or witness_queries_for_limit * trace_witness_wall_ms_per_query
            > int(_EVAL_TASK_TRACE_WITNESS_SECONDS_RESERVE * 1_000)
        )

    # Move to the background-workflow envelope at the exact mechanical point
    # where page zero plus its sentinel cannot fit the interactive statement
    # budget. This removes the old medium-limit cliff while keeping one
    # newest-first ordering contract on both sides of the transition.
    interactive_query_count = _EVAL_TASK_MAX_READ_ATTEMPTS
    if trace_witness_required:
        interactive_query_count -= _EVAL_TASK_TRACE_WITNESS_QUERY_RESERVE
    seed_batch_size = min(200, _EVAL_TASK_MAX_CANDIDATES)
    seed_batch_recommendation = getattr(
        builder, "recommended_filter_seed_batch_size", None
    )
    if callable(seed_batch_recommendation):
        recommended_seed_batch_size = seed_batch_recommendation()
        if recommended_seed_batch_size is not None:
            seed_batch_size = min(
                _EVAL_TASK_MAX_CANDIDATES,
                max(1, int(recommended_seed_batch_size)),
            )
    preflight_classify_batch_size = classify_batch_size
    fallback_batch_recommendation = getattr(
        builder,
        "recommended_filter_candidate_witness_fallback_classify_batch_size",
        None,
    )
    if callable(fallback_batch_recommendation):
        fallback_batch_size = fallback_batch_recommendation()
        if fallback_batch_size is not None:
            preflight_classify_batch_size = min(
                preflight_classify_batch_size,
                max(1, int(fallback_batch_size)),
            )
    identity_only_capability = getattr(
        builder, "use_identity_only_filter_classification", None
    )
    hydration_query_reserve = int(
        callable(identity_only_capability) and identity_only_capability()
    )
    workflow_exact = workflow_exact or bounded_numbered_page_depth_exceeded(
        page_number=0,
        page_size=bounded_limit,
        max_seed_attempts=_EVAL_TASK_MAX_READ_ATTEMPTS,
        max_candidates=_EVAL_TASK_MAX_CANDIDATES,
        max_query_count=interactive_query_count,
        classify_batch_size=preflight_classify_batch_size,
        seed_batch_size=seed_batch_size,
        reserved_query_count=hydration_query_reserve,
    )
    workflow_one_phase_trace_witnesses = bool(trace_witness_required and workflow_exact)
    if workflow_one_phase_trace_witnesses:
        # A workflow does not need the interactive membership-then-replay
        # split. Carry each canonical root and all child-filter witnesses in
        # the same exact classifier result, so one frozen latest-state pass is
        # both the membership and binding proof. Rebuild instead of mutating an
        # initialized builder so every capability/recommendation sees the
        # witness-carrying contract consistently.
        builder_kwargs["bounded_include_filter_witnesses"] = True
        builder = get_v2_class(query_type)(**builder_kwargs)
        if not builder.supports_bounded_filter_scan():
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
        classify_batch_size = _recommended_filter_classify_batch_size(
            builder,
            maximum=_EVAL_TASK_TRACE_WITNESS_BATCH_SIZE,
        )
        if (
            ceil((bounded_limit + 1) / classify_batch_size)
            > _EVAL_TASK_WORKFLOW_MAX_WITNESS_QUERIES
        ):
            raise EvalTaskSelectionRejected(_SAFE_READ_BUDGET_MESSAGE)

    read_started = time.monotonic()
    phase_one_deadline_seconds = _EVAL_TASK_HISTORICAL_READ_SECONDS
    phase_one_query_count = _EVAL_TASK_MAX_READ_ATTEMPTS
    phase_one_seed_attempts = _EVAL_TASK_MAX_READ_ATTEMPTS
    if trace_witness_required:
        phase_one_deadline_seconds = (
            _EVAL_TASK_HISTORICAL_READ_SECONDS
            - _EVAL_TASK_TRACE_WITNESS_SECONDS_RESERVE
        )
        # Trace tasks reserve the final fourteen seconds for exact
        # witness replay. The replay preflights the actual phase-one query count
        # plus its exact number of builder-qualified batches before reading.
        phase_one_query_count -= _EVAL_TASK_TRACE_WITNESS_QUERY_RESERVE
    if workflow_exact:
        # Reconciliation is a heartbeating workflow activity, not an HTTP
        # request. Let it prove a real 100k prefix in finite 512-row seeds while
        # every individual ClickHouse statement retains the production-safe
        # 3-second/single-thread/read-byte limits.
        phase_one_deadline_seconds = _EVAL_TASK_WORKFLOW_EXACT_SECONDS
        phase_one_query_count = _EVAL_TASK_WORKFLOW_MAX_QUERY_COUNT
        phase_one_seed_attempts = _EVAL_TASK_WORKFLOW_MAX_SEED_ATTEMPTS

    # Ordered root discovery can legitimately scan more than one custom
    # classifier statement. Keep the common execution/thread/memory/byte caps
    # on every statement, while scoping the 2,048 block-size cap to the
    # expensive custom classifier/witness query itself.
    bounded_read_settings = _filter_classifier_read_settings(builder)
    classifier_only_setting_names = {
        "max_block_size",
        "preferred_max_column_in_block_size_bytes",
    }
    bounded_classify_read_settings = {
        setting_name: bounded_read_settings.pop(setting_name)
        for setting_name in classifier_only_setting_names
        if setting_name in bounded_read_settings
    }
    if workflow_one_phase_trace_witnesses:
        bounded_classify_read_settings.update(
            _EVAL_TASK_TRACE_WITNESS_EXTRA_READ_SETTINGS
        )

    try:
        page = read_bounded_filter_page(
            builder=builder,
            analytics=analytics,
            filters=ui_filters,
            key_field=reader_key_field,
            page_number=0,
            page_size=bounded_limit,
            deadline_ms=int(phase_one_deadline_seconds * 1000),
            max_seed_attempts=phase_one_seed_attempts,
            max_candidates=_EVAL_TASK_MAX_CANDIDATES,
            max_query_count=phase_one_query_count,
            classify_batch_size=classify_batch_size,
            read_settings=bounded_read_settings,
            classify_read_settings=bounded_classify_read_settings,
            workflow_exact=workflow_exact,
            exact_population_time_discovery=row_type == RowType.SPANS,
            query_timeout_ms=_EVAL_TASK_FILTER_CLASSIFY_QUERY_TIMEOUT_MS,
        )
    except (TypeError, ValueError):
        raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE) from None
    except Exception as exc:
        if not is_read_budget_error(exc) and not isinstance(exc, TimeoutError):
            raise
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE) from None

    if (
        not page.complete
        and not workflow_exact
        and page.error_code in _EVAL_TASK_WORKFLOW_ESCALATION_ERROR_CODES
    ):
        # A filter matching fewer rows than the limit must classify the whole
        # window, which can outgrow the interactive envelope at any row limit.
        return _resolve_bounded_historical_span_ids(
            analytics,
            sql=sql,
            params=params,
            project_id=project_id,
            salt=salt,
            sampling_rate=sampling_rate,
            filters={**(filters or {}), "date_range": [start_date, end_date]},
            limit=limit,
            batch_size=batch_size,
            row_type=row_type,
            include_trace_filter_witnesses=include_trace_filter_witnesses,
            workflow_exact=True,
        )
    if not page.complete and page.error_code in _EVAL_TASK_STATEMENT_BUDGET_ERROR_CODES:
        # These codes mean the selector's fixed statement envelope cannot prove
        # this requested prefix. Re-running the same immutable task contract
        # cannot add query capacity, unlike a deadline/resource/drift failure.
        raise EvalTaskSelectionRejected(_SAFE_READ_BUDGET_MESSAGE)
    if not page.complete:
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
    resolved_rows = page.rows
    if workflow_one_phase_trace_witnesses:
        canonical_identities = [
            _normalized_trace_replay_identity(row, project_id=str(project_id))
            for row in resolved_rows
        ]
        if (
            any(identity is None for identity in canonical_identities)
            or any(
                identity is not None and identity[0] != str(project_id)
                for identity in canonical_identities
            )
            or len(
                {
                    identity[1]
                    for identity in canonical_identities
                    if identity is not None
                }
            )
            != len(canonical_identities)
        ):
            raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
        # Validate the complete matrix before returning IDs. A missing or
        # malformed witness in any late classifier batch invalidates the whole
        # buffered workflow result; no partial task can escape.
        _validated_trace_filter_witnesses(
            resolved_rows,
            ui_filters=ui_filters,
            project_id=str(project_id),
        )
    elif trace_witness_required:
        resolved_rows = _replay_historical_trace_filter_witnesses(
            analytics,
            builder=builder,
            rows=page.rows,
            phase_one_query_count=page.query_count,
            read_started=read_started,
            ui_filters=ui_filters,
            project_id=str(project_id),
            witness_batch_size=trace_witness_batch_size,
            witness_wall_ms_per_query=trace_witness_wall_ms_per_query,
            witness_read_settings=trace_witness_read_settings,
            max_query_count=_EVAL_TASK_MAX_READ_ATTEMPTS,
            total_deadline_seconds=_EVAL_TASK_HISTORICAL_READ_SECONDS,
        )
    if row_type == RowType.SPANS:
        identities_by_span_id: dict[str, set[tuple[str, Any]]] = {}
        for row in resolved_rows:
            span_id = str(row.get("id") or "")
            trace_id = str(row.get("trace_id") or "")
            start_time = row.get("start_time")
            if not span_id or not trace_id or start_time is None:
                continue
            identities = identities_by_span_id.setdefault(span_id, set())
            identities.add((trace_id, start_time))
            if len(identities) > 1:
                # EvalTaskEntry's public/storage contract carries only the
                # span ID. It cannot represent two distinct physical spans
                # that reuse that ID, so never silently target one.
                raise EvalTaskSelectionRejected(_SAFE_AMBIGUOUS_SPAN_MESSAGE)
        resolved = list(
            dict.fromkeys(
                str(row[key_field])
                for row in resolved_rows
                if row.get(key_field) not in (None, "")
            )
        )
        return resolved_result(resolved, resolved_rows, ui_filters=ui_filters)
    if row_type == RowType.VOICE_CALLS:
        resolved = list(
            dict.fromkeys(
                str(row["root_span_id"])
                for row in resolved_rows
                if row.get("root_span_id") not in (None, "")
            )
        )
        return resolved_result(resolved, resolved_rows, ui_filters=ui_filters)
    resolved = [
        str(row[key_field])
        for row in resolved_rows
        if row.get(key_field) not in (None, "")
    ]
    return resolved_result(resolved, resolved_rows, ui_filters=ui_filters)


def _resolve_buffered_legacy_ids(
    sql: str,
    params: dict[str, Any],
    *,
    batch_size: int,
    limit: int,
) -> list[str]:
    """Run the compatibility selector without ever exposing a partial prefix."""

    if limit <= 0:
        return []
    resolved: list[str] = []
    reader = get_reader()
    try:
        for batch in reader.stream_query(
            sql,
            params,
            batch_size=batch_size,
            settings=_EVAL_TASK_STREAM_READ_SETTINGS,
        ):
            resolved.extend(str(value) for value in batch)
            if len(resolved) > limit:
                raise EvalTaskSelectionRejected(_SAFE_ROW_LIMIT_MESSAGE)
    except Exception as exc:
        if isinstance(exc, EvalTaskReadBudgetExceeded):
            raise
        if (
            not isinstance(exc, TimeoutError)
            and not is_read_budget_error(exc)
            and not is_clickhouse_query_error(exc)
        ):
            raise
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE) from None
    finally:
        reader.close()
    return resolved


def _iter_id_batches(row_ids: list[str], *, batch_size: int) -> Iterator[list[str]]:
    if batch_size <= 0:
        raise ValueError("batch_size must be greater than zero")
    for offset in range(0, len(row_ids), batch_size):
        yield row_ids[offset : offset + batch_size]


def _validated_task_filter_items(
    task_filters: dict[str, Any], key: str
) -> list[dict[str, Any]]:
    if key not in task_filters or task_filters[key] is None:
        return []
    values = task_filters[key]
    if not isinstance(values, list):
        raise ValueError(f"{key} must be a list")
    if any(not isinstance(item, dict) for item in values):
        raise ValueError(f"{key} entries must be objects")
    # Tasks saved before the request contract split pasted ids read the same.
    return [split_comma_joined_uuid_members(item) for item in values]


def _validated_task_filters(filters: dict | None) -> dict[str, Any]:
    if filters is None:
        return {}
    if not isinstance(filters, dict):
        raise ValueError("task filters must be an object")
    return filters


_SAMPLING_NORMAL_SPAN_COLUMNS = frozenset(
    {
        "project_id",
        "observation_type",
        "service_name",
        "start_time",
        "trace_id",
        "id",
        "parent_span_id",
        "name",
        "end_time",
        "latency_ms",
        "org_id",
        "project_version_id",
        "end_user_id",
        "trace_session_id",
        "prompt_version_id",
        "prompt_label_id",
        "custom_eval_config_id",
        "status",
        "status_message",
        "model",
        "provider",
        "gen_ai_system",
        "gen_ai_operation",
        "operation_name",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost",
        "input",
        "output",
        "input_length",
        "output_length",
        "input_gcs_url",
        "output_gcs_url",
        "tags",
        "span_events",
        "eval_status",
        "semconv_source",
        "created_at",
        "updated_at",
        "streaming",
        "temperature",
        "top_p",
        "max_tokens",
        # Virtual/aggregate list columns
        "duration",
        "total_cost",
        "traces_count",
        "total_traces_count",
        "spans_count",
        "first_message",
        "last_message",
        "session_id",
        "session",
        "session_start",
        "session_end",
        "trace_name",
        "display_trace_name",
        "has_eval",
        "has_annotation",
        "annotator",
        "my_annotations",
    }
)
_SAMPLING_STRICT_UUID_COLUMNS = frozenset(
    {
        "org_id",
        "project_id",
        "project_version_id",
        "trace_session_id",
        "prompt_version_id",
        "prompt_label_id",
        "custom_eval_config_id",
    }
)
_SAMPLING_NUMERIC_NO_COERCE_OPS = frozenset(
    {
        "is_null",
        "is_not_null",
        "contains",
        "not_contains",
        "starts_with",
        "ends_with",
        "regex",
    }
)


def _validate_finite_number(value: Any, column_id: str) -> None:
    if isinstance(value, bool):
        raise ValueError(f"Filter '{column_id}' requires a numeric value.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Filter '{column_id}' requires a numeric value.") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"Filter '{column_id}' requires a finite numeric value.")


def _validate_uuid_filter_value(value: Any, column_id: str) -> None:
    try:
        uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"Filter '{column_id}' requires a valid UUID value.") from exc


def _validate_sample_ui_filters(ui_filters: list[dict[str, Any]]) -> None:
    """Reject invalid annotation label UUIDs, unknown NORMAL columns, or bad casts before ClickHouse."""
    from tracer.services.clickhouse.query_builders.filters import (
        ClickHouseFilterBuilder,
        normalize_filter_op,
    )

    promoted_columns = (
        frozenset(ClickHouseFilterBuilder.SYSTEM_METRIC_MAP)
        | frozenset(ClickHouseFilterBuilder._ENDUSER_STRING_COLUMNS)
        | frozenset(ClickHouseFilterBuilder.VOICE_SYSTEM_METRIC_EXPRS)
        | frozenset(ClickHouseFilterBuilder.VOICE_SYSTEM_METRIC_STR_MAP)
        | frozenset(ClickHouseFilterBuilder.VOICE_SYSTEM_METRIC_STR_EXPRS)
        | frozenset(ClickHouseFilterBuilder.VOICE_NORMALIZED_SYSTEM_METRIC_EXPRS)
        | frozenset(ClickHouseFilterBuilder.VOICE_PUBLIC_ROOT_SYSTEM_METRIC_EXPRS)
        | _SAMPLING_NORMAL_SPAN_COLUMNS
    )

    for item in ui_filters:
        col_id = item.get("column_id") or item.get("columnId")
        config = item.get("filter_config") or item.get("filterConfig") or {}
        if not isinstance(col_id, str) or not col_id.strip():
            raise ValueError("Filter column_id must be a non-empty string.")
        if not isinstance(config, dict):
            raise ValueError("Filter filter_config must be an object.")

        raw_col_type = (
            config.get("col_type")
            or config.get("colType")
            or ClickHouseFilterBuilder.NORMAL
        )
        col_type = normalize_col_type(str(raw_col_type))
        if isinstance(raw_col_type, str) and raw_col_type.upper() == "METRIC_FIELD":
            col_type = "METRIC_FIELD"
        if col_id.startswith("metric_field:") or str(
            item.get("property_id") or ""
        ).startswith("metric_field:"):
            continue

        if col_type == ClickHouseFilterBuilder.ANNOTATION:
            label_id = col_id.split("**", 1)[0]
            try:
                uuid.UUID(label_id)
            except (ValueError, AttributeError, TypeError) as exc:
                raise ValueError(
                    "Annotation filter column_id must contain a valid UUID."
                ) from exc
            continue

        if (
            col_type == ClickHouseFilterBuilder.NORMAL
            and col_id not in promoted_columns
        ):
            raise ValueError(f"Unsupported filter column: '{col_id}'.")

        filter_op = normalize_filter_op(
            config.get("filter_op") or config.get("filterOp")
        )
        filter_type = normalize_filter_type(
            config.get("filter_type") or config.get("filterType")
        )
        filter_value = config.get("filter_value", config.get("filterValue"))

        if (
            col_type
            in (ClickHouseFilterBuilder.NORMAL, ClickHouseFilterBuilder.SYSTEM_METRIC)
            and filter_type == "number"
            and filter_op not in _SAMPLING_NUMERIC_NO_COERCE_OPS
        ):
            if filter_op in ("between", "not_between"):
                if not isinstance(filter_value, list | tuple) or len(filter_value) != 2:
                    raise ValueError(
                        f"Filter '{col_id}' range requires two numeric values."
                    )
                for member in filter_value:
                    _validate_finite_number(member, col_id)
            elif filter_op in ("in", "not_in"):
                members = (
                    list(filter_value)
                    if isinstance(filter_value, list | tuple)
                    else [filter_value]
                )
                for member in members:
                    _validate_finite_number(member, col_id)
            else:
                _validate_finite_number(filter_value, col_id)

        mapped_col = ClickHouseFilterBuilder.SYSTEM_METRIC_MAP.get(col_id, col_id)
        if (
            col_type
            in (ClickHouseFilterBuilder.NORMAL, ClickHouseFilterBuilder.SYSTEM_METRIC)
            and mapped_col in _SAMPLING_STRICT_UUID_COLUMNS
            and filter_op in ("equals", "not_equals", "in", "not_in")
        ):
            members = (
                list(filter_value)
                if isinstance(filter_value, list | tuple)
                else [filter_value]
            )
            for member in members:
                _validate_uuid_filter_value(member, col_id)


def _validated_date_range(task_filters: dict[str, Any]) -> list[Any] | None:
    if "date_range" not in task_filters or task_filters["date_range"] is None:
        return None
    date_range = task_filters["date_range"]
    if not isinstance(date_range, list | tuple) or len(date_range) != 2:
        raise ValueError("date_range must contain exactly two values")
    if any(value in (None, "") for value in date_range):
        raise ValueError("date_range values must be non-empty")
    return list(date_range)


def _task_ui_filters(
    filters: dict | None,
    *,
    row_type: str | None = None,
    bounded_trace_root: bool = False,
    include_legacy_date_range: bool = True,
) -> list[dict[str, Any]]:
    """Normalize persisted task filters to the list-builder filter contract."""

    task_filters = _validated_task_filters(filters)

    ui_filters: list[dict[str, Any]] = []
    for key in ("filters", "span_attributes_filters"):
        ui_filters.extend(_validated_task_filter_items(task_filters, key))

    date_range = (
        _validated_date_range(task_filters) if include_legacy_date_range else None
    )
    if date_range is not None:
        ui_filters.append(
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [date_range[0], date_range[1]],
                },
            }
        )

    for task_key, column_id in (
        ("span_id", "span_id"),
        ("trace_id", "trace_id"),
        ("session_id", "session_id"),
        ("observation_type", "observation_type"),
    ):
        raw_values = task_filters.get(task_key)
        if raw_values is None:
            continue
        values = (
            [str(value) for value in raw_values if value not in (None, "")]
            if isinstance(raw_values, list | tuple | set)
            else [str(raw_values)]
        )
        if not values:
            continue
        internal_trace_root = (
            bounded_trace_root
            and row_type == RowType.TRACES
            and task_key == "observation_type"
        )
        item = {
            "column_id": column_id,
            "filter_config": {
                "col_type": (
                    "INTERNAL_ROOT_METRIC" if internal_trace_root else "SYSTEM_METRIC"
                ),
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": values,
            },
        }
        if internal_trace_root:
            # FilterItemField rejects unknown keys on external requests.  This
            # second marker keeps the internal col_type from becoming a
            # user-selectable semantic switch if a caller guesses its string.
            item["_eval_task_trace_root"] = True
        ui_filters.append(item)

    if task_filters.get("created_at"):
        ui_filters.append(
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "greater_than",
                    "filter_value": task_filters["created_at"],
                },
            }
        )
    return ui_filters


def _continuous_floor(task: EvalTask) -> datetime | None:
    """Lower arrival/change watermark for a continuous task's desired set.

    A continuous task only evaluates rows that arrive after it starts — it must
    never backfill the project history that pre-dates it. The floor is the
    forward watermark once the reconciler has advanced it, falling back to the
    task's start (then creation) on the first pass. Historical tasks have no
    floor here (they carve their window from ``filters`` + ``spans_limit``).
    """
    if task.run_type != RunType.CONTINUOUS:
        return None
    return task.continuous_cursor or task.start_time or task.created_at


def _build_sample_query(
    *,
    project_id: str,
    row_type: str,
    salt: str,
    sampling_rate: float,
    filters: dict | None,
    limit: int | None,
    created_at_floor: datetime | None = None,
    created_at_ceiling: datetime | None = None,
    source_table: str | None = None,
    resolved_source: ResolvedSpanSource | None = None,
    trace_scoped_span_ids: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Sampled-row-ids SQL for the row_type: take the UI list builder's filtered
    id set and wrap it with deterministic hash sampling, a stable order, and the
    row limit."""
    from tracer.services.clickhouse.v2.dispatch import get_v2_class

    try:
        query_type, id_col = _BUILDER_BY_ROW_TYPE[row_type]
    except KeyError:
        raise ValueError(f"Unsupported row_type: {row_type!r}") from None

    # Reshape the eval task's stored filters into the frontend filter list the UI
    # builder consumes; the date range is read via parse_time_range.
    f = _validated_task_filters(filters)
    ui_filters = _validated_task_filter_items(f, "filters")
    ui_filters.extend(_validated_task_filter_items(f, "span_attributes_filters"))
    dr = _validated_date_range(f)
    if dr is not None:
        ui_filters.append(
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [dr[0], dr[1]],
                },
            }
        )

    for task_key, column_id in (
        ("span_id", "span_id"),
        ("trace_id", "trace_id"),
        ("session_id", "session_id"),
    ):
        raw_values = f.get(task_key)
        if raw_values is None:
            continue
        values = (
            [str(value) for value in raw_values if value not in (None, "")]
            if isinstance(raw_values, list | tuple | set)
            else [str(raw_values)]
        )
        if values:
            ui_filters.append(
                {
                    "column_id": column_id,
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": values,
                    },
                }
            )

    if f.get("created_at"):
        ui_filters.append(
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "greater_than",
                    "filter_value": f["created_at"],
                },
            }
        )

    # Continuous bounds are passed directly to ``build_id_query`` so they bind
    # on arrival time (``created_at``). Injecting the floor into ``ui_filters``
    # would make ``parse_time_range`` apply it to historical ``start_time``.
    source_kwargs = {}
    if resolved_source is not None:
        if (
            resolved_source is not ResolvedSpanSource.SAMPLING
            or source_table is not None
        ):
            raise ValueError("Unsupported resolved sampling source")
        source_table = resolved_source.value
        if row_type == RowType.SESSIONS:
            source_kwargs["resolved_source"] = resolved_source
    _validate_sample_ui_filters(ui_filters)
    builder = get_v2_class(query_type)(
        project_id=str(project_id), filters=ui_filters, **source_kwargs
    )
    if source_table is not None:
        if source_table != "sampling_source":
            raise ValueError("Unsupported internal sampling source")
        builder.TABLE = source_table
    ot = f.get("observation_type")
    observation_types = (
        tuple(str(o) for o in (ot if isinstance(ot, list | tuple | set) else [ot]))
        if ot
        else ()
    )
    id_kwargs = {}
    if trace_scoped_span_ids:
        if row_type != RowType.SPANS or resolved_source is None:
            raise ValueError("Trace-scoped span keys require a resolved span source")
        # Keep root-role lookups on the same winners as the outer filter. A
        # dependency span in another trace must not supply the observation type.
        id_kwargs = {
            "resolved_candidate_spans_table": resolved_source.value,
            "observation_types": observation_types,
        }
    if resolved_source is not None and row_type != RowType.VOICE_CALLS:
        config_ids = _eval_config_ids_for_filters(project_id, ui_filters)
        if config_ids is not None:
            id_kwargs["project_eval_config_ids"] = config_ids
    inner_sql, params = builder.build_id_query(
        created_at_floor=created_at_floor,
        created_at_ceiling=created_at_ceiling,
        **id_kwargs,
    )
    params = {**params, "salt": str(salt), "rate": float(sampling_rate)}

    # observation_type is a legacy top-level key, not a filter-builder column;
    # constrain the id set against spans directly.
    ot_pred = ""
    if observation_types and not trace_scoped_span_ids:
        params["otypes"] = observation_types
        params["ot_project_id"] = str(project_id)
        src = "toString(trace_session_id)" if row_type == "sessions" else id_col
        # For traces, the trace list derives observation_type from the ROOT span
        # (it scans parent_span_id IS NULL), so match root spans only for parity.
        root_pred = (
            " AND (parent_span_id IS NULL OR parent_span_id = '')"
            if row_type == "traces"
            else ""
        )
        # Scope the subquery like the outer scan (project + not-deleted) so it
        # can't match ids from another project or soft-deleted rows.
        ot_pred = (
            f"AND {id_col} IN "
            f"(SELECT {src} FROM {source_table or 'spans'} "
            f"WHERE observation_type IN %(otypes)s "
            f"AND project_id = %(ot_project_id)s AND is_deleted = 0"
            f"{root_pred})"
        )

    limit_sql = ""
    if limit is not None:
        limit_sql = "LIMIT %(lim)s"
        params["lim"] = int(limit)

    # modulo() not `%` — clickhouse-connect treats a literal `%` as a
    # parameter-format marker. Order by the id for a stable limit prefix.
    output_columns = "trace_id, id" if trace_scoped_span_ids else id_col
    sql = (
        f"SELECT {output_columns} FROM ({inner_sql}) "
        f"WHERE modulo(cityHash64(%(salt)s, toString({id_col})), 100) < %(rate)s "
        f"{ot_pred} "
        f"ORDER BY {output_columns} {limit_sql}"
    )
    return sql, params
