"""A job that dies without writing its own end has its row marked failed.

The class runs the job exactly as the generic runner does. When the job ends in
an error the job could not record itself (never started, stopped heartbeating,
ran past its limit), a marker named after the job runs once with the job's
arguments on the marker queue, and the job's own error is what the workflow
raises.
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
from tfc.temporal.drop_in.decorator import get_activity_by_name, get_temporal_activities
from tfc.temporal.drop_in.marks_failed import (
    MARKER_QUEUE,
    MarksFailedTaskWorkflow,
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
    """Run the class on the job queue; the marker has its own worker on its queue.

    With ``job=None`` nothing polls the job queue for activities, so the job
    waits there the way it would behind a full queue.
    """
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with (
            Worker(
                env.client,
                task_queue=JOB_QUEUE,
                workflows=[MarksFailedTaskWorkflow],
                activities=[job] if job else [],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=MARKER_QUEUE,
                activities=[marker.activity()],
            ),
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
    with pytest.raises(WorkflowFailureError) as failed:
        await _run(temporal_test_server_options, marker, job=None)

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
        await _run(temporal_test_server_options, marker, job=None)

    assert _job_timeout(failed.value) == TimeoutType.SCHEDULE_TO_START
    assert len(marker.calls) == marks_failed.MARKER_ATTEMPTS


def test_w5_the_marker_has_a_short_limit():
    assert marks_failed.MARKER_TIME_LIMIT <= timedelta(minutes=2)


def test_w6_every_job_naming_the_class_has_its_marker_on_the_marker_queue():
    from tfc.temporal.common.registry import _import_temporal_activity_modules

    _import_temporal_activity_modules()
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

    jobs = sorted(
        name
        for name, info in _ACTIVITY_REGISTRY.items()
        if info.get("workflow_class") is MarksFailedTaskWorkflow
    )
    assert {"run_eval_summary_task", "execute_optimiser_run"} <= set(jobs)

    on_marker_queue = {
        fn.__temporal_activity_definition.name
        for fn in get_temporal_activities(queue=MARKER_QUEUE)
    }
    for job in jobs:
        marker = get_activity_by_name(marker_name(job))
        assert marker is not None, job
        assert marker["queue"] == MARKER_QUEUE, job
        assert marker_name(job) in on_marker_queue, job


def test_w6_the_class_is_registered_where_the_jobs_run():
    from tfc.temporal.common.registry import get_workflows_for_queue

    assert MarksFailedTaskWorkflow in get_workflows_for_queue("tasks_l")


def test_w6_the_marker_name_rule_is_fixed():
    assert marker_name("run_eval_summary_task") == "run_eval_summary_task__mark_failed"
