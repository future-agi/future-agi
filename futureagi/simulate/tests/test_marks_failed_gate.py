"""The two jobs start under MarksFailedTaskWorkflow only once the setting is on.

Off (the default), they start under the shared TaskRunnerWorkflow with the
same input, as before the class existed, so web never starts a class an older
worker does not have. Every other job starts as it always did, whatever the
setting says. The Temporal client is a mock: nothing leaves the process.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY, temporal_activity
from tfc.temporal.drop_in.marks_failed import MarksFailedTaskWorkflow
from tfc.temporal.drop_in.workflow import TaskRunnerWorkflow
from tfc.temporal.sql_workbench import SQLExecutionWorkflow


@pytest.fixture(autouse=True)
def _isolate_registry():
    snapshot = dict(_ACTIVITY_REGISTRY)
    try:
        yield
    finally:
        _ACTIVITY_REGISTRY.clear()
        _ACTIVITY_REGISTRY.update(snapshot)


def _started(start):
    """Run ``start`` (an apply_async call) and return the workflow run method
    and the input the client was asked to start."""
    client = MagicMock()
    client.namespace = "test-ns"
    client.start_workflow = AsyncMock(return_value=MagicMock())
    with (
        patch("tfc.temporal.common.client.get_client", AsyncMock(return_value=client)),
        patch(
            "tfc.temporal.common.client._run_async_in_sync_context",
            side_effect=lambda dispatch: asyncio.run(dispatch()),
        ),
    ):
        start()
    assert client.start_workflow.await_count == 1
    run, workflow_input = client.start_workflow.await_args.args[:2]
    return run, workflow_input


def _summary_start():
    from simulate.tasks.eval_summary_tasks import run_eval_summary_task

    return _started(
        lambda: run_eval_summary_task.apply_async(
            args=("te-1", "2026-12-05T00:00:00+00:00")
        )
    )


def _optimiser_start():
    from simulate.tasks.agent_optimiser_tasks import execute_optimiser_run

    return _started(lambda: execute_optimiser_run.apply_async(args=("run-1",)))


JOBS = [_summary_start, _optimiser_start]


@pytest.mark.parametrize("start", JOBS)
def test_with_the_setting_off_the_jobs_start_under_the_shared_workflow(settings, start):
    settings.TEMPORAL_MARKS_FAILED_WORKFLOW_ENABLED = False
    off_run, off_input = start()
    settings.TEMPORAL_MARKS_FAILED_WORKFLOW_ENABLED = True
    _, on_input = start()

    assert off_run == TaskRunnerWorkflow.run
    assert off_input == on_input


@pytest.mark.parametrize("start", JOBS)
def test_with_the_setting_on_the_jobs_start_under_the_class(settings, start):
    settings.TEMPORAL_MARKS_FAILED_WORKFLOW_ENABLED = True

    run, _ = start()

    assert run == MarksFailedTaskWorkflow.run


def test_the_setting_is_off_unless_set():
    from django.conf import settings

    assert settings.TEMPORAL_MARKS_FAILED_WORKFLOW_ENABLED is False


@pytest.mark.parametrize(
    "workflow_class, expected",
    [(None, TaskRunnerWorkflow.run), (SQLExecutionWorkflow, SQLExecutionWorkflow.run)],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_another_jobs_start_is_unchanged_by_the_setting(
    settings, enabled, workflow_class, expected
):
    settings.TEMPORAL_MARKS_FAILED_WORKFLOW_ENABLED = enabled

    @temporal_activity(
        name="ks71_gate_probe", queue="tasks_s", workflow_class=workflow_class
    )
    def probe(run_id):
        return run_id

    run, _ = _started(lambda: probe.apply_async(args=("x",)))

    assert run == expected
