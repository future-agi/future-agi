"""A job that dies without writing its own end has its row marked failed.

The class runs the job exactly as the generic runner does. When the job ends in
an error the job could not record itself (never started, stopped heartbeating,
ran past its limit), a marker named after the job runs with the job's
arguments as a local activity of the workflow's own worker, and the job's own
error is what the workflow raises.
"""

import uuid
from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError, TimeoutError, TimeoutType
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.drop_in import marks_failed
from tfc.temporal.drop_in.marks_failed import (
    MARKS_FAILED_QUEUES,
    MarksFailedTaskWorkflow,
    failure_marker,
    marker_activity,
    marker_name,
)
from tfc.temporal.drop_in.workflow import TaskRunnerInput

JOB = "ks71_test_job"
JOB_QUEUE = "ks71-job-queue"
ARGS = ["row-1", "2026-12-05T00:00:00+00:00"]
KWARGS = {"why": "test"}


class _Marker:
    def __init__(self, fails=False):
        self.calls = []
        self.fails = fails

    def activity(self):
        @activity.defn(name=marker_name(JOB))
        async def mark(input_data: dict):
            self.calls.append(input_data)
            if self.fails:
                raise RuntimeError("marker broke")

        return mark


def _job(behaviour):
    @activity.defn(name=JOB)
    async def job(input_data: dict):
        return await behaviour(input_data)

    return job


def _input(**overrides):
    values = {
        "activity_name": JOB,
        "args": ARGS,
        "kwargs": KWARGS,
        "queue": JOB_QUEUE,
        "time_limit": 60,
        "max_retries": 0,
        "schedule_to_start_timeout": 60,
    }
    values.update(overrides)
    return TaskRunnerInput(**values)


async def _run(options, marker, job=None, **overrides):
    """Run the class on the job queue, its marker registered on the same worker.

    With ``job=None`` the worker takes no activity tasks from the queue (it
    runs local activities only), so the job waits there the way it would
    behind a full queue.
    """
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=JOB_QUEUE,
            workflows=[MarksFailedTaskWorkflow],
            activities=[marker.activity(), *([job] if job else [])],
            no_remote_activities=job is None,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            return await env.client.execute_workflow(
                MarksFailedTaskWorkflow.run,
                _input(**overrides),
                id=f"ks71-{uuid.uuid4()}",
                task_queue=JOB_QUEUE,
            )


def _job_timeout(failure: WorkflowFailureError) -> TimeoutType:
    cause = failure.cause
    assert isinstance(cause, ActivityError)
    assert isinstance(cause.cause, TimeoutError)
    return cause.cause.type


async def test_w1_a_job_that_succeeds_runs_no_marker(temporal_test_server_options):
    async def ok(input_data):
        return {"done": input_data["args"][0]}

    marker = _Marker()
    out = await _run(temporal_test_server_options, marker, job=_job(ok))

    assert out.status == "completed"
    assert out.result == {"done": "row-1"}
    assert marker.calls == []


async def test_w2_a_job_that_never_starts_is_marked_once_with_its_args(
    temporal_test_server_options,
):
    marker = _Marker()
    # The time-skipping server waits out a queued job's schedule-to-start limit
    # in real time; the rule under test is the same at one second.
    with pytest.raises(WorkflowFailureError) as failed:
        await _run(
            temporal_test_server_options,
            marker,
            job=None,
            schedule_to_start_timeout=1,
        )

    assert _job_timeout(failed.value) == TimeoutType.SCHEDULE_TO_START
    assert marker.calls == [{"args": ARGS, "kwargs": KWARGS}]


async def test_w3_a_job_that_stops_heartbeating_is_marked(
    temporal_test_server_options, monkeypatch
):
    # The real limit is five minutes; the rule under test is the same at one second.
    monkeypatch.setattr(
        "tfc.temporal.drop_in.workflow.JOB_HEARTBEAT_TIMEOUT", timedelta(seconds=1)
    )

    async def silent(_input_data):
        import asyncio

        await asyncio.sleep(30)

    marker = _Marker()
    with pytest.raises(WorkflowFailureError) as failed:
        await _run(temporal_test_server_options, marker, job=_job(silent))

    assert _job_timeout(failed.value) == TimeoutType.HEARTBEAT
    assert marker.calls == [{"args": ARGS, "kwargs": KWARGS}]


async def test_w4_a_job_past_its_time_limit_is_marked(temporal_test_server_options):
    async def slow(_input_data):
        import asyncio

        while True:
            activity.heartbeat()
            await asyncio.sleep(0.2)

    marker = _Marker()
    with pytest.raises(WorkflowFailureError) as failed:
        await _run(temporal_test_server_options, marker, job=_job(slow), time_limit=2)

    assert _job_timeout(failed.value) == TimeoutType.START_TO_CLOSE
    assert marker.calls == [{"args": ARGS, "kwargs": KWARGS}]


async def test_w5_a_failing_marker_leaves_the_jobs_error_raised(
    temporal_test_server_options,
):
    marker = _Marker(fails=True)
    with pytest.raises(WorkflowFailureError) as failed:
        await _run(
            temporal_test_server_options,
            marker,
            job=None,
            schedule_to_start_timeout=1,
        )

    assert _job_timeout(failed.value) == TimeoutType.SCHEDULE_TO_START
    assert len(marker.calls) == marks_failed.MARKER_ATTEMPTS


def test_w5_the_marker_has_a_short_limit():
    assert marks_failed.MARKER_TIME_LIMIT <= timedelta(seconds=30)
    assert marks_failed.MARKER_ATTEMPTS <= 5


def test_w6_every_job_naming_the_class_has_its_marker_where_it_runs():
    from tfc.temporal.common.registry import (
        get_activities_for_queue,
        get_workflows_for_queue,
    )
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

    registered = {
        queue: get_activities_for_queue(queue) for queue in MARKS_FAILED_QUEUES
    }
    jobs = {
        name: info["queue"]
        for name, info in _ACTIVITY_REGISTRY.items()
        if info.get("workflow_class") is MarksFailedTaskWorkflow
    }
    assert {"run_eval_summary_task", "execute_optimiser_run"} <= set(jobs)

    for job, queue in jobs.items():
        assert queue in MARKS_FAILED_QUEUES, job
        assert MarksFailedTaskWorkflow in get_workflows_for_queue(queue), job
        marker = marker_activity(job)
        assert marker is not None, job
        assert marker in registered[queue], job


def test_w6_the_marker_name_rule_is_fixed():
    assert marker_name("run_eval_summary_task") == "run_eval_summary_task__mark_failed"


# --- the marker's slot and thread (Mason's condition 3d) ----------------------

POOL_JOB = "ks71_pool_job"
L_QUEUE = "ks71-pool-l"
S_QUEUE = "ks71-pool-s"


def _blocker(release, started):
    """A drop-in job that holds one of the loop's pool threads until released."""
    from tfc.temporal.drop_in.decorator import _create_real_activity

    def block():
        started.append(True)
        # Far longer than the test waits: no thread comes back meanwhile.
        release.wait(600)

    return _create_real_activity("ks71_pool_blocker", block)


def _pool_wiring(calls, monkeypatch):
    """The marker as built: a local activity of the workflow's worker, doing
    its update on a private thread."""
    failure_marker(POOL_JOB)(lambda *a, **k: calls.append((list(a), k)))
    return [marker_activity(POOL_JOB)], []


async def test_3d_the_marker_completes_while_the_pool_and_the_marker_queue_are_full(
    temporal_test_server_options, monkeypatch
):
    """One process polls both queues on one loop. Drop-in jobs fill the loop's
    pool and the job queue's slots; a drop-in job holds the other queue's only
    slot while it waits for a thread. The job never starts; its marker must
    still complete."""
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from tfc.temporal.drop_in.workflow import TaskRunnerWorkflow

    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(pool)
    release, started, calls = threading.Event(), [], []
    blocker = _blocker(release, started)
    on_l, on_s = _pool_wiring(calls, monkeypatch)
    try:
        async with await WorkflowEnvironment.start_time_skipping(
            **temporal_test_server_options
        ) as env:
            async with (
                Worker(
                    env.client,
                    task_queue=L_QUEUE,
                    workflows=[MarksFailedTaskWorkflow, TaskRunnerWorkflow],
                    activities=[blocker, *on_l],
                    max_concurrent_activities=2,
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue=S_QUEUE,
                    workflows=[TaskRunnerWorkflow],
                    activities=[blocker, *on_s],
                    max_concurrent_activities=1,
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
            ):
                for queue in (L_QUEUE, L_QUEUE, S_QUEUE):
                    await env.client.start_workflow(
                        TaskRunnerWorkflow.run,
                        TaskRunnerInput(
                            activity_name="ks71_pool_blocker",
                            args=[],
                            kwargs={},
                            queue=queue,
                            time_limit=3600,
                            max_retries=0,
                        ),
                        id=f"ks71-blocker-{uuid.uuid4()}",
                        task_queue=queue,
                    )
                for _ in range(100):
                    if len(started) >= 2:
                        break
                    await asyncio.sleep(0.1)
                assert len(started) == 2  # the pool is full

                handle = await env.client.start_workflow(
                    MarksFailedTaskWorkflow.run,
                    TaskRunnerInput(
                        activity_name=POOL_JOB,
                        args=ARGS,
                        kwargs=KWARGS,
                        queue=L_QUEUE,
                        time_limit=60,
                        max_retries=0,
                        schedule_to_start_timeout=2,
                    ),
                    id=f"ks71-pool-job-{uuid.uuid4()}",
                    task_queue=L_QUEUE,
                )
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(handle.result(), timeout=20)
                assert calls == [(ARGS, KWARGS)]
    finally:
        release.set()
        pool.shutdown(wait=False)
