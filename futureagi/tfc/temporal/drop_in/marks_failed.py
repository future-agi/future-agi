"""A drop-in workflow whose job, if it dies without recording its own end, is
marked failed by a second activity.

A job opts in with ``@temporal_activity(..., workflow_class=MarksFailedTaskWorkflow)``
and registers its marker with ``@failure_marker("<job name>")``. The job runs
exactly as under ``TaskRunnerWorkflow`` (same input, limits and retry rule).
When it ends in an activity error (it never started, stopped heartbeating, ran
past its time limit, or raised), the marker runs once with the job's arguments
on ``MARKER_QUEUE``, and the workflow then raises the job's own error unchanged.

The marker is an ordinary activity on a fixed queue, not a local activity: the
jobs are sync, and a sync local activity would run on the same worker's
activity thread pool that a backed-up job queue has already filled.

Each marker must be one idempotent conditional update: the job may have
written its own end already, or may still write one late.

What stays on the readers' give-ups (nothing here marks the row):
- the workflow itself terminated, cancelled, or timed out as a whole;
- a marker that fails on every attempt or cannot start;
- every worker on ``MARKER_QUEUE`` down.
"""

from asyncio import CancelledError
from collections.abc import Callable
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError
from temporalio.exceptions import CancelledError as TemporalCancelledError

from tfc.temporal.drop_in.decorator import temporal_activity
from tfc.temporal.drop_in.workflow import TaskRunnerInput, TaskRunnerOutput, run_job

# The one place the marker queue is set.
MARKER_QUEUE = "tasks_s"
MARKER_TIME_LIMIT = timedelta(minutes=1)
MARKER_QUEUE_WAIT = timedelta(minutes=30)
MARKER_ATTEMPTS = 3

_MARKER_SUFFIX = "__mark_failed"


def marker_name(job_name: str) -> str:
    """The marker's activity name, derived from the job's by a fixed rule."""
    return f"{job_name}{_MARKER_SUFFIX}"


def failure_marker(job_name: str) -> Callable[[Callable], Callable]:
    """Register the decorated function as ``job_name``'s marker on MARKER_QUEUE.

    It is called with the job's own arguments.
    """
    register: Callable[[Callable], Callable] = temporal_activity(
        name=marker_name(job_name),
        queue=MARKER_QUEUE,
        time_limit=int(MARKER_TIME_LIMIT.total_seconds()),
        max_retries=MARKER_ATTEMPTS - 1,
    )
    return register


@workflow.defn
class MarksFailedTaskWorkflow:
    @workflow.run
    async def run(self, input: TaskRunnerInput) -> TaskRunnerOutput:
        try:
            result = await run_job(input)
        except ActivityError as job_error:
            if not isinstance(job_error.cause, TemporalCancelledError):
                await self._mark_failed(input)
            raise
        return TaskRunnerOutput(
            activity_name=input.activity_name, result=result, status="completed"
        )

    async def _mark_failed(self, input: TaskRunnerInput) -> None:
        try:
            await workflow.execute_activity(
                marker_name(input.activity_name),
                {"args": input.args, "kwargs": input.kwargs},
                task_queue=MARKER_QUEUE,
                start_to_close_timeout=MARKER_TIME_LIMIT,
                schedule_to_start_timeout=MARKER_QUEUE_WAIT,
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=5),
                    maximum_attempts=MARKER_ATTEMPTS,
                ),
            )
        except (ActivityError, CancelledError):
            # The job's error is the one that matters; the reader's give-up
            # covers a row the marker could not reach.
            pass


__all__ = [
    "MARKER_QUEUE",
    "MarksFailedTaskWorkflow",
    "failure_marker",
    "marker_name",
]
