"""A drop-in workflow whose job, if it dies without recording its own end, is
marked failed by a marker.

A job opts in with ``@temporal_activity(..., workflow_class=MarksFailedTaskWorkflow)``
on a queue in MARKS_FAILED_QUEUES, and registers its marker with
``@failure_marker("<job name>")`` on a sync function taking the job's own
arguments. The job runs exactly as under ``TaskRunnerWorkflow`` (same input,
limits and retry rule). When it ends in an activity error (it never started,
stopped heartbeating, ran past its time limit, or raised), the marker runs
with the job's arguments, and the workflow then raises the job's own error
unchanged.

Where the marker gets its slot and its thread. ``manage.py start_temporal_worker``
runs one worker per queue on one event loop, and a drop-in job runs its sync
code on that loop's default thread pool. When the job queue is backed up, the
jobs hold that pool, and the same process's other queues hold their slots while
they wait on it. So the marker is not a drop-in function on any queue: it is a
local activity, run by the worker that runs this workflow from its own
local-activity slots, and it does its update on a private thread
(``ThreadSensitiveContext``, as ``common/activity_thread.py`` does).

Each marker must be one idempotent conditional update: the job may have
written its own end already, or may still write one late.

What stays on the readers' give-ups (nothing here marks the row):
- the workflow itself terminated, cancelled, or timed out as a whole;
- no worker on the job's queue to run this workflow: neither the job nor its
  marker is ever scheduled;
- a marker that fails on every attempt;
- the worker running the workflow gone before the marker ran;
- a job started on a queue outside MARKS_FAILED_QUEUES, where the marker is
  not registered;
- a worker rolled back to a release without this class while runs started
  under it are open (turn TEMPORAL_MARKS_FAILED_WORKFLOW_ENABLED off first);
- a job started while that setting is off: it runs under TaskRunnerWorkflow,
  with no marker.
"""

from asyncio import CancelledError
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.db import close_old_connections
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, FailureError
from temporalio.exceptions import CancelledError as TemporalCancelledError

from tfc.temporal.drop_in.workflow import TaskRunnerInput, TaskRunnerOutput, run_job

# The queues this workflow, and so each marker, is registered on.
MARKS_FAILED_QUEUES = ("tasks_l", "tasks_xl")
# One update: a try is seconds, and a few tries (condition 8).
MARKER_TIME_LIMIT = timedelta(seconds=10)
MARKER_RETRY_INTERVAL = timedelta(seconds=1)
MARKER_ATTEMPTS = 3

_MARKER_SUFFIX = "__mark_failed"
_MARKERS: dict[str, Callable[..., Any]] = {}


def marker_name(job_name: str) -> str:
    """The marker's activity name, derived from the job's by a fixed rule."""
    return f"{job_name}{_MARKER_SUFFIX}"


def failure_marker(job_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Make the decorated sync function ``job_name``'s marker.

    The function is returned unchanged; the marker activity that runs it on a
    private thread is kept for registration (``markers_by_queue``).
    """

    def register(mark: Callable[..., Any]) -> Callable[..., Any]:
        @activity.defn(name=marker_name(job_name))
        async def marker(input_data: dict) -> None:
            async with ThreadSensitiveContext():
                try:
                    await sync_to_async(mark, thread_sensitive=True)(
                        *input_data.get("args", ()), **input_data.get("kwargs", {})
                    )
                finally:
                    # The private thread dies with the context; close the
                    # connection it opened there.
                    await sync_to_async(close_old_connections, thread_sensitive=True)()

        _MARKERS[job_name] = marker
        return mark

    return register


def marker_activity(job_name: str) -> Callable[..., Any] | None:
    """The marker activity registered for ``job_name``, if any."""
    return _MARKERS.get(job_name)


def markers_by_queue(jobs: dict[str, dict[str, Any]]) -> dict[str, list[Callable]]:
    """Each queue in MARKS_FAILED_QUEUES with the markers of the jobs (from the
    drop-in registry) that run this workflow on it."""
    found: dict[str, list[Callable]] = {queue: [] for queue in MARKS_FAILED_QUEUES}
    for job_name, info in jobs.items():
        marker = _MARKERS.get(job_name)
        if marker is None or info.get("workflow_class") is not MarksFailedTaskWorkflow:
            continue
        if info.get("queue") in found:
            found[info["queue"]].append(marker)
    return found


@workflow.defn
class MarksFailedTaskWorkflow:
    @staticmethod
    def may_start() -> bool:
        """Whether a job naming this class is started under it; asked by the
        runner, on the starting side only. See the setting's comment."""
        from django.conf import settings

        return bool(getattr(settings, "TEMPORAL_MARKS_FAILED_WORKFLOW_ENABLED", False))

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
            await workflow.execute_local_activity(
                marker_name(input.activity_name),
                {"args": input.args, "kwargs": input.kwargs},
                start_to_close_timeout=MARKER_TIME_LIMIT,
                retry_policy=RetryPolicy(
                    initial_interval=MARKER_RETRY_INTERVAL,
                    maximum_attempts=MARKER_ATTEMPTS,
                ),
            )
        except (FailureError, CancelledError):
            # Any failure the marker comes back with (a local activity's own
            # error arrives unwrapped, not as an ActivityError). The job's
            # error is the one raised; the readers' give-ups cover a row the
            # marker could not reach.
            pass


__all__ = [
    "MARKS_FAILED_QUEUES",
    "MarksFailedTaskWorkflow",
    "failure_marker",
    "marker_activity",
    "marker_name",
    "markers_by_queue",
]
