"""Regression tests for experiment stop cancellation races in Temporal workflows and activities."""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.exceptions import CancelledError as TemporalCancelledError

from model_hub.models.choices import StatusType
from tfc.temporal.experiments.activities import (
    _mark_experiment_failed_sync,
    _mark_experiment_running_sync,
)
from tfc.temporal.experiments.types import (
    RerunCellsV2WorkflowInput,
    RunExperimentInput,
)
from tfc.temporal.experiments.workflows import (
    RerunCellsV2Workflow,
    RunExperimentV2Workflow,
)


class TestExperimentCancelStatusGuards:
    def test_mark_experiment_running_does_not_overwrite_cancelled(self):
        exp_id = uuid.uuid4()
        fake_exp = MagicMock()
        fake_exp.id = exp_id
        fake_exp.status = StatusType.CANCELLED.value
        fake_exp.snapshot_dataset_id = uuid.uuid4()
        fake_exp.column_id = None

        # The running mark locks the row (select_for_update) inside a
        # transaction and leaves a cancelled experiment untouched.
        with (
            patch("tfc.temporal.experiments.activities.close_old_connections"),
            patch("django.db.transaction.atomic"),
            patch("model_hub.models.experiments.ExperimentsTable.objects") as objects,
        ):
            objects.select_for_update.return_value.get.return_value = fake_exp
            result = _mark_experiment_running_sync(str(exp_id))

        objects.select_for_update.return_value.get.assert_called_once_with(id=exp_id)
        fake_exp.save.assert_not_called()
        assert fake_exp.status == StatusType.CANCELLED.value
        assert result["status"] == "CANCELLED"

    def test_mark_experiment_failed_does_not_overwrite_cancelled(self):
        exp_id = str(uuid.uuid4())
        qs = MagicMock()
        qs.exclude.return_value.update.return_value = 0

        with (
            patch("tfc.temporal.experiments.activities.close_old_connections"),
            patch("model_hub.models.experiments.ExperimentsTable.objects") as objects,
        ):
            objects.filter.return_value = qs
            _mark_experiment_failed_sync(exp_id)

        objects.filter.assert_called_once_with(id=exp_id)
        qs.exclude.assert_called_once_with(status=StatusType.CANCELLED.value)
        qs.exclude.return_value.update.assert_called_once_with(
            status=StatusType.FAILED.value
        )


class TestExperimentWorkflowWrappedCancellation:
    def test_run_experiment_workflow_treats_wrapped_cancellation_as_cancelled(self):
        exp_id = str(uuid.uuid4())
        prompt_id = str(uuid.uuid4())
        called_activities: list[str] = []

        async def _fake_execute_activity(name, *args, **kwargs):
            called_activities.append(name)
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
            if name == "stop_experiment_cleanup_activity":
                return {"status": "CANCELLED"}
            err = RuntimeError("wrapped activity failure")
            err.__cause__ = TemporalCancelledError("activity cancelled")
            raise err

        wf = RunExperimentV2Workflow()
        wf_input = RunExperimentInput(
            experiment_id=exp_id,
            rerun_prompt_config_ids=[prompt_id],
        )

        err = RuntimeError("wrapped child failure")
        err.__cause__ = TemporalCancelledError("child cancelled")

        with (
            patch(
                "tfc.temporal.experiments.workflows.workflow.execute_activity",
                side_effect=_fake_execute_activity,
            ),
            patch(
                "tfc.temporal.experiments.workflows.workflow.start_child_workflow",
                new_callable=AsyncMock,
                side_effect=err,
            ),
            # Outside a worker there is no workflow event loop: run the
            # pre-patch (legacy) branches with an empty memo.
            patch(
                "tfc.temporal.experiments.workflows.workflow.patched",
                return_value=False,
            ),
            patch(
                "tfc.temporal.experiments.workflows.workflow.memo",
                return_value={},
            ),
            patch(
                "tfc.temporal.experiments.workflows.workflow.is_cancel_requested",
                return_value=False,
                create=True,
            ),
        ):
            out = asyncio.run(wf.run(wf_input))

        assert out.status == "CANCELLED"
        assert "stop_experiment_cleanup_activity" in called_activities
        assert "mark_experiment_failed_activity" not in called_activities

    def test_rerun_cells_workflow_treats_cancelled_mark_running_as_cancelled(self):
        exp_id = str(uuid.uuid4())
        called_activities: list[str] = []

        async def _fake_execute_activity(name, *args, **kwargs):
            called_activities.append(name)
            if name == "mark_experiment_running_activity":
                return {"experiment_id": exp_id, "status": "CANCELLED"}
            if name == "stop_experiment_cleanup_activity":
                return {"status": "CANCELLED"}
            pytest.fail(f"Unexpected activity {name}")

        wf = RerunCellsV2Workflow()
        wf_input = RerunCellsV2WorkflowInput(
            experiment_id=exp_id,
            dataset_id=str(uuid.uuid4()),
            eval_template_ids=[],
        )

        with patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=_fake_execute_activity,
        ):
            out = asyncio.run(wf.run(wf_input))

        assert out.status == "CANCELLED"
        assert called_activities == [
            "mark_experiment_running_activity",
            "stop_experiment_cleanup_activity",
        ]

    def test_rerun_cells_workflow_treats_wrapped_cancellation_as_cancelled(self):
        exp_id = str(uuid.uuid4())
        called_activities: list[str] = []

        async def _fake_execute_activity(name, *args, **kwargs):
            called_activities.append(name)
            if name == "mark_experiment_running_activity":
                return {"experiment_id": exp_id, "status": "READY"}
            if name == "stop_experiment_cleanup_activity":
                return {"status": "CANCELLED"}
            err = RuntimeError("wrapped activity failure")
            err.__cause__ = TemporalCancelledError("cancelled")
            raise err

        wf = RerunCellsV2Workflow()
        wf_input = RerunCellsV2WorkflowInput(
            experiment_id=exp_id,
            dataset_id=str(uuid.uuid4()),
            eval_template_ids=[str(uuid.uuid4())],
        )

        with (
            patch(
                "tfc.temporal.experiments.workflows.workflow.execute_activity",
                side_effect=_fake_execute_activity,
            ),
            patch(
                "tfc.temporal.experiments.workflows.workflow.is_cancel_requested",
                return_value=False,
                create=True,
            ),
        ):
            out = asyncio.run(wf.run(wf_input))

        assert out.status == "CANCELLED"
        assert "stop_experiment_cleanup_activity" in called_activities
        assert "mark_experiment_failed_activity" not in called_activities
