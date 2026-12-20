"""A stop that lands during the child-failure cleanup ends the run as CANCELLED."""

import asyncio
import uuid
from unittest.mock import patch

from temporalio.exceptions import ActivityError, RetryState
from temporalio.exceptions import CancelledError as TemporalCancelledError

from tfc.temporal.experiments.types import RunExperimentInput
from tfc.temporal.experiments.workflows import RunExperimentV2Workflow


def _activity_error(cause: BaseException) -> ActivityError:
    err = ActivityError(
        "activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="test",
        activity_type="cleanup_running_cells_activity",
        activity_id="1",
        retry_state=RetryState.NON_RETRYABLE_FAILURE,
    )
    err.__cause__ = cause
    return err


def _run_with_failed_child(cleanup_error: BaseException) -> tuple[str, list[str]]:
    exp_id = str(uuid.uuid4())
    prompt_id = str(uuid.uuid4())
    called: list[str] = []

    async def _fake_execute_activity(name, *args, **kwargs):
        called.append(name)
        if name == "mark_experiment_running_activity":
            return {
                "experiment_id": exp_id,
                "dataset_id": str(uuid.uuid4()),
                "prompt_configs": [prompt_id],
                "agent_configs": [],
                "eval_template_ids": [],
                "has_base_column": False,
                "status": "READY",
            }
        if name == "cleanup_running_cells_activity":
            raise cleanup_error
        if name == "stop_experiment_cleanup_activity":
            return {"status": "CANCELLED"}
        if name == "check_experiment_status_activity":
            return {"status": "FAILED"}
        return {}

    async def _failed_child():
        raise RuntimeError("child workflow failed")

    async def _fake_start_child_workflow(*args, **kwargs):
        return _failed_child()

    with (
        patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=_fake_execute_activity,
        ),
        patch(
            "tfc.temporal.experiments.workflows.workflow.start_child_workflow",
            side_effect=_fake_start_child_workflow,
        ),
        patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            return_value=True,
        ),
        patch(
            "tfc.temporal.experiments.workflows.workflow.is_cancel_requested",
            return_value=False,
            create=True,
        ),
    ):
        out = asyncio.run(
            RunExperimentV2Workflow().run(
                RunExperimentInput(
                    experiment_id=exp_id,
                    rerun_prompt_config_ids=[prompt_id],
                )
            )
        )
    return out.status, called


def test_stop_during_child_failure_cleanup_ends_cancelled():
    status, called = _run_with_failed_child(
        _activity_error(TemporalCancelledError("activity cancelled"))
    )

    assert status == "CANCELLED"
    assert "cleanup_running_cells_activity" in called
    assert "stop_experiment_cleanup_activity" in called
    assert "check_experiment_status_activity" not in called
    assert "mark_experiment_failed_activity" not in called


def test_failed_child_failure_cleanup_still_checks_final_status():
    status, called = _run_with_failed_child(
        _activity_error(RuntimeError("database unavailable"))
    )

    assert status == "FAILED"
    assert "cleanup_running_cells_activity" in called
    assert "check_experiment_status_activity" in called
    assert "stop_experiment_cleanup_activity" not in called
