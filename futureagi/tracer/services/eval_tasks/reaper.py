"""Reaper — resets stale ``running`` entries back to ``pending`` so a worker
that died mid-run can't strand them. A poison cap fails an item that
keeps dying after ``max_attempts`` reclaims, so it can't block task completion.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

import structlog
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from tfc.settings.runtime_setting_specs import LONGEST_RUNNING_ENTRY_SECONDS
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalRecalculation,
)

if TYPE_CHECKING:
    from tracer.models.eval_task import EvalTask

logger = structlog.get_logger(__name__)

_GAVE_UP = "reaper: max attempts exceeded"

# The shortest staleness a reap may act on when it does not know whether a
# workflow is draining the task. A reap taken blind races a run it cannot see:
# an entry claimed by an execution that is still progressing, or an activity a
# since-closed execution left in flight on a worker. Retiring such a claim
# requeues an entry whose run is still executing — it is re-claimed and
# evaluated a second time, one of its three reclaims is spent, and the first
# run's paid result is then refused by the write fence.
#
# ``LONGEST_RUNNING_ENTRY_SECONDS`` is the same bound
# ``validate_eval_execution_settings`` holds the sweep's own threshold above:
# the run-entry start-to-close ceiling times its retry attempts.
MIN_STALE_RUNNING_SECONDS = LONGEST_RUNNING_ENTRY_SECONDS + 1


def effective_stale_seconds(
    requested: int,
    *,
    workflow_confirmed_stopped: bool = False,
    no_dispatch_in_flight: bool = False,
) -> int:
    """The staleness a reap really applies — the one place the floor is decided.

    ``workflow_confirmed_stopped`` is evidence, not a preference: the caller
    describes the task's workflow immediately before it starts one and passes
    True only when the server answered that no execution owns the task id
    (absent, or closed). Then the requested threshold is used exactly, so
    Resume, Edit → Save and the sweep's restart reclaim with
    ``ReapInput``'s own 600 s instead of the ninety-minute floor — which is
    what makes those levers do anything at all within an hour and a half of a
    crash.

    What a dead workflow rules out is a *dispatcher*: no execution is claiming
    batches or retrying activities, so nothing new can take the entries this
    reap requeues. It does not rule out a thread. Terminating an execution does
    not kill an activity's Python thread, so an abandoned evaluation may still
    be running; its write is refused by the claim-epoch fence
    (``entries.running_entry_epoch``), so the row stays correct, and the
    residue is a duplicated evaluation *spend* on a task whose worker died
    mid-run. That residue closes with the run-entry thread-leak follow-up, not
    here.

    ``no_dispatch_in_flight`` is the same evidence from inside a live run: a
    continuous execution reaps between batches, after every activity it
    launched has returned or timed out, and no other execution can own the
    task id while it runs. So nothing of its own is waiting on a RUNNING entry
    there, and the same residual holds: a timed-out evaluation's thread whose
    write the claim-epoch fence refuses, at the price of a second evaluation.
    That covers only rows the run itself stamped, so ``_reap_sync`` applies
    this threshold to rows stamped since the run started (``own_claims_since``
    in ``reap_stale_running``) and keeps the floor for older ones, which a
    previous execution may have left with an activity still queued.

    Without that evidence — a progressing workflow, or a describe that could
    not answer — the floor applies. ``reap_stale_running`` itself stays exact:
    it is the primitive, and this is the policy.
    """
    if workflow_confirmed_stopped or no_dispatch_in_flight:
        return int(requested)
    return max(int(requested), MIN_STALE_RUNNING_SECONDS)


def reap_stale_running(
    task: EvalTask,
    *,
    older_than_seconds: int,
    max_attempts: int,
    own_claims_since: datetime | None = None,
    own_older_than_seconds: int | None = None,
) -> tuple[int, int]:
    """Reclaim entries stuck in ``running`` longer than ``older_than_seconds``.

    Returns ``(requeued, failed)``: under the cap → back to ``pending``
    (attempts incremented); at/over the cap → ``errored`` permanently.

    With ``own_claims_since`` and ``own_older_than_seconds`` (a continuous
    run's periodic reap), rows last stamped at or after ``own_claims_since``
    are also reclaimed once older than ``own_older_than_seconds``. Rows of an
    open Recalculate are not: their replacement is evaluated inside the user's
    request, and a stale one is finished by
    ``recalculate.recover_stale_recalculations``. A row a previous execution
    claimed but whose queued run only started after ``own_claims_since`` is
    re-stamped by ``run_entry`` and so counts as this run's; the claim-epoch
    fence still refuses the write it loses.
    """
    now = timezone.now()
    cutoff = now - timedelta(seconds=older_than_seconds)
    stale_when = Q(updated_at__lt=cutoff)
    if own_claims_since is not None and own_older_than_seconds is not None:
        own_cutoff = now - timedelta(seconds=own_older_than_seconds)
        recalculating = Exists(
            EvalRecalculation.objects.filter(replacement_id=OuterRef("pk"))
        )
        stale_when |= Q(
            ~recalculating, updated_at__gte=own_claims_since, updated_at__lt=own_cutoff
        )
    stale = EvalLogger.objects.filter(
        stale_when,
        eval_task_id=str(task.id),
        status=EvalEntryStatus.RUNNING,
    )
    failed = stale.filter(attempts__gte=max_attempts).update(
        status=EvalEntryStatus.ERRORED,
        error=True,
        error_message=_GAVE_UP,
        updated_at=now,
    )
    if failed:
        # After the reap commits: a caller may hold the task lock, and the
        # answers lock the Instant run, which retirement takes before the task.
        transaction.on_commit(partial(_record_instant_answers, task, now))
    requeued = stale.filter(attempts__lt=max_attempts).update(
        status=EvalEntryStatus.PENDING,
        attempts=F("attempts") + 1,
        updated_at=now,
    )
    return requeued, failed


def _record_instant_answers(task: EvalTask, at) -> None:
    """An Instant eval run shows the entries just given up on as failed (not
    still pending) while it runs. Runs once the reap has committed, holding
    no task lock. Never fails the reap."""
    from tracer.services.instant_eval_answers import record_answers

    ids = EvalLogger.objects.filter(
        eval_task_id=str(task.id),
        status=EvalEntryStatus.ERRORED,
        error_message=_GAVE_UP,
        updated_at=at,
    ).values_list("id", flat=True)
    try:
        with transaction.atomic():
            record_answers(task.id, ids)
    except Exception:
        logger.warning(
            "instant_eval_reaped_answers_failed", task_id=str(task.id), exc_info=True
        )
