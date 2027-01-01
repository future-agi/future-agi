"""Entry-store write primitives for eval tasks.

``materialize_pending`` turns a task's desired row set (streamed by the
resolver) into pending ``EvalLogger`` entries — one per ``(row, eval)`` —
resolving the per-target_type FK shape and stamping the config hash. Idempotent
via the per-target_type unique indexes (``bulk_create(ignore_conflicts=True)``).
"""

from __future__ import annotations

import contextvars
import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid4, uuid5

import structlog
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from tracer.models.eval_task import RowType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, EvalTargetType
from tracer.queries.eval_clustering import retire_eval_memberships
from tracer.selectors.eval_tasks.row_resolver import (
    EvalTaskSelectionRejected,
    TraceFilterWitness,
    iter_desired_rows,
)
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.eval_tasks.config_hash import (
    kept_result_hashes,
    resolved_config_hash,
)
from tracer.services.eval_tasks.selection_failure import SelectionFailure

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from tracer.models.eval_task import EvalTask
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

logger = structlog.get_logger(__name__)

_TARGET_TYPE = {
    RowType.SPANS: EvalTargetType.SPAN,
    RowType.VOICE_CALLS: EvalTargetType.SPAN,
    RowType.TRACES: EvalTargetType.TRACE,
    RowType.SESSIONS: EvalTargetType.SESSION,
}

_MATERIALIZE_BATCH = 5_000
_FK_CHUNK = 1000

# Set to the materialized entry's id while the engine runs one entry; the eval
# core's result write then lands on that entry instead of creating a new row.
_engine_entry_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "eval_engine_entry_id", default=None
)
_engine_task_selection: contextvars.ContextVar[dict[str, Any] | None] = (
    contextvars.ContextVar("eval_engine_task_selection", default=None)
)
# The task owning the entry the engine is running, so the evaluator boundary
# can record the execution's cost against it (``engine_cost_owner``).
_engine_task_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "eval_engine_task_id", default=None
)
# The claim this run owns, as the ``updated_at`` stamp the row carried when the
# run began. ``RUNNING`` on its own is not an identity: the reaper can requeue
# an entry a worker is still holding and another worker can re-claim it, and the
# row is ``RUNNING`` again under that new claim. Every write this run makes is
# fenced on the epoch as well, so an abandoned run's result no-ops instead of
# landing on the re-claimed row under the abandoned run's config hash.
_engine_entry_epoch: contextvars.ContextVar[datetime | None] = contextvars.ContextVar(
    "eval_engine_entry_epoch", default=None
)


@dataclass
class MaterializeTally:
    """Counts kept across every ``materialize_pending`` call in one block.

    ``skipped`` is the number of desired row ids that produced no entry: rows
    whose span/root could not be found, or every row when the task has no
    evals.
    """

    skipped: int = 0
    sampled_created: int = 0


# Set by ``tallying_materialize`` so a reconcile pass can report its counts
# without changing ``materialize_pending``'s signature or return value.
_materialize_tally: contextvars.ContextVar[MaterializeTally | None] = (
    contextvars.ContextVar("eval_materialize_tally", default=None)
)

# Identity / FK / lifecycle columns the materialized entry already owns — the
# result write must not touch them (status + hash are stamped by mark_terminal;
# the FKs are db_constraint=False and may point at CH-only rows).
_RESULT_SKIP = {
    "id",
    "trace",
    "trace_id",
    "observation_span",
    "observation_span_id",
    "trace_session",
    "trace_session_id",
    "custom_eval_config",
    "eval_task_id",
    "target_type",
    "value",
    "log_id",
    "feedback_id",
    "deleted",
    "deleted_at",
    "created_at",
    "updated_at",
    "status",
    "config_hash",
    "attempts",
}

# The typed columns of a result, empty: a run fills those of its output type.
_EMPTY_TYPED_RESULT: dict[str, Any] = {
    "output_bool": None,
    "output_float": None,
    "output_str": None,
    "output_str_list": [],
}


@contextmanager
def writing_onto_entry(
    entry_id: str,
    *,
    task_id: str | None = None,
    output_metadata: dict[str, Any] | None = None,
) -> Iterator[None]:
    """Within this block, eval result writes update the materialized entry in
    place instead of creating a new (colliding) EvalLogger row. With
    ``task_id``, evaluator costs are recorded against that task and entry."""
    token = _engine_entry_id.set(str(entry_id))
    task_token = _engine_task_id.set(str(task_id) if task_id is not None else None)
    selection = (
        deepcopy(output_metadata.get("_task_selection"))
        if isinstance(output_metadata, dict)
        and isinstance(output_metadata.get("_task_selection"), dict)
        else None
    )
    selection_token = _engine_task_selection.set(selection)
    try:
        yield
    finally:
        _engine_task_selection.reset(selection_token)
        _engine_task_id.reset(task_token)
        _engine_entry_id.reset(token)


def engine_cost_owner() -> tuple[str, str] | None:
    """``(task_id, entry_id)`` of the entry the engine is running, including
    its synchronous children, or None outside a task entry run."""
    task_id, entry_id = _engine_task_id.get(), _engine_entry_id.get()
    if task_id is None or entry_id is None:
        return None
    return task_id, entry_id


def engine_run_epoch() -> datetime | None:
    """The claim stamp of the entry run in progress (``running_entry_epoch``),
    which tells one execution of an entry from the next."""
    return _engine_entry_epoch.get()


@contextmanager
def running_entry_epoch(epoch: datetime) -> Iterator[None]:
    """Within this block, every write onto the running entry is fenced on the
    claim that opened it, not merely on the entry still being ``RUNNING``."""
    token = _engine_entry_epoch.set(epoch)
    try:
        yield
    finally:
        _engine_entry_epoch.reset(token)


@contextmanager
def tallying_materialize() -> Iterator[MaterializeTally]:
    """Within this block, ``materialize_pending`` adds its counts to the
    yielded tally."""
    tally = MaterializeTally()
    token = _materialize_tally.set(tally)
    try:
        yield tally
    finally:
        _materialize_tally.reset(token)


def in_engine_write_mode() -> bool:
    """True while the eval-task engine is running one entry — result writes
    should update that entry rather than create a new EvalLogger row."""
    return _engine_entry_id.get() is not None


def _measure_eval_result_bytes(payload: dict[str, Any]) -> int:
    """Estimate persisted UTF-8 byte footprint of an EvalLogger result row."""
    measured_keys = (
        "eval_type_id",
        "output_metadata",
        "result",
        "reason",
        "output",
        "eval_name",
    )
    total = 128  # Fixed row/index overhead matching ee billing_v2_views measurement
    for key in measured_keys:
        val = payload.get(key)
        if val is None:
            continue
        if isinstance(val, (bytes, bytearray)):
            total += len(val)
        elif isinstance(val, str):
            total += len(val.encode("utf-8"))
        else:
            total += len(json.dumps(val, default=str).encode("utf-8"))
    return max(128, total)


def _resolve_eval_org_id(
    row: EvalLogger | None, logger_kwargs: dict[str, Any]
) -> str | None:
    org_id = logger_kwargs.get("organization_id") or getattr(
        row, "organization_id", None
    )
    if org_id:
        return str(org_id)
    for attr in ("project", "custom_eval_config", "span", "trace", "session"):
        obj = logger_kwargs.get(attr) or (
            getattr(row, attr, None) if row is not None else None
        )
        if obj is not None:
            nested_org = getattr(obj, "organization_id", None)
            if nested_org:
                return str(nested_org)
            nested_proj = getattr(obj, "project", None)
            if nested_proj is not None and getattr(
                nested_proj, "organization_id", None
            ):
                return str(nested_proj.organization_id)
    return None


def _resolve_eval_workspace_id(
    row: EvalLogger | None, logger_kwargs: dict[str, Any]
) -> str:
    """The workspace an eval result's usage is filed under, or "". Never raises: the
    charge matters more than where it is filed."""
    try:
        named = logger_kwargs.get("workspace_id") or getattr(row, "workspace_id", None)
        if named:
            return str(named)
        for attr in ("project", "custom_eval_config", "span", "trace", "session"):
            obj = logger_kwargs.get(attr) or getattr(row, attr, None)
            own = getattr(obj, "workspace_id", None)
            if own:
                return str(own)
            nested = getattr(getattr(obj, "project", None), "workspace_id", None)
            if nested:
                return str(nested)
    except Exception:  # noqa: BLE001 - see above
        logger.debug("eval_result_workspace_unresolved", exc_info=True)
    return ""


def _emit_eval_result_bytes(
    row: EvalLogger | None, logger_kwargs: dict[str, Any]
) -> None:
    """Emit eval_result_bytes telemetry for extended retention billing ."""
    if logger_kwargs.get("error") or logger_kwargs.get("skipped_reason"):
        return
    org_id = _resolve_eval_org_id(row, logger_kwargs)
    if not org_id:
        return
    try:
        from ee.usage.schemas.event_types import V2BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit
    except ImportError:
        return
    byte_size = _measure_eval_result_bytes(logger_kwargs)
    row_id = str(getattr(row, "id", "") or logger_kwargs.get("id") or "")
    event_id = (
        str(uuid5(NAMESPACE_URL, f"eval-result-bytes:{org_id}:{row_id}"))
        if row_id
        else str(uuid4())
    )
    try:
        emit(
            UsageEvent(
                event_id=event_id,
                org_id=org_id,
                event_type=V2BillingEventType.EVAL_RESULT_BYTES.value,
                amount=byte_size,
                properties={
                    "source": "eval_tasks",
                    "eval_logger_id": row_id,
                    "workspace_id": _resolve_eval_workspace_id(row, logger_kwargs),
                    "bytes": byte_size,
                },
            )
        )
    except Exception:
        logger.debug("eval_result_bytes_emit_failed", org_id=org_id, exc_info=True)


def persist_eval_result(logger_kwargs: dict[str, Any]) -> EvalLogger | None:
    """Persist an eval result. In engine mode (inside ``writing_onto_entry``)
    update the materialized entry — a queryset update that skips the live-unique
    create conflict and ``full_clean`` (so a CH-only FK is fine). Otherwise
    create a new EvalLogger row (legacy cron behavior)."""
    entry_id = _engine_entry_id.get()
    if entry_id is None:
        created = EvalLogger.objects.create(**logger_kwargs)
        _emit_eval_result_bytes(created, logger_kwargs)
        return created
    valid = {f.name for f in EvalLogger._meta.concrete_fields}
    fields = {
        k: v for k, v in logger_kwargs.items() if k in valid and k not in _RESULT_SKIP
    }
    if any(name in fields for name in _EMPTY_TYPED_RESULT):
        # A rerun writes onto the row of the earlier result, which another
        # version may have given in another output type: that answer must not
        # stay beside this one, or conditions and webhooks read it.
        fields = {**deepcopy(_EMPTY_TYPED_RESULT), **fields}
    selection = _engine_task_selection.get()
    if selection is not None and "output_metadata" in fields:
        result_metadata = fields.get("output_metadata")
        if not isinstance(result_metadata, dict):
            result_metadata = {}
        fields["output_metadata"] = {
            **result_metadata,
            "_task_selection": deepcopy(selection),
        }
    # Fence on the claim this run owns so a stale worker's late result write
    # no-ops after a reaper requeue + re-claim (see mark_terminal). RUNNING
    # alone does not distinguish the abandoned claim from the live one.
    fence: dict[str, Any] = {"id": entry_id, "status": EvalEntryStatus.RUNNING}
    epoch = _engine_entry_epoch.get()
    if epoch is not None:
        fence["updated_at"] = epoch
    if not EvalLogger.objects.filter(**fence).update(**fields):
        # A deleted/reclaimed entry did not accept this result. Do not hand a
        # newer claim to callers that may start follow-up work such as localization.
        return None
    # Primary: the entry was materialized and claimed moments ago, and the
    # caller hands this row to the error localizer.
    updated = EvalLogger.objects.using("default").filter(**fence).first()
    _emit_eval_result_bytes(updated, {**logger_kwargs, **fields})
    return updated


def serialize_trace_witnesses(
    trace_filter_witnesses: Iterable[TraceFilterWitness],
) -> dict[str, list[dict[str, Any]]]:
    witnesses_by_trace: dict[str, list[dict[str, Any]]] = {}
    for witness in trace_filter_witnesses:
        witnesses_by_trace.setdefault(str(witness.trace_id), []).append(
            {
                "filter_ordinal": int(witness.filter_ordinal),
                "column_id": str(witness.column_id),
                "col_type": str(witness.col_type),
                "project_id": str(witness.project_id),
                "trace_id": str(witness.trace_id),
                "span_id": str(witness.span_id),
                "start_time": witness.start_time.isoformat(),
            }
        )
    return {
        key: sorted(value, key=lambda item: item["filter_ordinal"])
        for key, value in witnesses_by_trace.items()
    }


def materialize_pending(
    task: EvalTask,
    resolved_row_ids: Iterable[str] | None = None,
    *,
    ceiling: datetime | None = None,
    trace_filter_witnesses: Iterable[TraceFilterWitness] = (),
    sampling_metadata: dict[str, dict] | None = None,
) -> int:
    """Create one pending entry per (desired row, eval). Returns rows submitted.

    ``ceiling`` (the reconcile pass's frozen now) upper-bounds the continuous
    arrival window so a slow pass can't leave rows above the next cursor.
    """
    tally = _materialize_tally.get()
    evals = list(task.evals.all())
    if not evals:
        if tally is not None and resolved_row_ids is not None:
            tally.skipped += sum(1 for _ in resolved_row_ids)
        return 0
    hashes = {cfg.id: resolved_config_hash(cfg) for cfg in evals}
    target_type = _TARGET_TYPE[task.row_type]
    witnesses_by_trace = serialize_trace_witnesses(trace_filter_witnesses)
    submitted = 0
    reader = get_reader()
    try:
        batches = (
            _iter_materialize_batches(
                resolved_row_ids,
                batch_size=(
                    max(1, _MATERIALIZE_BATCH // len(evals))
                    if sampling_metadata is not None
                    else _MATERIALIZE_BATCH
                ),
            )
            if resolved_row_ids is not None
            else iter_desired_rows(task, batch_size=_MATERIALIZE_BATCH, ceiling=ceiling)
        )
        for batch in batches:
            fk_by_id = _resolve_entry_fks(
                reader, task.row_type, batch, project_id=str(task.project_id)
            )
            rows = []
            for identity in batch:
                fks = fk_by_id.get(identity)
                if fks is None:
                    # e.g. a trace with no root span, or a span gone from CH.
                    if tally is not None:
                        tally.skipped += 1
                    continue
                for cfg in evals:
                    entry_fields = dict(fks)
                    trace_witnesses = witnesses_by_trace.get(str(identity), [])
                    if target_type == EvalTargetType.TRACE and trace_witnesses:
                        entry_fields["output_metadata"] = {
                            "_task_selection": {
                                "filter_witnesses": sorted(
                                    trace_witnesses,
                                    key=lambda item: item["filter_ordinal"],
                                )
                            }
                        }
                    if sampling_metadata and str(identity) in sampling_metadata:
                        metadata = entry_fields.setdefault("output_metadata", {})
                        metadata.setdefault("_task_selection", {})["sampling"] = (
                            sampling_metadata[str(identity)]
                        )
                    rows.append(
                        EvalLogger(
                            target_type=target_type,
                            custom_eval_config=cfg,
                            eval_task_id=str(task.id),
                            status=EvalEntryStatus.PENDING,
                            config_hash=hashes[cfg.id],
                            **entry_fields,
                        )
                    )
            if rows:
                EvalLogger.objects.bulk_create(rows, ignore_conflicts=True)
                submitted += len(rows)
                if tally is not None and sampling_metadata is not None:
                    # Each attempted insert has a fresh UUID. Only the UUIDs
                    # present on this connection were inserted by this batch.
                    tally.sampled_created += (
                        EvalLogger.objects.using("default")
                        .filter(pk__in=[row.pk for row in rows])
                        .count()
                    )
            if target_type == EvalTargetType.TRACE and witnesses_by_trace:
                _refresh_waiting_trace_witnesses(
                    task,
                    batch,
                    witnesses_by_trace=witnesses_by_trace,
                    config_hashes=hashes,
                )
    finally:
        reader.close()
    return submitted


def _refresh_waiting_trace_witnesses(
    task: EvalTask,
    trace_ids: Iterable[str],
    *,
    witnesses_by_trace: dict[str, list[dict[str, Any]]],
    config_hashes: dict[Any, str],
) -> None:
    """Backfill witness metadata on idempotent/requeued trace entries.

    ``bulk_create(ignore_conflicts=True)`` cannot update an entry that an
    earlier reconcile already materialized. Refresh only entries that are
    waiting/retryable (plus completed entries whose config is about to be
    requeued); never rewrite a completed paid result or an in-flight worker.
    """

    updates: list[EvalLogger] = []
    kept_hashes = kept_result_hashes(task, config_hashes)
    # Primary: an earlier pass may have just rewritten these witnesses, and a
    # stale replica copy that already equals the new metadata skips the update.
    entries = (
        EvalLogger.objects.using("default")
        .filter(
            eval_task_id=str(task.id),
            target_type=EvalTargetType.TRACE,
            trace_id__in=list(trace_ids),
        )
        .only(
            "id",
            "trace_id",
            "status",
            "config_hash",
            "custom_eval_config_id",
            "output_metadata",
        )
    )
    for entry in entries:
        # No eval config: no kept hashes.
        expected_hashes = kept_hashes.get(entry.custom_eval_config_id)  # type: ignore[arg-type]
        retryable = entry.status in {
            EvalEntryStatus.PENDING,
            EvalEntryStatus.ERRORED,
            EvalEntryStatus.SKIPPED,
        }
        stale_completed = (
            entry.status == EvalEntryStatus.COMPLETED
            and bool(entry.config_hash)
            and expected_hashes is not None
            and entry.config_hash not in expected_hashes
        )
        trace_witnesses = witnesses_by_trace.get(str(entry.trace_id), [])
        if not trace_witnesses or not (retryable or stale_completed):
            continue
        metadata = (
            deepcopy(entry.output_metadata)
            if isinstance(entry.output_metadata, dict)
            else {}
        )
        selection = metadata.get("_task_selection")
        selection = deepcopy(selection) if isinstance(selection, dict) else {}
        selection["filter_witnesses"] = sorted(
            trace_witnesses,
            key=lambda item: item["filter_ordinal"],
        )
        metadata["_task_selection"] = selection
        if metadata != entry.output_metadata:
            entry.output_metadata = metadata
            updates.append(entry)
    if updates:
        EvalLogger.objects.bulk_update(updates, ["output_metadata"])


def _iter_materialize_batches(
    row_ids: Iterable[str], *, batch_size: int = _MATERIALIZE_BATCH
) -> Iterator[list[str]]:
    """Batch a caller-provided, already-buffered desired row set."""

    batch: list[str] = []
    for row_id in row_ids:
        batch.append(str(row_id))
        if len(batch) >= batch_size:
            yield batch
            batch = []
    if batch:
        yield batch


def soft_delete_eval_results(results: QuerySet[EvalLogger]) -> int:
    """Soft-delete eval results. Every EvalLogger delete goes through here.

    Their Error Feed memberships are retired in the same transaction, so an
    issue never keeps a trace whose eval no longer exists. Returns the count.
    """
    with transaction.atomic():
        # Eval rows first, then the issues (as clustering does): a clustering
        # run that holds a row finishes its membership before this retires it.
        list(results.select_for_update(of=("self",)).values_list("id", flat=True))
        retire_eval_memberships(results)
        return results.update(deleted=True, deleted_at=timezone.now())


def retire_pending_replacement(results: QuerySet[EvalLogger]) -> int:
    """Phase one of a two-phase delete: retire eval results that may come back.

    Recalculate retires a result while its replacement is computed. Its Error
    Feed memberships stay, because a recompute that fails puts it back whole,
    still counted in its issue. Every call must be followed by
    ``finish_retirement`` (the retirement is final) or ``restore_retired``
    (it is undone). Returns how many results were retired.
    """
    return results.update(deleted=True, deleted_at=timezone.now())


def finish_retirement(results: QuerySet[EvalLogger]) -> None:
    """Phase two: the retirement of ``results`` is final.

    Retires the Error Feed memberships of those still retired, so an issue
    never keeps a trace whose eval no longer exists. A result put back
    meanwhile keeps its memberships. Idempotent."""
    retire_eval_memberships(results.filter(deleted=True))


def restore_retired(results: QuerySet[EvalLogger]) -> int:
    """Phase two, undone: put retired results back. Returns how many.

    Their memberships were never retired (``retire_pending_replacement``).
    Raises ``IntegrityError`` when a newer entry holds a result's live slot;
    run it in a savepoint and ``finish_retirement`` on that failure."""
    return results.filter(deleted=True).update(deleted=False, deleted_at=None)


def soft_delete_live(task: EvalTask) -> int:
    """Soft-delete every live entry of the task (Delete & rerun). Returns count."""
    return soft_delete_eval_results(
        EvalLogger.objects.filter(eval_task_id=str(task.id))
    )


def claim_pending_batch(task: EvalTask, n: int) -> list[EvalLogger]:
    """Atomically claim up to ``n`` pending entries and mark them running.

    ``FOR UPDATE SKIP LOCKED`` lets many workers pull disjoint batches without
    blocking each other. ``updated_at`` is stamped to "now": it is both the
    claim's epoch -- ``run_entry`` compare-and-sets it when a run starts, so a
    run that is superseded while it works cannot land its result -- and, until
    the run re-stamps it, how long the entry has been waiting for one.

    An entry waiting for the task its run condition reads is not claimed before
    its ``next_attempt_at`` (``hand_back_to_wait``).
    """
    now = timezone.now()
    with transaction.atomic():
        entries = list(
            EvalLogger.objects.filter(
                Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
                eval_task_id=str(task.id),
                status=EvalEntryStatus.PENDING,
            )
            .select_for_update(skip_locked=True)
            # The order of ``eval_log_pending_due_idx``.
            .order_by(F("next_attempt_at").asc(nulls_first=True), "created_at", "id")[
                :n
            ]
        )
        if entries:
            EvalLogger.objects.filter(id__in=[e.id for e in entries]).update(
                status=EvalEntryStatus.RUNNING, updated_at=now, next_attempt_at=None
            )
    for entry in entries:
        entry.status = EvalEntryStatus.RUNNING
        entry.updated_at = now
        entry.next_attempt_at = None
    return entries


def requeue_skipped(entries: QuerySet[EvalLogger]) -> int:
    """Put the skipped ones among ``entries`` back to pending, as new: nothing
    was evaluated for them. Returns how many."""
    return entries.filter(status=EvalEntryStatus.SKIPPED).update(
        status=EvalEntryStatus.PENDING,
        next_attempt_at=None,
        upstream_wait=None,
        error=False,
        error_message=None,
        skipped_reason=None,
    )


def hand_back_to_wait(entry: EvalLogger, *, after: timedelta, wait: dict) -> bool:
    """Give a claimed entry back to pending, to be claimed again ``after``.

    Fenced on the claim like every write of a run: returns False when the entry
    left this run's claim meanwhile. ``wait`` is kept on the entry, so the next
    run knows how long it has waited.
    """
    now = timezone.now()
    return bool(
        EvalLogger.objects.filter(
            id=entry.id,
            status=EvalEntryStatus.RUNNING,
            updated_at=entry.updated_at,
        ).update(
            status=EvalEntryStatus.PENDING,
            next_attempt_at=now + after,
            upstream_wait=wait,
            updated_at=now,
        )
    )


def seconds_until_due(task: EvalTask) -> float | None:
    """Seconds until the task's next waiting entry may be claimed (0 when one
    already may), or None when no pending entry is waiting."""
    due = (
        EvalLogger.objects.using("default")
        .filter(
            eval_task_id=str(task.id),
            status=EvalEntryStatus.PENDING,
            next_attempt_at__isnull=False,
        )
        .order_by("next_attempt_at")
        .values_list("next_attempt_at", flat=True)
        .first()
    )
    if due is None:
        return None
    return max((due - timezone.now()).total_seconds(), 0.0)


def mark_terminal(
    entry: EvalLogger,
    status: str,
    *,
    config_hash: str,
    error: bool | None = None,
    error_message: str | None = None,
    skipped_reason: str | None = None,
    output_metadata: dict[str, Any] | None = None,
    epoch: datetime | None = None,
) -> bool:
    """Record an entry's terminal state (status + the hash that produced it).

    No-op (returns False) if the entry was soft-deleted mid-run — a Delete &
    rerun landing while it ran. error / error_message / skipped_reason /
    output_metadata are set only when passed, so a result already written by
    the evaluator isn't clobbered.

    ``epoch`` is the claim the caller owns; it defaults to the running-entry
    epoch in scope (``running_entry_epoch``). A caller outside that scope that
    read the row itself passes the stamp its own read saw.
    """
    fields: dict[str, Any] = {
        "status": status,
        "config_hash": config_hash,
        "updated_at": timezone.now(),
    }
    if error is not None:
        fields["error"] = error
    if error_message is not None:
        fields["error_message"] = error_message
    if skipped_reason is not None:
        fields["skipped_reason"] = skipped_reason
    if output_metadata is not None:
        fields["output_metadata"] = output_metadata
    # Fence on RUNNING *and* on the claim: after the reaper requeued the entry
    # and another worker re-claimed it the row is RUNNING again, so RUNNING
    # alone would let the abandoned run's write through.
    fence: dict[str, Any] = {"id": entry.id, "status": EvalEntryStatus.RUNNING}
    epoch = epoch if epoch is not None else _engine_entry_epoch.get()
    if epoch is not None:
        fence["updated_at"] = epoch
    landed = EvalLogger.objects.filter(**fence).update(**fields) > 0
    if landed:
        _record_instant_answer(entry.id, entry.eval_task_id)
    return landed


def _record_instant_answer(entry_id, task_id) -> None:
    """Instant eval keeps each row's answer in a narrow table of its own (see
    ``instant_eval_answers``); copy this one over. Every other eval task's
    entry costs no SQL here. Never fails the entry: a missed copy is caught
    up when the run finishes."""
    from tracer.services.instant_eval_answers import is_instant_task, record_answer

    def copy_after_commit():
        try:
            with transaction.atomic():
                record_answer(entry_id)
        except Exception:  # noqa: BLE001 - optional copy; catch-up repairs failures.
            logger.warning("instant_eval_answer_copy_failed", exc_info=True)

    try:
        if not task_id or not is_instant_task(task_id):
            return
        # Recovery may hold an entry lock. Release it before the copy takes the
        # run lock, matching retirement's Run -> Task -> Entry ordering.
        # on_commit runs immediately in autocommit, drops rolled-back callbacks,
        # and leaves an interrupted post-commit copy to the existing catch-up.
        transaction.on_commit(copy_after_commit)
    except Exception:
        logger.warning("instant_eval_answer_copy_failed", exc_info=True)


def _resolve_entry_fks(
    reader: CHSpanReader,
    row_type: str,
    identities: Iterable[str],
    *,
    project_id: str,
) -> dict[str, dict[str, Any]]:
    """Map each desired row identity to the EvalLogger FK fields for its
    target_type. Rows that can't be shaped (missing span / rootless trace) are
    absent from the result and skipped by the caller. CH reads are
    project-scoped and chunked into ``_FK_CHUNK``-sized IN-lists."""
    ids = list(identities)
    if row_type == RowType.SESSIONS:
        return {sid: {"trace_session_id": sid} for sid in ids}
    if row_type not in (RowType.SPANS, RowType.VOICE_CALLS, RowType.TRACES):
        raise ValueError(f"Unsupported row_type: {row_type!r}")
    fks: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), _FK_CHUNK):
        chunk = ids[start : start + _FK_CHUNK]
        if row_type == RowType.TRACES:
            roots = reader.list_root_spans_by_trace_ids(
                chunk, project_id=project_id, columns=["id", "trace_id"]
            )
            fks.update(
                {
                    trace_id: {"observation_span_id": root["id"], "trace_id": trace_id}
                    for trace_id, root in roots.items()
                }
            )
        else:
            spans = reader.list_by_ids(
                chunk, project_id=project_id, columns=["id", "trace_id"]
            )
            trace_by_span_id: dict[str, str] = {}
            for span in spans:
                span_id = str(span["id"])
                trace_id = str(span.get("trace_id") or "")
                previous_trace = trace_by_span_id.setdefault(span_id, trace_id)
                if previous_trace != trace_id:
                    # EvalLogger stores only observation_span_id. If another
                    # trace in this project reuses the OTel ID, materializing
                    # either row would make the eventual target arbitrary.
                    raise EvalTaskSelectionRejected(SelectionFailure.AMBIGUOUS_SPAN)
            fks.update(
                {
                    str(span["id"]): {
                        "observation_span_id": str(span["id"]),
                        "trace_id": span["trace_id"],
                    }
                    for span in spans
                }
            )
    return fks
