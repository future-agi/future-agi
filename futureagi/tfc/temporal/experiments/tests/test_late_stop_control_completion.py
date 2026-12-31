"""Unit tests for cooperative run-control completion on late stop signals."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import mock

import pytest

from tfc.temporal.experiments.types import (
    ProcessAgentWorkflowInput,
    ProcessPromptV2WorkflowInput,
)
from tfc.temporal.experiments.workflows import (
    _AGENT_ROW_BATCHING_PATCH,
    _COMPLETE_CONTROL_NO_LATE_STOP_PATCH,
    ControlledRun,
    ProcessAgentWorkflow,
    ProcessPromptV2Workflow,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


def _workflow_info(workflow_id: str = "wf-1", run_id: str = "run-1") -> SimpleNamespace:
    return SimpleNamespace(
        workflow_id=workflow_id,
        run_id=run_id,
        is_continue_as_new_suggested=lambda: False,
    )


def _native_context(execution_mode: str = "prompt") -> dict[str, str]:
    return {
        "plan_id": "plan-1",
        "plan_hash": "hash-1",
        "run_id": "run-1",
        "execution_id": "exec-1",
        "config_id": "epc-1",
        "output_column_id": "col-1",
        "execution_mode": execution_mode,
    }


def test_complete_control_skips_wait_on_late_stop_outside_workflow() -> None:
    run = ControlledRun()
    run._control_enabled = True
    run._control_identity = {"experiment_id": "exp-1", "config_id": "epc-1"}
    run.set_run_stopped(True)
    phases: list[str] = []

    async def fake_execute_activity(name: str, arg: dict, **_kwargs):
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "OK"}

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=False,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=AssertionError("complete_control must not wait on late stop"),
        ),
    ):
        asyncio.run(run.complete_control())

    assert phases == ["COMPLETED"]
    assert run._control_stopped is False
    assert run._control_drained is False
    assert run._control_finished is True
    assert run.run_control()["status"] == "COMPLETED"


def test_complete_control_normal_finish_does_not_probe_late_stop_patch() -> None:
    run = ControlledRun()
    run._control_enabled = True
    run._control_identity = {"experiment_id": "exp-1", "config_id": "epc-1"}
    probed_patches: list[str] = []
    phases: list[str] = []

    async def fake_execute_activity(name: str, arg: dict, **_kwargs):
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "OK"}

    def fake_patched(patch_id: str) -> bool:
        probed_patches.append(patch_id)
        return True

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            side_effect=fake_patched,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
    ):
        asyncio.run(run.complete_control())

    assert phases == ["COMPLETED"]
    assert probed_patches == []


def test_complete_control_replays_pre_patch_late_stop_history() -> None:
    run = ControlledRun()
    run._control_enabled = True
    run._control_identity = {"experiment_id": "exp-1", "config_id": "epc-1"}
    run.set_run_stopped(True)
    phases: list[str] = []
    wait_calls = 0

    async def fake_execute_activity(name: str, arg: dict, **_kwargs):
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "OK"}

    async def fake_wait_condition(predicate):
        nonlocal wait_calls
        wait_calls += 1
        assert predicate() is False
        run.set_run_stopped(False)
        assert predicate() is True

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            side_effect=lambda patch_id: (
                patch_id != _COMPLETE_CONTROL_NO_LATE_STOP_PATCH
            ),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=fake_wait_condition,
        ),
    ):
        asyncio.run(run.complete_control())

    assert wait_calls == 1
    assert phases == ["STOPPED", "RUNNING", "COMPLETED"]
    assert run.run_control()["status"] == "COMPLETED"


@pytest.mark.parametrize("execution_mode", ["prompt", "eval_only"])
def test_prompt_v2_late_stop_during_final_batch_completes_without_waiting(
    execution_mode: str,
) -> None:
    wf = ProcessPromptV2Workflow()
    phases: list[str] = []
    dispatched: list[str] = []

    async def fake_execute_activity(name: str, arg, **_kwargs):
        if name == "setup_prompt_v2_activity":
            return {
                "status": "READY",
                "column_id": "col-1",
                "experiment_dataset_id": "edt-1",
                "row_ids": ["row-1", "row-2"],
                "messages": [{"role": "user", "content": "hi"}],
                "model_name": "gpt-4o-mini",
                "model_config": {},
                "output_format": None,
                "run_prompt_config": None,
            }
        if name == "process_row_activity":
            dispatched.append(arg.row_id)
            if arg.row_id == "row-2":
                wf.set_run_stopped(True)
            return {"status": "COMPLETED"}
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "COMPLETED"}

    wf_input = ProcessPromptV2WorkflowInput(
        experiment_id="exp-1",
        dataset_id="ds-1",
        experiment_prompt_config_id="epc-1",
        max_concurrent_rows=1,
        native_context=_native_context(execution_mode=execution_mode),
        native_run_id="run-1",
        native_execution_id="exec-1",
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=_workflow_info("prompt-wf", "prompt-run"),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=AssertionError("late stop must not wait for resume"),
        ),
    ):
        result = asyncio.run(wf.run(wf_input))

    assert result.status == "COMPLETED"
    assert result.completed_rows == 2
    assert dispatched == ["row-1", "row-2"]
    assert phases == ["COMPLETED"]
    assert wf.run_control()["status"] == "COMPLETED"


def test_prompt_v2_late_stop_on_zero_row_run_completes_without_waiting() -> None:
    wf = ProcessPromptV2Workflow()
    phases: list[str] = []

    async def fake_execute_activity(name: str, arg, **_kwargs):
        if name == "setup_prompt_v2_activity":
            wf.set_run_stopped(True)
            return {
                "status": "READY",
                "column_id": "col-1",
                "experiment_dataset_id": "edt-1",
                "row_ids": [],
                "messages": [],
                "model_name": "gpt-4o-mini",
                "model_config": {},
                "output_format": None,
                "run_prompt_config": None,
            }
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "COMPLETED"}

    wf_input = ProcessPromptV2WorkflowInput(
        experiment_id="exp-zero",
        dataset_id="ds-1",
        experiment_prompt_config_id="epc-1",
        max_concurrent_rows=2,
        native_context=_native_context(),
        native_run_id="run-1",
        native_execution_id="exec-1",
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=_workflow_info("prompt-zero-wf", "prompt-zero-run"),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=AssertionError("zero-row late stop must not wait"),
        ),
    ):
        result = asyncio.run(wf.run(wf_input))

    assert result.status == "COMPLETED"
    assert result.total_rows == 0
    assert phases == ["COMPLETED"]
    assert wf.run_control()["status"] == "COMPLETED"


def test_prompt_v2_early_stop_still_pauses_between_batches_and_resumes() -> None:
    wf = ProcessPromptV2Workflow()
    phases: list[str] = []
    dispatched: list[str] = []
    paused_after_rows: list[list[str]] = []

    async def fake_execute_activity(name: str, arg, **_kwargs):
        if name == "setup_prompt_v2_activity":
            return {
                "status": "READY",
                "column_id": "col-1",
                "experiment_dataset_id": "edt-1",
                "row_ids": ["row-1", "row-2"],
                "messages": [{"role": "user", "content": "hi"}],
                "model_name": "gpt-4o-mini",
                "model_config": {},
                "output_format": None,
                "run_prompt_config": None,
            }
        if name == "process_row_activity":
            dispatched.append(arg.row_id)
            if arg.row_id == "row-1":
                wf.set_run_stopped(True)
            return {"status": "COMPLETED"}
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "COMPLETED"}

    async def fake_wait_condition(predicate):
        assert wf.run_control()["status"] == "STOPPED"
        paused_after_rows.append(list(dispatched))
        assert predicate() is False
        wf.set_run_stopped(False)
        assert predicate() is True

    wf_input = ProcessPromptV2WorkflowInput(
        experiment_id="exp-early",
        dataset_id="ds-1",
        experiment_prompt_config_id="epc-1",
        max_concurrent_rows=1,
        native_context=_native_context(),
        native_run_id="run-1",
        native_execution_id="exec-1",
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=_workflow_info("prompt-early-wf", "prompt-early-run"),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=fake_wait_condition,
        ),
    ):
        result = asyncio.run(wf.run(wf_input))

    assert paused_after_rows == [["row-1"]]
    assert dispatched == ["row-1", "row-2"]
    assert phases == ["STOPPED", "RUNNING", "COMPLETED"]
    assert result.status == "COMPLETED"
    assert wf.run_control()["status"] == "COMPLETED"


@pytest.mark.parametrize("batched", [True, False])
def test_agent_late_stop_during_final_batch_drains_evals_and_completes(
    batched: bool,
) -> None:
    wf = ProcessAgentWorkflow()
    phases: list[str] = []
    dispatched: list[str] = []
    eval_drained = False

    async def fake_execute_activity(name: str, arg, **_kwargs):
        if name == "setup_agent_activity":
            return {
                "status": "READY",
                "experiment_dataset_id": "edt-agent-1",
                "graph_version_id": "gv-1",
                "node_column_mapping": {"node-1": "col-agent-1"},
                "terminal_column_ids": ["col-agent-1"],
                "row_ids": ["row-1", "row-2"],
            }
        if name == "prepare_agent_row_activity":
            dispatched.append(arg.row_id)
            if arg.row_id == "row-2":
                wf.set_run_stopped(True)
            return {
                "status": "READY",
                "graph_execution_id": f"ge-{arg.row_id}",
                "input_payload": {"row_id": arg.row_id},
            }
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "COMPLETED"}

    async def fake_execute_child_workflow(_run_fn, _arg, **_kwargs):
        return SimpleNamespace(status="SUCCESS", output_payload={"ok": True})

    def fake_start_activity(_name: str, _arg, **_kwargs):
        async def _eval():
            nonlocal eval_drained
            eval_drained = True
            return {"status": "COMPLETED"}

        return asyncio.create_task(_eval())

    wf_input = ProcessAgentWorkflowInput(
        experiment_id="exp-agent-late",
        dataset_id="ds-1",
        experiment_agent_config_id="eac-1",
        eval_template_ids=["eval-a"],
        max_concurrent_rows=1,
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            side_effect=lambda patch_id: (
                batched if patch_id == _AGENT_ROW_BATCHING_PATCH else True
            ),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=_workflow_info("agent-late-wf", "agent-late-run"),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_child_workflow",
            side_effect=fake_execute_child_workflow,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.start_activity",
            side_effect=fake_start_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=AssertionError("agent late stop must not wait for resume"),
        ),
    ):
        result = asyncio.run(wf.run(wf_input))

    assert result.status == "COMPLETED"
    assert result.completed_rows == 2
    assert dispatched == ["row-1", "row-2"]
    assert eval_drained is True
    assert phases == ["COMPLETED"]
    assert wf.run_control()["status"] == "COMPLETED"


@pytest.mark.parametrize("batched", [True, False])
def test_agent_late_stop_on_zero_row_run_completes_without_waiting(
    batched: bool,
) -> None:
    wf = ProcessAgentWorkflow()
    phases: list[str] = []

    async def fake_execute_activity(name: str, arg, **_kwargs):
        if name == "setup_agent_activity":
            wf.set_run_stopped(True)
            return {
                "status": "READY",
                "experiment_dataset_id": "edt-agent-zero",
                "graph_version_id": "gv-1",
                "node_column_mapping": {"node-1": "col-agent-1"},
                "terminal_column_ids": ["col-agent-1"],
                "row_ids": [],
            }
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "COMPLETED"}

    wf_input = ProcessAgentWorkflowInput(
        experiment_id="exp-agent-zero",
        dataset_id="ds-1",
        experiment_agent_config_id="eac-1",
        max_concurrent_rows=1,
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            side_effect=lambda patch_id: (
                batched if patch_id == _AGENT_ROW_BATCHING_PATCH else True
            ),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=_workflow_info("agent-zero-wf", "agent-zero-run"),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=AssertionError("zero-row agent late stop must not wait"),
        ),
    ):
        result = asyncio.run(wf.run(wf_input))

    assert result.status == "COMPLETED"
    assert result.total_rows == 0
    assert phases == ["COMPLETED"]
    assert wf.run_control()["status"] == "COMPLETED"


@pytest.mark.parametrize("batched", [True, False])
def test_agent_early_stop_still_pauses_between_batches_and_resumes(
    batched: bool,
) -> None:
    wf = ProcessAgentWorkflow()
    phases: list[str] = []
    dispatched: list[str] = []
    paused_after_rows: list[list[str]] = []

    async def fake_execute_activity(name: str, arg, **_kwargs):
        if name == "setup_agent_activity":
            return {
                "status": "READY",
                "experiment_dataset_id": "edt-agent-early",
                "graph_version_id": "gv-1",
                "node_column_mapping": {"node-1": "col-agent-1"},
                "terminal_column_ids": ["col-agent-1"],
                "row_ids": ["row-1", "row-2"],
            }
        if name == "prepare_agent_row_activity":
            dispatched.append(arg.row_id)
            if arg.row_id == "row-1":
                wf.set_run_stopped(True)
            return {
                "status": "READY",
                "graph_execution_id": f"ge-{arg.row_id}",
                "input_payload": {"row_id": arg.row_id},
            }
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "COMPLETED"}

    async def fake_execute_child_workflow(_run_fn, _arg, **_kwargs):
        return SimpleNamespace(status="SUCCESS", output_payload={"ok": True})

    async def fake_wait_condition(predicate):
        assert wf.run_control()["status"] == "STOPPED"
        paused_after_rows.append(list(dispatched))
        assert predicate() is False
        wf.set_run_stopped(False)
        assert predicate() is True

    wf_input = ProcessAgentWorkflowInput(
        experiment_id="exp-agent-early",
        dataset_id="ds-1",
        experiment_agent_config_id="eac-1",
        max_concurrent_rows=1,
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            side_effect=lambda patch_id: (
                batched if patch_id == _AGENT_ROW_BATCHING_PATCH else True
            ),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=_workflow_info("agent-early-wf", "agent-early-run"),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_child_workflow",
            side_effect=fake_execute_child_workflow,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=fake_wait_condition,
        ),
    ):
        result = asyncio.run(wf.run(wf_input))

    assert paused_after_rows == [["row-1"]]
    assert dispatched == ["row-1", "row-2"]
    assert phases == ["STOPPED", "RUNNING", "COMPLETED"]
    assert result.status == "COMPLETED"
    assert wf.run_control()["status"] == "COMPLETED"


def test_agent_pre_patch_replay_preserves_legacy_post_loop_pause() -> None:
    wf = ProcessAgentWorkflow()
    phases: list[str] = []
    wait_calls = 0

    async def fake_execute_activity(name: str, arg, **_kwargs):
        if name == "setup_agent_activity":
            return {
                "status": "READY",
                "experiment_dataset_id": "edt-agent-replay",
                "graph_version_id": "gv-1",
                "node_column_mapping": {"node-1": "col-agent-1"},
                "terminal_column_ids": ["col-agent-1"],
                "row_ids": ["row-1"],
            }
        if name == "prepare_agent_row_activity":
            wf.set_run_stopped(True)
            return {
                "status": "READY",
                "graph_execution_id": "ge-row-1",
                "input_payload": {"row_id": "row-1"},
            }
        if name == "persist_experiment_run_state_activity":
            phases.append(arg["phase"])
        return {"status": "COMPLETED"}

    async def fake_execute_child_workflow(_run_fn, _arg, **_kwargs):
        return SimpleNamespace(status="SUCCESS", output_payload={"ok": True})

    async def fake_wait_condition(predicate):
        nonlocal wait_calls
        wait_calls += 1
        assert predicate() is False
        wf.set_run_stopped(False)
        assert predicate() is True

    wf_input = ProcessAgentWorkflowInput(
        experiment_id="exp-agent-replay",
        dataset_id="ds-1",
        experiment_agent_config_id="eac-1",
        max_concurrent_rows=1,
    )

    with (
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.in_workflow",
            return_value=True,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.patched",
            side_effect=lambda patch_id: (
                patch_id != _COMPLETE_CONTROL_NO_LATE_STOP_PATCH
            ),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.info",
            return_value=_workflow_info("agent-replay-wf", "agent-replay-run"),
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            side_effect=fake_execute_activity,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.execute_child_workflow",
            side_effect=fake_execute_child_workflow,
        ),
        mock.patch(
            "tfc.temporal.experiments.workflows.workflow.wait_condition",
            side_effect=fake_wait_condition,
        ),
    ):
        result = asyncio.run(wf.run(wf_input))

    assert wait_calls == 1
    assert phases == ["STOPPED", "RUNNING", "COMPLETED"]
    assert result.status == "COMPLETED"
    assert wf.run_control()["status"] == "COMPLETED"
