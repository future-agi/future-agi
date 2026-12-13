"""Unit tests for bounded Temporal history in experiment workflows."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import mock

import pytest

from tfc.temporal.experiments.types import (
    ProcessAgentWorkflowInput,
    ProcessPromptV2WorkflowInput,
    ProcessPromptWorkflowInput,
    RunExperimentInput,
)
from tfc.temporal.experiments.workflows import (
    ProcessAgentWorkflow,
    ProcessPromptV2Workflow,
    ProcessPromptWorkflow,
    RunExperimentV2Workflow,
    RunExperimentWorkflow,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


class _ContinueAsNewRaised(Exception):
    def __init__(self, next_input):
        super().__init__("continue_as_new")
        self.next_input = next_input


def test_v2_prompt_workflow_batches_evals_per_batch_and_continues_as_new():
    row_ids = [f"row-{i}" for i in range(6)]
    started_activities = []
    executed_activities = []

    async def fake_execute_activity(name, arg, **_kwargs):
        executed_activities.append((name, arg))
        if name == "setup_prompt_v2_activity":
            return {
                "status": "READY",
                "column_id": "col-1",
                "experiment_dataset_id": "edt-1",
                "row_ids": row_ids,
                "messages": [{"role": "user", "content": "hi"}],
                "model_name": "gpt-4o-mini",
                "model_config": {},
                "output_format": None,
                "run_prompt_config": None,
            }
        if name == "process_row_activity":
            # Fail row-1 to verify batched error eval cell scheduling too.
            if arg.row_id == "row-1":
                return {"status": "FAILED", "error": "boom"}
            return {"status": "COMPLETED"}
        return {"status": "COMPLETED"}

    def fake_start_activity(name, arg, **_kwargs):
        started_activities.append((name, arg))

        async def _done():
            return {"status": "COMPLETED"}

        return asyncio.create_task(_done())

    def fake_continue_as_new(next_input):
        raise _ContinueAsNewRaised(next_input)

    info_mock = SimpleNamespace(is_continue_as_new_suggested=lambda: False)

    wf = ProcessPromptV2Workflow()
    first_input = ProcessPromptV2WorkflowInput(
        experiment_id="exp-1",
        dataset_id="ds-1",
        experiment_prompt_config_id="epc-1",
        eval_template_ids=["eval-a", "eval-b"],
        max_concurrent_rows=2,
        continue_as_new_batch_threshold=2,
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.start_activity",
            side_effect=fake_start_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.continue_as_new",
            side_effect=fake_continue_as_new,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=info_mock,
        ),
    ):
        with pytest.raises(_ContinueAsNewRaised) as hop1:
            asyncio.run(wf.run(first_input))

        next_input = hop1.value.next_input
        assert next_input.row_offset == 4
        assert next_input.column_id == "col-1"
        assert next_input.completed_count == 3
        assert next_input.failed_count == 1
        assert next_input.row_ids == row_ids

        # Verify evals were batched per batch (NOT 1 activity per row):
        # Batch 0: row-0 completed (1 batch x 2 templates = 2), row-1 failed (1 error batch)
        # Batch 1: row-2, row-3 completed (1 batch x 2 templates = 2) -> total 5 started activities
        eval_batch_calls = [
            arg
            for name, arg in started_activities
            if name == "process_batch_template_eval_activity"
        ]
        assert len(eval_batch_calls) == 4
        assert eval_batch_calls[0].row_ids == ["row-0"]
        assert eval_batch_calls[2].row_ids == ["row-2", "row-3"]
        err_calls = [
            arg
            for name, arg in started_activities
            if name == "create_error_eval_cells_activity"
        ]
        assert len(err_calls) == 1
        assert err_calls[0].failed_row_ids == ["row-1"]

        # Resume hop 2: must NOT re-run setup_prompt_v2_activity and must finish rows 4..5.
        setup_calls_before = sum(
            1 for name, _ in executed_activities if name == "setup_prompt_v2_activity"
        )
        assert setup_calls_before == 1

        output = asyncio.run(wf.run(next_input))
        setup_calls_after = sum(
            1 for name, _ in executed_activities if name == "setup_prompt_v2_activity"
        )
        assert setup_calls_after == 1
        assert output.total_rows == 6
        assert output.completed_rows == 5
        assert output.failed_rows == 1
        assert output.status == "PARTIAL"


def test_v1_prompt_workflow_continues_as_new_when_suggested():
    row_ids = [f"r-{i}" for i in range(4)]
    executed = []

    async def fake_execute_activity(name, arg, **_kwargs):
        executed.append((name, arg))
        if name == "process_prompt_activity":
            return {
                "status": "READY",
                "column_id": "col-v1",
                "experiment_dataset_id": "edt-v1",
                "row_ids": row_ids,
                "messages": [],
                "model_name": "gpt-4o-mini",
                "model_config": {},
                "output_format": None,
                "run_prompt_config": None,
            }
        if name == "get_eval_templates_activity":
            return {"eval_template_ids": []}
        return {"status": "COMPLETED"}

    suggested = [True]
    info_mock = SimpleNamespace(is_continue_as_new_suggested=lambda: suggested[0])

    def fake_continue_as_new(next_input):
        raise _ContinueAsNewRaised(next_input)

    wf = ProcessPromptWorkflow()
    inp = ProcessPromptWorkflowInput(
        experiment_id="exp-v1",
        dataset_id="ds-v1",
        prompt_config={"name": "p1"},
        model="gpt-4o-mini",
        max_concurrent_rows=2,
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.continue_as_new",
            side_effect=fake_continue_as_new,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=info_mock,
        ),
    ):
        with pytest.raises(_ContinueAsNewRaised) as hop:
            asyncio.run(wf.run(inp))

        next_input = hop.value.next_input
        assert next_input.row_offset == 2
        assert next_input.completed_count == 2
        assert next_input.completed_row_ids == ["r-0", "r-1"]

        suggested[0] = False
        out = asyncio.run(wf.run(next_input))
        assert out.total_rows == 4
        assert out.completed_rows == 4
        assert out.status == "COMPLETED"
        assert sum(1 for name, _ in executed if name == "process_prompt_activity") == 1


def test_v2_parent_workflow_cleans_up_running_cells_on_child_failure():
    executed = []

    async def fake_execute_activity(name, arg, **_kwargs):
        executed.append(name)
        if name == "setup_experiment_activity":
            return {
                "status": "READY",
                "dataset_id": "ds-1",
                "prompt_configs": ["epc-1"],
                "agent_configs": [],
                "eval_template_ids": [],
                "has_base_column": False,
            }
        if name == "check_experiment_status_activity":
            return {"status": "ERROR"}
        return {"status": "COMPLETED"}

    async def fake_start_child_workflow(*_args, **_kwargs):
        async def _boom():
            raise RuntimeError("child terminated")

        return asyncio.create_task(_boom())

    wf = RunExperimentV2Workflow()
    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.start_child_workflow",
            side_effect=fake_start_child_workflow,
        ),
    ):
        out = asyncio.run(wf.run(RunExperimentInput(experiment_id="exp-fail")))

    assert out.status == "ERROR"
    assert out.failed_rows == 1
    # cleanup_running_cells_activity runs both at startup (Step 0) and after child failure.
    assert executed.count("cleanup_running_cells_activity") == 2
    assert executed.index("check_experiment_status_activity") > (
        len(executed) - 1 - executed[::-1].index("cleanup_running_cells_activity")
    )


def test_agent_workflow_batches_evals_per_batch_and_continues_as_new():
    row_ids = [f"agent-row-{i}" for i in range(6)]
    started_activities = []
    executed_activities = []

    async def fake_execute_activity(name, arg, **_kwargs):
        executed_activities.append((name, arg))
        if name == "setup_agent_activity":
            return {
                "status": "READY",
                "experiment_dataset_id": "edt-agent-1",
                "graph_version_id": "gv-1",
                "node_column_mapping": {"node-1": "col-a1", "node-2": "col-term"},
                "terminal_column_ids": ["col-term"],
                "row_ids": row_ids,
            }
        return {"status": "COMPLETED"}

    def fake_start_activity(name, arg, **_kwargs):
        started_activities.append((name, arg))

        async def _done():
            return {"status": "COMPLETED"}

        return asyncio.create_task(_done())

    async def fake_process_agent_for_row(self, *, row_id, **_kwargs):
        if row_id == "agent-row-1":
            return "FAILED"
        return "COMPLETED"

    def fake_continue_as_new(next_input):
        raise _ContinueAsNewRaised(next_input)

    info_mock = SimpleNamespace(is_continue_as_new_suggested=lambda: False)
    wf = ProcessAgentWorkflow()
    inp = ProcessAgentWorkflowInput(
        experiment_id="exp-agent-1",
        dataset_id="ds-agent-1",
        experiment_agent_config_id="eac-1",
        eval_template_ids=["et-1", "et-2"],
        max_concurrent_rows=2,
        continue_as_new_batch_threshold=2,
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.start_activity",
            side_effect=fake_start_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.continue_as_new",
            side_effect=fake_continue_as_new,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=info_mock,
        ),
        mock.patch.object(
            ProcessAgentWorkflow,
            "_process_agent_for_row",
            new=fake_process_agent_for_row,
        ),
    ):
        with pytest.raises(_ContinueAsNewRaised) as hop:
            asyncio.run(wf.run(inp))

        next_input = hop.value.next_input
        assert next_input.row_offset == 4
        assert next_input.completed_count == 3
        assert next_input.failed_count == 1
        assert next_input.terminal_column_ids == ["col-term"]

        out = asyncio.run(wf.run(next_input))
        assert out.total_rows == 6
        assert out.completed_rows == 5
        assert out.failed_rows == 1
        assert out.status == "PARTIAL"
        # setup_agent_activity ran only once (not re-run after continue-as-new)
        assert (
            sum(1 for name, _ in executed_activities if name == "setup_agent_activity")
            == 1
        )
        # Evals batched per (batch, template, terminal_col): 3 batches * 2 templates = 6
        batch_evals = [
            arg
            for name, arg in started_activities
            if name == "process_batch_template_eval_activity"
        ]
        assert len(batch_evals) == 6
        assert any(len(arg.row_ids) == 2 for arg in batch_evals)
        # Error eval cells batched once for failed batch
        err_evals = [
            arg
            for name, arg in started_activities
            if name == "create_error_eval_cells_activity"
        ]
        assert len(err_evals) == 1
        assert err_evals[0].failed_row_ids == ["agent-row-1"]


def test_v1_parent_workflow_cleans_up_running_cells_on_child_failure():
    executed = []

    async def fake_execute_activity(name, arg, **_kwargs):
        executed.append(name)
        if name == "setup_experiment_activity":
            return {
                "status": "READY",
                "dataset_id": "ds-v1",
                "prompt_configs": [{"name": "p1", "model": ["test-model"]}],
                "eval_template_ids": [],
            }
        if name == "check_experiment_status_activity":
            return {"status": "ERROR"}
        return {"status": "COMPLETED"}

    async def fake_start_child_workflow(*_args, **_kwargs):
        async def _boom():
            raise RuntimeError("child terminated")

        return asyncio.create_task(_boom())

    wf = RunExperimentWorkflow()
    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.start_child_workflow",
            side_effect=fake_start_child_workflow,
        ),
    ):
        out = asyncio.run(wf.run(RunExperimentInput(experiment_id="exp-v1-fail")))

    assert out.failed_rows == 1
    assert "cleanup_running_cells_activity" in executed
    assert executed.index("check_experiment_status_activity") > executed.index(
        "cleanup_running_cells_activity"
    )
