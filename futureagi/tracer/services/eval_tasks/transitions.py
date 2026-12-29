"""Pause and resume of an eval task, shared by the app and the public API.

Both callers resolve the task in the caller's scope first. The workflow calls
are passed in so each caller keeps its own seam for them.
"""

from __future__ import annotations

import structlog

from tracer.models.observation_span import EvalEntryStatus, EvalLogger

logger = structlog.get_logger(__name__)


class TransitionRefused(Exception):
    """The task is in a status the transition does not accept."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


def pause_eval_task(task, *, signal_pause) -> None:
    from tracer.models.eval_task import EvalTaskStatus

    if task.status != EvalTaskStatus.RUNNING:
        raise TransitionRefused(
            f"Cannot pause eval task with status '{task.status}'. "
            "Only running tasks can be paused."
        )

    task.status = EvalTaskStatus.PAUSED
    task.save()

    # Nudge the running workflow to stop launching new evals immediately.
    # Best-effort: the paused status above is the durable signal the
    # workflow also honours at its next batch boundary.
    signal_pause(task.id)


def resume_eval_task(task, *, start_workflow) -> None:
    from tracer.models.eval_task import RESUMABLE_TASK_STATUSES, EvalTaskStatus

    # PAUSED and FAILED; ``RESUMABLE_TASK_STATUSES`` says why failed is
    # in it. The AI tool and the task UIs accept the same set.
    if task.status not in RESUMABLE_TASK_STATUSES:
        raise TransitionRefused(
            f"Cannot unpause eval task with status '{task.status}'. "
            "Only paused or failed tasks can be resumed."
        )

    recovered_from = task.status
    undrained = EvalLogger.objects.filter(
        eval_task_id=str(task.id),
        status__in=[EvalEntryStatus.PENDING, EvalEntryStatus.RUNNING],
    ).count()
    task.status = EvalTaskStatus.PENDING
    task.save(update_fields=["status"])

    # Pause exits the workflow; resuming starts a fresh run that picks up
    # the remaining pending/running entries.
    start_workflow(task, replace_existing=True)
    # Counts and the previous status only - never an entry payload or
    # any tenant-identifying value.
    logger.info(
        "eval_task_recovered",
        recovered_from=str(recovered_from),
        undrained_entries=undrained,
    )
