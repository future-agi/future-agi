"""The reconciler — one idempotent engine that makes a task's live entries
match its desired state. Covers create, add/remove eval, config edit, and
scope change; running it twice is a no-op.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from collections.abc import Collection, Iterator
from contextlib import contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass
from datetime import datetime
from itertools import chain
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import Case, CharField, Q, QuerySet, Value, When
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from tfc.routers import force_primary, primary_required
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, RowType, RunType
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.selectors.eval_tasks.row_resolver import (
    ResolvedRowSet,
    resolve_desired_rows,
)
from tracer.services.eval_tasks.config_hash import (
    kept_result_hashes,
    resolved_config_hash,
    with_refreshed_hash,
)
from tracer.services.eval_tasks.cursor_policy import CONTINUOUS_CURSOR_OVERLAP
from tracer.services.eval_tasks.entries import (
    materialize_pending,
    requeue_skipped,
    tallying_materialize,
)
from tracer.services.eval_tasks.recalculate import drop_pending_entries
from tracer.services.eval_tasks.running_task import locked_running_task

logger = structlog.get_logger(__name__)

# How far behind "now" the continuous cursor is parked after each pass: the
# window each reconcile re-scans to catch late CH arrivals and version changes.
# The unique index makes the re-scan free of duplicates; this only
# needs to exceed normal ingestion lag (pause/downtime gaps are covered by the
# persisted cursor, not this overlap).
_CONTINUOUS_CURSOR_OVERLAP = CONTINUOUS_CURSOR_OVERLAP

# Max entry ids per requeue UPDATE — bounds the WHERE id IN (...) list size.
_REQUEUE_CHUNK = 10_000


@dataclass
class ReconcileResult:
    created: int = 0
    requeued: int = 0
    dropped: int = 0
    # Desired row ids that produced no entry (see ``MaterializeTally``).
    skipped: int = 0


def log_continuous_pass(
    task: object,
    *,
    candidates: int,
    matched: int,
    result: ReconcileResult,
    window_floor: datetime | None,
    covered_through: datetime | None,
    started: float,
    sampled: bool = False,
) -> None:
    """Emit the one summary line of a continuous reconcile pass.

    Counts only: no row ids and no row content. ``candidates`` is what
    discovery returned before classification, ``matched`` what the classifier
    (or sampling) kept, ``created`` the entries written, ``skipped`` the
    matched ids that produced no entry.
    """
    if getattr(task, "run_type", None) != RunType.CONTINUOUS:
        return
    task_id = getattr(task, "id", None)
    logger.info(
        "eval_task_continuous_pass",
        task_id=str(task_id) if task_id is not None else None,
        sampled=sampled,
        candidates=candidates,
        matched=matched,
        created=result.created,
        skipped=result.skipped,
        requeued=result.requeued,
        dropped=result.dropped,
        window_floor=window_floor.isoformat() if window_floor else None,
        covered_through=covered_through.isoformat() if covered_through else None,
        duration_ms=int((time.monotonic() - started) * 1_000),
    )


@primary_required
def reconcile(task: EvalTask, *, require_running: bool = False) -> ReconcileResult:
    """Make the task's live entries match its desired config + row set.

    Creates missing pending entries (streamed), re-queues in-scope entries whose
    eval config changed (stale hash) plus errored / skipped entries whose row
    is proven to have changed since they last ran, and drops out-of-scope
    *pending* entries while keeping out-of-scope *completed* results (paid
    data). For continuous tasks, advances the forward cursor so the next pass
    scans only the new tail.

    The whole pass reads from the primary. The task's eval set (``task.evals``)
    is written by the create / edit request a moment before the workflow runs
    this, and a replica that has not applied it yet returns no evals (the task
    finishes with no results) or the pre-edit set (the removed eval runs, the
    added one never does). Pinning the pass as one block, rather than each
    read, also keeps the revision taken before the lock and the one taken
    under it on the same database, so they can only differ on a real edit.
    """
    started = time.monotonic()
    # Refresh after the activity's license check. Most of the pass is a CH
    # read; never hold the task lock around it. A continuous baseline stamp
    # can itself be a write if an edit removed the policy and converted the
    # task while the historical workflow was waiting.
    with transaction.atomic() if require_running else nullcontext():
        if require_running:
            task = locked_running_task(task.id)
        elif isinstance(task, EvalTask):
            task = EvalTask.objects.get(id=task.id)
        sampled = bool(getattr(task, "sampling_policy", None))
        if not sampled:
            now = timezone.now()
            force_full = _continuous_requires_full_reclassification(task)

    if sampled:
        from tracer.services.eval_tasks.sampling.service import reconcile_policy

        return reconcile_policy(task, require_running=require_running)

    resolver_task = task
    if force_full:
        # Do not mutate the DB watermark before the proof succeeds. A shallow
        # model copy is enough to make the resolver start at task.start_time and
        # mark this one result as FULL.
        resolver_task = copy(task)
        resolver_task.continuous_cursor = None
    revision = _task_revision(task)
    resolved = resolve_desired_rows(resolver_task, ceiling=now)

    if not isinstance(task, EvalTask):
        # Narrow unit-test compatibility; production always receives EvalTask.
        result = _apply_resolved(task, resolved=resolved, now=now)
    else:
        with transaction.atomic():
            locked = (
                locked_running_task(task.id)
                if require_running
                else EvalTask.objects.select_for_update().get(id=task.id)
            )
            # Lock configs while materialization stamps their hashes. This
            # makes an independent config edit wait for this transaction
            # instead of landing midway through a reconcile pass.
            list(locked.evals.select_for_update().all())
            if _task_revision(locked) != revision:
                raise EvalTaskRevisionChanged(
                    "Evaluation task changed while its row set was being resolved."
                )
            result = _apply_resolved(locked, resolved=resolved, now=now)
    # After the commit, so the line describes work that is durable.
    log_continuous_pass(
        task,
        candidates=len(resolved.candidate_ids),
        matched=len(resolved.matched_ids),
        result=result,
        window_floor=getattr(resolved, "window_floor", None),
        covered_through=resolved.covered_through or now,
        started=started,
    )
    return result


class EvalTaskRevisionChanged(RuntimeError):
    """A concurrent task/config edit invalidated a buffered CH proof."""


def _apply_resolved(
    task: EvalTask,
    *,
    resolved: ResolvedRowSet,
    now: datetime,
) -> ReconcileResult:
    before = _live_count(task)
    with tallying_materialize() as tally:
        if resolved.trace_filter_witnesses:
            materialize_pending(
                task,
                resolved.matched_ids,
                trace_filter_witnesses=resolved.trace_filter_witnesses,
            )
        else:
            materialize_pending(task, resolved.matched_ids)
    created = _live_count(task) - before
    if before == 0:
        result = ReconcileResult(created=created, skipped=tally.skipped)
    else:
        delta = not resolved.full_state
        dropped_removed = (
            drop_pending_entries(removed_eval_pending(task)) if delta else 0
        )
        requeued, dropped = _requeue_and_drop(
            task, resolved=resolved, scope_to_candidates=delta
        )
        dropped += dropped_removed
        requeued += _requeue_unevaluated(task, resolved=resolved)
        result = ReconcileResult(
            created=created,
            requeued=requeued,
            dropped=dropped,
            skipped=tally.skipped,
        )
    if result.created or result.requeued:
        _stamp_last_run(task, now)
    # Candidate overflow catch-up may prove only a strict prefix of the frozen
    # arrival window. Advance from that exact proof ceiling, in this same DB
    # transaction, never from the later wall-clock ceiling the pass requested.
    _advance_continuous_cursor(task, resolved.covered_through or now)
    if resolved.full_state:
        _stamp_reclassified_revision(task)
    return result


def _stamp_last_run(task: EvalTask, now: datetime) -> None:
    """Stamp the list's "Last Run": the last pass that produced work (created
    or requeued entries), not the last poll."""
    if not isinstance(task, EvalTask):
        return
    task.last_run = now
    task.updated_at = now
    EvalTask.objects.filter(id=task.id).update(last_run=now, updated_at=now)


def _stamp_reclassified_revision(task: EvalTask) -> None:
    """Record that a full pass covered the current eval-config revision, so the
    next polls of a continuous task are deltas until the eval set changes."""
    if not isinstance(task, EvalTask) or task.run_type != RunType.CONTINUOUS:
        return
    revision = _evals_revision(task)
    if task.reclassified_evals_revision == revision:
        return
    task.reclassified_evals_revision = revision
    EvalTask.objects.filter(id=task.id).update(reclassified_evals_revision=revision)


@contextmanager
def carry_revisions_over_template_refresh(
    template_ids: Collection[UUID],
) -> Iterator[None]:
    """Keep a refresh of the built-in templates from re-running task history.

    Rewriting a built-in template changes the revision of every task that uses
    it, so each stamped continuous task would run a full pass and re-evaluate,
    and bill, its whole history although nobody edited it. Around the write in
    the body, a task whose marker matched its evals before is stamped with its
    revision after, so its next poll stays a delta. Only the template change is
    carried: an edit saved during or after the write still forces a full pass.
    A marker that did not match holds an edit no pass has covered yet: it is
    left alone, and that full pass still runs.

    A pass that does run (Resume or a rerun of a historical task, an edit of
    another eval on the task) compares each result's hash. So every task, of
    either run type, also records the hashes the write replaced, and its
    finished results stand (``kept_result_hashes``). The results themselves
    keep the hash of the definition that produced them.

    Call it inside the transaction that writes the templates: workers keep
    polling meanwhile, and must see the new definitions and markers together.
    """
    uses_template = EvalTask.evals.through.objects.filter(
        Q(customevalconfig__eval_template_id__in=template_ids)
        # A composite's hash covers its unpinned children, nested ones too.
        | Q(customevalconfig__eval_template__template_type="composite")
    )
    tasks = (
        EvalTask.no_workspace_objects.filter(
            id__in=uses_template.values("evaltask_id"),
            run_type=RunType.CONTINUOUS,
            reclassified_evals_revision__isnull=False,
        )
        .only("id", "reclassified_evals_revision")
        .prefetch_related("evals__eval_template")
        .order_by("id")
    )
    with force_primary():
        covered = [
            task
            for task in tasks
            if task.reclassified_evals_revision == _evals_revision(task)
        ]
        before = [
            (config, resolved_config_hash(config))
            for config in CustomEvalConfig.no_workspace_objects.filter(
                id__in=uses_template.values("customevalconfig_id")
            ).prefetch_related("eval_template")
        ]
    yield
    if not before:
        return
    with force_primary():
        refreshed = EvalTemplate.no_workspace_objects.in_bulk(template_ids)
        replaced = {}
        for config, old in before:
            # As it was before the write, for the same reason as below.
            config.eval_template = refreshed.get(
                config.eval_template_id, config.eval_template
            )
            new = resolved_config_hash(config)
            if new != old:
                replaced[config.id] = (new, old)
        _record_refreshed_hashes(replaced)
        for task in covered:
            # The prefetched evals, as they were before the write: reading them
            # again would count an edit saved meanwhile as already covered.
            for config in task.evals.all():
                config.eval_template = refreshed.get(
                    config.eval_template_id, config.eval_template
                )
            # Conditional: a pass that stamped the task meanwhile wins.
            EvalTask.no_workspace_objects.filter(
                id=task.id,
                reclassified_evals_revision=task.reclassified_evals_revision,
            ).update(reclassified_evals_revision=_evals_revision(task))


def _record_refreshed_hashes(replaced: dict[UUID, tuple[str, str]]) -> None:
    """Record each eval's (new, old) hash on the live tasks that use it."""
    links = EvalTask.evals.through.objects.filter(
        customevalconfig_id__in=list(replaced)
    )
    evals_by_task: dict[UUID, list[UUID]] = defaultdict(list)
    for task_id, config_id in links.values_list("evaltask_id", "customevalconfig_id"):
        evals_by_task[task_id].append(config_id)
    tasks = EvalTask.no_workspace_objects.filter(id__in=links.values("evaltask_id"))
    for task in tasks.only("id", "evals_details").order_by("id"):
        details = task.evals_details or {}
        if not isinstance(details, dict):
            # Nothing here writes the field, so an API client stored its own.
            continue
        for config_id in evals_by_task[task.id]:
            new, old = replaced[config_id]
            details = with_refreshed_hash(details, config_id, new=new, old=old)
        EvalTask.no_workspace_objects.filter(id=task.id).update(evals_details=details)


def _advance_continuous_cursor(task: EvalTask, now: datetime) -> None:
    """Park the continuous task's forward watermark at ``now - overlap``.

    ``now`` is frozen at the start of the reconcile pass (not read here) so the
    watermark tracks what the scan actually covered, never jumping past rows that
    arrived during a slow materialize. Only ever moves forward, and never before
    the task's start floor — parking at ``now - overlap`` unclamped would, for a
    task younger than the overlap, pull the floor before its start and re-admit
    pre-start history.
    """
    if task.run_type != RunType.CONTINUOUS:
        return
    start_floor = task.start_time or task.created_at
    parked = now - _CONTINUOUS_CURSOR_OVERLAP
    if start_floor is not None and parked < start_floor:
        parked = start_floor
    if task.continuous_cursor is not None and parked <= task.continuous_cursor:
        return
    task.continuous_cursor = parked
    EvalTask.objects.filter(id=task.id).update(continuous_cursor=parked)


def _skip_reasons_to_ask_again(task: EvalTask) -> tuple[str, ...]:
    """The reasons whose skipped entries this pass puts back to pending.

    The weekly spend limit's, once it no longer blocks the task: the limit was
    removed or raised above this week's recorded spend, or a new week began. An
    entry skipped because the week's spend was unknown was never evaluated
    either, so it comes back too. A continuous task without a limit holds none:
    the edit that removed its limit put them back (``update_task_configuration``).
    It is not asked, because finding them reads every skipped entry of the task
    and a continuous task makes a pass every 30 seconds.

    The run condition's, on a historical task: it reconciles once a run (its
    start, a rerun, a resume), and since the last run its condition may have
    changed, or the task it reads may have decided the row. A continuous task
    applies a changed condition from now on, as it does a new filter
    (``update_eval_task``): asking the rows it left out again would evaluate,
    and bill, rows back to the day it started.
    """
    from tracer.services.eval_tasks.gates import (
        CONDITION_SKIP_REASONS,
        SPEND_SKIP_REASONS,
        spend_gate,
    )

    reasons: tuple[str, ...] = ()
    continuous = task.run_type == RunType.CONTINUOUS
    limited = getattr(task, "weekly_spend_limit_usd", None) is not None
    if (limited or not continuous) and spend_gate(task) is None:
        reasons += SPEND_SKIP_REASONS
    if not continuous:
        reasons += CONDITION_SKIP_REASONS
    return reasons


def _requeue_unevaluated(task: EvalTask, *, resolved: ResolvedRowSet) -> int:
    """Put the entries skipped for a reason that is worth asking again
    (``_skip_reasons_to_ask_again``) back to pending. Entries skipped for any
    other reason stay skipped, and so do entries of an eval no longer on the
    task or of a row this pass proved out of scope: requeueing those would pay
    for work the task no longer wants."""
    from tracer.selectors.eval_tasks.progress import rows_skipped_for

    reasons = _skip_reasons_to_ask_again(task)
    if not reasons:
        return 0
    desired = set(resolved.matched_ids)
    candidates = set(resolved.candidate_ids)
    ids = []
    for entry in rows_skipped_for(task, reasons).iterator():
        identity = _entry_identity(entry, task.row_type)
        in_scope = (
            identity in desired
            if resolved.full_state
            else identity in desired or identity not in candidates
        )
        if in_scope:
            ids.append(entry.id)
    requeued = 0
    for chunk_start in range(0, len(ids), _REQUEUE_CHUNK):
        requeued += requeue_skipped(
            EvalLogger.objects.filter(
                id__in=ids[chunk_start : chunk_start + _REQUEUE_CHUNK],
                skipped_reason__in=reasons,
            )
        )
    return requeued


def requeue_sampled_unevaluated(task: EvalTask) -> int:
    """``_requeue_unevaluated`` for a task with a sampling policy, whose pass
    reads its rows in blocks. Every row comes back; the pass then checks each
    pending row again and drops those the policy no longer selects."""
    from tracer.selectors.eval_tasks.progress import rows_skipped_for

    reasons = _skip_reasons_to_ask_again(task)
    return requeue_skipped(rows_skipped_for(task, reasons)) if reasons else 0


def _live_count(task: EvalTask) -> int:
    # Primary, on the reconcile transaction's own connection: the count must
    # include the entries this pass just inserted (uncommitted) and any a
    # lagging replica has not applied, or ``created`` and the requeue branch
    # are decided from a stale zero.
    return EvalLogger.objects.using("default").filter(eval_task_id=str(task.id)).count()


def removed_eval_pending(task: EvalTask) -> QuerySet[EvalLogger]:
    return EvalLogger.objects.filter(
        eval_task_id=str(task.id), status=EvalEntryStatus.PENDING
    ).exclude(custom_eval_config_id__in=task.evals.values_list("id", flat=True))


def _requeue_and_drop(
    task: EvalTask,
    *,
    resolved: ResolvedRowSet,
    scope_to_candidates: bool = False,
) -> tuple[int, int]:
    hashes = {cfg.id: resolved_config_hash(cfg) for cfg in task.evals.all()}
    kept_hashes = kept_result_hashes(task, hashes)
    current_eval_ids = set(hashes)
    desired = set(resolved.matched_ids)
    candidates = set(resolved.candidate_ids)

    requeue_by_cfg: dict[object, list] = defaultdict(list)
    drop_ids: list = []
    full_state = resolved.full_state
    # Floor of the arrival/change window this delta proved — the resolver's
    # ``_continuous_floor``, read before ``_advance_continuous_cursor`` moves
    # it on. Candidacy alone only places a row inside that window; the floor is
    # what turns it into a statement about *when* the row changed.
    window_floor = getattr(task, "continuous_cursor", None)
    # Stream the live entries — we only collect ids, never hold all objects.
    # Primary: a replica that still shows an entry as RUNNING (or an old hash)
    # would skip a requeue this full proof is the only pass to make.
    entries = EvalLogger.objects.using("default").filter(eval_task_id=str(task.id))
    if scope_to_candidates:
        field = {
            RowType.SPANS: "observation_span_id",
            RowType.TRACES: "trace_id",
            RowType.SESSIONS: "trace_session_id",
            RowType.VOICE_CALLS: "observation_span_id",
        }[RowType(task.row_type)]
        entries = entries.filter(**{f"{field}__in": candidates})
    for entry in entries.iterator():
        cfg_id = entry.custom_eval_config_id
        current_eval = cfg_id in current_eval_ids
        identity = _entry_identity(entry, task.row_type)
        in_desired_read = identity in desired
        affected = full_state or identity in candidates

        if (
            current_eval
            and in_desired_read
            and entry.status == EvalEntryStatus.COMPLETED
        ):
            # Empty config_hash = a legacy row not yet baseline-stamped;
            # treat as not-stale so a reconcile mid-backfill can't re-run
            # all history. A cursor-less continuous reconcile is a full-state
            # pass; a normal delta must not requeue an old entity that may no
            # longer satisfy the current task filters.
            # current_eval: cfg_id is one of the task's evals, never None.
            if entry.config_hash and entry.config_hash not in kept_hashes[cfg_id]:  # type: ignore[index]
                requeue_by_cfg[cfg_id].append(entry.id)
        elif (
            current_eval
            and in_desired_read
            and entry.status in (EvalEntryStatus.ERRORED, EvalEntryStatus.SKIPPED)
        ):
            # A terminal failure converges: under the same eval config and the
            # same row it will fail the same way, so re-running it every pass
            # only burns evaluations (and media downloads) forever. Retry only
            # when something that can change the outcome changed — the eval
            # config (stale hash) or, on a continuous delta, the row itself.
            #
            # Candidacy is NOT that proof on its own. The cursor is parked an
            # overlap behind the ceiling, so every pass re-admits the same
            # unchanged rows for the whole overlap window and a converged
            # failure would be re-run on each poll until it aged out of it.
            # The watermark that closes the gap is ``entry.updated_at``, which
            # ``mark_terminal`` / the reaper stamp at the moment the entry
            # reached its terminal state. A candidate's change version lies in
            # ``[window_floor, ceiling)``; so when the entry terminalized
            # *before* ``window_floor`` that version is necessarily newer than
            # the state the entry was evaluated against — a real change. When
            # the entry terminalized at or after the floor we cannot separate a
            # change from the overlap re-read, so it stays terminal.
            #
            # This still converges on a genuine change: the floor advances
            # every pass, so it crosses the entry's terminal stamp within one
            # overlap and the retry fires then. The retry's own ``mark_terminal``
            # re-stamps ``updated_at`` past the row's version, so a row that did
            # not change again cannot fire a second time.
            stale = bool(entry.config_hash) and entry.config_hash != hashes[cfg_id]
            row_changed = (
                not full_state
                and identity in candidates
                and window_floor is not None
                and entry.updated_at is not None
                and entry.updated_at < window_floor
            )
            if stale or row_changed:
                requeue_by_cfg[cfg_id].append(entry.id)
        elif (
            current_eval
            and in_desired_read
            and entry.status == EvalEntryStatus.PENDING
            and entry.config_hash != hashes[cfg_id]
        ):
            requeue_by_cfg[cfg_id].append(entry.id)
        elif entry.status == EvalEntryStatus.PENDING and (
            not current_eval or (affected and not in_desired_read)
        ):
            # A continuous desired read is only the latest arrival delta. Its
            # absence is not proof that older pending work left task scope.
            # A cursor-less continuous reconcile is a full-state pass;
            # removed eval configs are PG-known and remain safe to drop in
            # either mode.
            drop_ids.append(entry.id)

    requeued = 0
    # Flatten {cfg_id: [entry_id, ...]} into one flat [entry_id, ...] list.
    all_ids = list(chain.from_iterable(requeue_by_cfg.values()))
    if all_ids:
        hash_case = Case(
            *[
                When(custom_eval_config_id=cfg_id, then=Value(hashes[cfg_id]))
                for cfg_id in requeue_by_cfg
            ],
            output_field=CharField(),
        )
        for chunk_start in range(0, len(all_ids), _REQUEUE_CHUNK):
            chunk = all_ids[chunk_start : chunk_start + _REQUEUE_CHUNK]
            requeued += EvalLogger.objects.filter(id__in=chunk).update(
                status=EvalEntryStatus.PENDING,
                config_hash=hash_case,
                error=False,
                # ``error_message`` goes with ``error``: a pending entry that
                # still carries the previous run's message describes a run that
                # no longer exists. Leaving it behind is also what made requeued
                # rows indistinguishable from fresh inserts when reading the
                # entry table.
                error_message=None,
                skipped_reason=None,
            )
    dropped = 0
    if drop_ids:
        # A dropped entry may be a Recalculate's replacement the engine took
        # over: its previous result comes back rather than staying retired.
        dropped = drop_pending_entries(EvalLogger.objects.filter(id__in=drop_ids))
    return requeued, dropped


def _continuous_requires_full_reclassification(task: EvalTask) -> bool:
    """One cursor-less full pass per eval-config revision.

    A full pass re-reads the task's whole history and re-queues every in-scope
    entry whose hash is stale, so it must run when the eval set changes (add,
    remove, edit — even outside the task views) and never otherwise. The
    persisted ``reclassified_evals_revision`` marker is the sole trigger: the
    entry table is not consulted because legacy NULL hashes and out-of-scope
    completed rows keep an old hash forever and would latch a scan-based
    trigger into a full pass on every poll. An unstamped task adopts the
    current revision as its baseline (side effect) and reports no full pass.
    """

    if not isinstance(task, EvalTask):
        return False
    if task.run_type != RunType.CONTINUOUS or task.continuous_cursor is None:
        return False
    if not task.evals.exists():
        return False
    if task.reclassified_evals_revision is None:
        # Never stamped (task created before the marker existed, or a task that
        # has only ever run deltas). Adopt the current eval set as the baseline
        # and keep polling as deltas: there is nothing known to have changed,
        # and a surprise cursor-less pass would re-admit history from before
        # the cursor.
        _stamp_reclassified_revision(task)
        return False
    return task.reclassified_evals_revision != _evals_revision(task)


def _evals_revision(task: EvalTask) -> str:
    """Content revision of the task's eval set: the sorted (config id, hash)
    pairs. Changes whenever an eval is added, removed, or edited."""
    pairs = sorted((str(cfg.id), resolved_config_hash(cfg)) for cfg in task.evals.all())
    return hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest()


def _task_revision(task: EvalTask) -> str:
    """Stable task selection/config snapshot used to fence writes."""

    if not isinstance(task, EvalTask):
        return "unit-test-task"
    eval_revisions = sorted(
        (str(cfg.id), resolved_config_hash(cfg)) for cfg in task.evals.all()
    )
    payload = {
        "id": str(task.id),
        "filters": task.filters,
        "sampling_rate": task.sampling_rate,
        "sampling_policy": task.sampling_policy,
        "spans_limit": task.spans_limit,
        "run_type": task.run_type,
        "row_type": task.row_type,
        "start_time": task.start_time,
        "continuous_cursor": task.continuous_cursor,
        "evals": eval_revisions,
    }
    return json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))


def _entry_identity(entry: EvalLogger, row_type: str) -> str:
    if row_type in (RowType.SPANS, RowType.VOICE_CALLS):
        return entry.observation_span_id
    if row_type == RowType.TRACES:
        return str(entry.trace_id)
    if row_type == RowType.SESSIONS:
        return str(entry.trace_session_id)
    raise ValueError(f"Unsupported row_type: {row_type!r}")
