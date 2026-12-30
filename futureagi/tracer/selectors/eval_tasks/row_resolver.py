"""Resolve an eval task's desired (in-scope) row set, deterministically.

The "did the row set change?" axis of the reconciler — the counterpart to the
config hash. Resolves the in-scope identity ids (span / trace / session ids, per
the task's row_type). The set is fully buffered before any batch is yielded, so a
failed proof can never create a partial task.

Selection reads the rows of the Observe lists (``eligible_rows``), so the eval
set matches the list endpoints for the same filters; on top of that filtered id
set we apply deterministic hash sampling and the row limit. The entry FKs are
batch-resolved by the materializer later.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

import structlog

from tfc.routers import primary_required
from tracer.models.eval_task import RowType, RunType
from tracer.selectors.eval_tasks.eligible_rows import EligibleRow, EligibleRows
from tracer.services.eval_tasks.cursor_policy import CONTINUOUS_MIN_PROOF_WINDOW
from tracer.services.eval_tasks.selection_failure import SelectionFailure
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.errors import is_read_unavailable_error
from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    resolve_eval_filter_metadata,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import get_reader
from tracer.utils.filter_operators import split_comma_joined_uuid_members

if TYPE_CHECKING:
    from tracer.models.eval_task import EvalTask
    from tracer.selectors.eval_tasks.continuous_candidates import (
        ContinuousWorkflowReadBudget,
    )

logger = structlog.get_logger(__name__)

# Rows of a historical task without a row limit; more are refused.
_EVAL_TASK_BUFFERED_ID_LIMIT = 10_000
# Reconciliation has a three-hour activity timeout. Keep ten minutes outside
# the reads for Python buffering, witness validation, materializer hand-off,
# heartbeats, and scheduler jitter.
_EVAL_TASK_WORKFLOW_EXACT_SECONDS = 170 * 60.0
# The candidates of a continuous pass are first looked for within two minutes,
# then, for a dense window, with the workflow's own budget.
_EVAL_TASK_CONTINUOUS_DISCOVERY_SECONDS = 120.0
_EVAL_TASK_SAMPLING_SECONDS = 120.0
_SAFE_READ_BUDGET_MESSAGE = SelectionFailure.READ_BUDGET
_SAFE_ROW_LIMIT_MESSAGE = SelectionFailure.ROW_LIMIT
_SAFE_AMBIGUOUS_SPAN_MESSAGE = SelectionFailure.AMBIGUOUS_SPAN
_SAFE_UNSUPPORTED_FILTER_MESSAGE = SelectionFailure.UNSUPPORTED_FILTER
_SAFE_ANNOTATION_METADATA_MESSAGE = SelectionFailure.ANNOTATION_METADATA
_SAFE_EVAL_METADATA_MESSAGE = SelectionFailure.EVAL_METADATA


class EvalTaskReadBudgetExceeded(RuntimeError):
    """A task row set could not be proven complete within safe read limits."""


class EvalTaskSelectionRejected(EvalTaskReadBudgetExceeded):
    """A selection this task can never resolve; retrying it changes nothing."""


# -- what the filters name in Postgres -------------------------------------------------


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

    A selection may run many statements. Resolve the project fence once per task
    selection. ``None`` means no has-eval predicate is present; an explicit empty
    tuple is a known empty project set and preserves positive-false/negative-true
    semantics.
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


def eval_metric_filter_ids(ui_filters: list[dict[str, Any]]) -> tuple[str, ...]:
    """Ordered, unique column ids of the EVAL_METRIC leaves."""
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
    return tuple(dict.fromkeys(eval_ids_in_order))


@primary_required
def _eval_filter_metadata_for_filters(
    project_id: str,
    ui_filters: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Freeze eval-value metadata once for every statement of one selection.

    ``None`` means no EVAL_METRIC leaf is present. An explicit mapping is
    authoritative; each malformed or project-external identifier is represented
    by a known empty config set and therefore remains a deterministic no-match.

    Runs on the primary: the frozen metadata decides which rows the pass
    materializes before the cursor moves past them, so a config the user just
    created must not read as a no-match from a lagging replica. Ordinary
    filter browsing calls ``resolve_eval_filter_metadata`` directly and stays
    replica-eligible.
    """

    eval_ids = eval_metric_filter_ids(ui_filters)
    if not eval_ids:
        return None

    from django.db import DatabaseError

    try:
        return {
            eval_id: resolve_eval_filter_metadata(eval_id, [str(project_id)])
            for eval_id in eval_ids
        }
    except DatabaseError:
        raise EvalTaskReadBudgetExceeded(_SAFE_EVAL_METADATA_MESSAGE) from None


def eligible_rows_for_filters(
    project_id: str,
    row_type: str,
    ui_filters: list[dict[str, Any]],
    *,
    all_history: bool = False,
    service: TrajectDbQueryService | None = None,
) -> EligibleRows:
    """The rows that match these filters, with what they name in Postgres
    resolved once. A filter that cannot be stated raises ``ValueError``."""

    if row_type == RowType.SESSIONS:
        ui_filters = _resolve_session_user_filters(project_id, ui_filters)
    return EligibleRows(
        project_id=project_id,
        row_type=row_type,
        filters=ui_filters,
        annotation_label_ids=_annotation_label_ids_for_filters(project_id, ui_filters),
        eval_config_ids=_eval_config_ids_for_filters(project_id, ui_filters),
        eval_filter_metadata=(
            _eval_filter_metadata_for_filters(project_id, ui_filters) or {}
        ),
        all_history=all_history,
        service=service,
    )


# -- the resolved set ------------------------------------------------------------------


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


def trace_filter_witnesses(
    eligible: EligibleRows, rows: Sequence[EligibleRow], *, deadline: ReadDeadline
) -> tuple[TraceFilterWitness, ...]:
    """For each of these traces and each filter any span can meet, the span that
    proved it. All of them, or ``EvalTaskReadBudgetExceeded``: an input mapped to
    "the span that matched" must never be bound to another one."""

    filters = eligible.any_span_filters()
    if not filters or not rows:
        return ()
    found = eligible.witnesses(rows, deadline=deadline)
    if {(one.trace_id, one.ordinal) for one in found} != {
        (row.trace_id, ordinal) for row in rows for ordinal in range(len(filters))
    }:
        # A trace changed since it was selected.
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
    return tuple(
        TraceFilterWitness(
            trace_id=one.trace_id,
            filter_ordinal=one.ordinal,
            column_id=str(_item_key(filters[one.ordinal])),
            col_type=_item_col_type(filters[one.ordinal]),
            project_id=eligible.project_id,
            span_id=one.span_id,
            start_time=one.start_time,
        )
        for one in found
    )


def _item_key(item: dict[str, Any]) -> Any:
    return item.get("column_id") or item.get("columnId")


def _item_col_type(item: dict[str, Any]) -> str:
    config = item.get("filter_config") or item.get("filterConfig") or {}
    return str(config.get("col_type") or config.get("colType") or "")


def iter_desired_rows(
    task: EvalTask, *, batch_size: int = 10_000, ceiling: datetime | None = None
) -> Iterator[list[str]]:
    """Compatibility iterator over one already-buffered membership proof."""

    if batch_size <= 0:
        raise ValueError("batch_size must be greater than zero")
    ids = list(resolve_desired_rows(task, ceiling=ceiling).matched_ids)
    for offset in range(0, len(ids), batch_size):
        yield ids[offset : offset + batch_size]


# Filter keys that may accompany an explicit id list; anything else means the
# task is a real filter query and takes the full selection below. A
# date_range is not one: this read doesn't apply it, so a task with ids and a
# range keeps the full selection, which does.
_EXPLICIT_ID_COMPANIONS = frozenset({"project_id"})


def _explicit_id_rows(
    task: EvalTask, *, limit: int | None, sampling_rate: float
) -> ResolvedRowSet | None:
    """Rows of a historical task that names its sessions or traces outright
    (Instant eval asks about exactly the rows a person picked) or spans. One
    TrajectDB read confirms the ids belong to the project; the full selection,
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
    # empty (for example ``is_null`` on non-nullable start_time): no read then.
    ui_filters = _task_ui_filters(
        task.filters or {}, row_type=task.row_type, bounded_trace_root=True
    )
    if BaseQueryBuilder.analyze_bounded_datetime_filters(ui_filters, strict=True).empty:
        return ResolvedRowSet((), (), True)

    explicit = _explicit_id_rows(task, limit=limit, sampling_rate=float(sampling_rate))
    if explicit is not None:
        return explicit
    return _resolve_historical_rows(
        project_id=str(task.project_id),
        row_type=task.row_type,
        ui_filters=ui_filters,
        salt=str(task.id),
        sampling_rate=float(sampling_rate),
        limit=limit,
    )


def _resolve_historical_rows(
    *,
    project_id: str,
    row_type: str,
    ui_filters: list[dict[str, Any]],
    salt: str,
    sampling_rate: float,
    limit: int | None,
) -> ResolvedRowSet:
    """The newest ``limit`` sampled rows that match, or all of them.

    The set stays buffered until it is whole; a timeout or an unsupported filter
    raises a sanitized error and never leaks a partial task row set.
    """

    if not 0 <= sampling_rate <= 100:
        raise ValueError("sampling_rate must be between 0 and 100")
    if sampling_rate <= 0 or (limit is not None and limit <= 0):
        return ResolvedRowSet((), (), True)
    service = TrajectDbQueryService()
    deadline = ReadDeadline.start(int(_EVAL_TASK_WORKFLOW_EXACT_SECONDS * 1000))
    chosen: dict[str, EligibleRow] = {}
    try:
        eligible = eligible_rows_for_filters(
            project_id, row_type, ui_filters, service=service
        )
        for page in eligible.newest_first(deadline=deadline):
            for row in _sampled(service, page, salt=salt, sampling_rate=sampling_rate):
                known = chosen.setdefault(row.id, row)
                if known != row:
                    # EvalTaskEntry's public/storage contract carries only the
                    # span ID. It cannot represent two distinct physical spans
                    # that reuse that ID, so never silently target one.
                    raise EvalTaskSelectionRejected(_SAFE_AMBIGUOUS_SPAN_MESSAGE)
                if len(chosen) == limit:
                    break
            if len(chosen) == limit:
                break
            if limit is None and len(chosen) > _EVAL_TASK_BUFFERED_ID_LIMIT:
                raise EvalTaskSelectionRejected(_SAFE_ROW_LIMIT_MESSAGE)
        witnesses = trace_filter_witnesses(
            eligible, list(chosen.values()), deadline=deadline
        )
    except Exception as exc:  # noqa: BLE001 - re-raised, as one of ours or as it is
        raise _selection_error(exc) from None
    ids = tuple(chosen)
    return ResolvedRowSet(ids, ids, True, witnesses)


def _selection_error(exc: Exception) -> Exception:
    """The sanitized error of a selection that failed. A defect stays itself."""

    if isinstance(exc, EvalTaskReadBudgetExceeded):
        return exc
    if isinstance(exc, TimeoutError) or is_read_unavailable_error(exc):
        return EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE)
    if isinstance(exc, (TypeError, ValueError)):
        logger.warning("eval_task_filter_unsupported", error_type=type(exc).__name__)
        return EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)
    return exc


def _sampled(
    service: TrajectDbQueryService,
    rows: list[EligibleRow],
    *,
    salt: str,
    sampling_rate: float,
    budget: ContinuousWorkflowReadBudget | None = None,
) -> list[EligibleRow]:
    """The rows the task's rate selects, by the hash continuous passes use."""

    if sampling_rate >= 100 or not rows:
        return rows
    from tracer.selectors.eval_tasks.continuous_candidates import (
        ContinuousCandidateReadError,
        sample_public_ids,
    )

    try:
        selected = set(
            sample_public_ids(
                service,
                [row.id for row in rows],
                salt=salt,
                sampling_rate=sampling_rate,
                deadline_seconds=_EVAL_TASK_SAMPLING_SECONDS,
                workflow_budget=budget,
            )
        )
    except ContinuousCandidateReadError:
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE) from None
    return [row for row in rows if row.id in selected]


# -- the User ID filters of sessions ------------------------------------------------------


_SESSION_USER_PRESENCE_OPS = frozenset({"is_null", "is_not_null"})


def _check_session_user_filters(ui_filters: list[dict[str, Any]]) -> None:
    """Refuse, before any read, a User ID filter the Sessions view can't apply,
    and a positive selection that names no user: read as the Sessions view reads
    it, that filter would be dropped and every session would match."""

    from tracer.services.instant_eval_rows import _USER_OPS
    from tracer.services.user_filter_capabilities import is_native_user_id_filter
    from tracer.utils.filters import FilterEngine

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
        named = any(value not in (None, "") for value in values)
        if not named and op in ("in", "equals"):
            raise EvalTaskSelectionRejected(_SAFE_UNSUPPORTED_FILTER_MESSAGE)


def _resolve_session_user_filters(
    project_id: str, ui_filters: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A session task's native User ID filters, read as the Sessions view and
    Ask read them: each user label resolved to that project's user ids on
    every pass, so a user first seen after the task was saved is still
    matched."""

    from tracer.services.instant_eval_rows import _session_user_filters

    _check_session_user_filters(ui_filters)
    return _session_user_filters(project_id, ui_filters)


# -- continuous tasks ------------------------------------------------------------------------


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
    )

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
    if BaseQueryBuilder.analyze_bounded_datetime_filters(ui_filters, strict=True).empty:
        # This is a global predicate proof, not merely an empty arrival delta.
        # Mark it FULL so reconciliation can remove every pending stale row
        # without issuing any query.
        return ResolvedRowSet((), (), True, window_floor=floor)
    service = TrajectDbQueryService()
    try:
        if task.row_type == RowType.SESSIONS:
            # Checked before any read; the labels are resolved only once a
            # candidate needs classifying.
            _check_session_user_filters(ui_filters)
        # Discovery reads the saved filters. Resolved user ids would hide the
        # user changes a User ID filter depends on, such as a label moving to
        # another user.
        discover = partial(
            discover_continuous_candidates,
            service,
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
        # Large scans share the discovery envelope instead of a fresh one.
        seconds = _EVAL_TASK_WORKFLOW_EXACT_SECONDS
        if workflow_budget is not None:
            seconds = workflow_budget.deadline - time.monotonic()
        deadline = ReadDeadline.start(max(1, int(seconds * 1000)))
        eligible = eligible_rows_for_filters(
            str(task.project_id),
            task.row_type,
            ui_filters,
            all_history=True,
            service=service,
        )
        matched = eligible.among(candidates.classifier_ids, deadline=deadline)
        if task.row_type == RowType.VOICE_CALLS:
            # Candidates of calls are their traces; the rate is of the call.
            matched = _sampled(
                service,
                matched,
                salt=str(task.id),
                sampling_rate=sampling_rate,
                budget=workflow_budget,
            )
        # A classifier may only admit public identities proved by C.
        public = set(candidates.public_ids)
        rows = {row.id: row for row in matched if row.id in public}
        matched_ids = tuple(sorted(rows))
        # Child-attribute eval binding is part of the exact membership proof.
        # Never admit a trace while silently dropping a missing witness.
        witnesses = trace_filter_witnesses(
            eligible, [rows[one] for one in matched_ids], deadline=deadline
        )
        return ResolvedRowSet(
            candidates.public_ids,
            matched_ids,
            full_state,
            witnesses,
            covered_through=candidates.covered_through,
            window_floor=floor,
        )
    except ContinuousCandidateOverflow:
        raise EvalTaskSelectionRejected(_SAFE_ROW_LIMIT_MESSAGE) from None
    except ContinuousCandidateQueryCapExceeded:
        raise EvalTaskSelectionRejected(_SAFE_READ_BUDGET_MESSAGE) from None
    except ContinuousCandidateReadError:
        raise EvalTaskReadBudgetExceeded(_SAFE_READ_BUDGET_MESSAGE) from None
    except Exception as exc:  # noqa: BLE001 - re-raised, as one of ours or as it is
        raise _selection_error(exc) from None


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


# -- a task's saved filters ---------------------------------------------------------------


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


def _validated_date_range(task_filters: dict[str, Any]) -> list[Any] | None:
    if "date_range" not in task_filters or task_filters["date_range"] is None:
        return None
    date_range = task_filters["date_range"]
    if not isinstance(date_range, list | tuple) or len(date_range) != 2:
        raise ValueError("date_range must contain exactly two values")
    if any(value in (None, "") for value in date_range):
        raise ValueError("date_range values must be non-empty")
    return list(date_range)


def _texts(raw_values: Any) -> list[str]:
    values: Iterable[Any] = (
        raw_values if isinstance(raw_values, list | tuple | set) else [raw_values]
    )
    return [str(value) for value in values if value not in (None, "")]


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
        values = _texts(raw_values)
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
