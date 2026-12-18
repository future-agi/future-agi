"""Temporal replay tests for the conditional branch-not-taken skip patch.

Replay proves command compatibility only; outcome parity is proven by the
readiness tests and the unmodified ``test_e2e_workflow.py``.
"""

import asyncio
import uuid
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from agent_playground.services.engine.branching import BRANCH_NOT_TAKEN_REASON
from tfc.temporal.agent_playground.types import (
    AnalyzeGraphInput,
    CollectOutputsInput,
    ExecuteGraphInput,
    ExecuteGraphOutput,
    ExecuteNodeInput,
    FinalizeGraphExecutionInput,
    GetReadyNodesInput,
    InjectInputsInput,
    MarkNodeSkippedInput,
)
from tfc.temporal.agent_playground.workflows import (
    BRANCH_SKIP_PATCH,
    GraphExecutionWorkflow,
)

TASK_QUEUE = "test-branch-skip-replay"


class FakeActivities:
    """Scripted stand-ins for the 7 activities GraphExecutionWorkflow invokes."""

    def __init__(self, script: dict[str, Any], *, legacy: bool = False):
        self.node_ids: list[str] = list(script["node_ids"])
        self.ready_steps: list[dict[str, Any]] = [
            dict(step) for step in script["ready_steps"]
        ]
        self.fail_node_ids: set[str] = set(script.get("fail_node_ids", ()))
        self.legacy = legacy
        self._step_index = 0
        self.finalized: list[FinalizeGraphExecutionInput] = []

    @activity.defn(name="analyze_graph_activity")
    async def analyze_graph(self, input: AnalyzeGraphInput) -> dict[str, Any]:
        return {
            "graph_version_id": input.graph_version_id,
            "node_ids": list(self.node_ids),
            "start_node_ids": [],
            "end_node_ids": [],
            "topological_order": list(self.node_ids),
            "module_node_ids": [],
            "status": "SUCCESS",
            "topology_data": {},
        }

    @activity.defn(name="inject_inputs_activity")
    async def inject_inputs(self, input: InjectInputsInput) -> dict[str, Any]:
        return {
            "graph_execution_id": input.graph_execution_id,
            "all_valid": True,
            "injected_count": 0,
            "status": "SUCCESS",
        }

    @activity.defn(name="get_ready_nodes_activity")
    async def get_ready_nodes(self, _input: GetReadyNodesInput) -> dict[str, Any]:
        if self._step_index < len(self.ready_steps):
            step = dict(self.ready_steps[self._step_index])
            self._step_index += 1
        else:
            step = {
                "ready_node_ids": [],
                "skip_nodes": [],
                "pending_node_ids": [],
                "branch_skip_node_ids": [],
            }
        result: dict[str, Any] = {
            "ready_node_ids": step["ready_node_ids"],
            "skip_nodes": step["skip_nodes"],
            "pending_node_ids": step["pending_node_ids"],
            "status": "SUCCESS",
        }
        if not self.legacy:
            result["branch_skip_node_ids"] = step.get("branch_skip_node_ids", [])
        return result

    @activity.defn(name="execute_node_activity")
    async def execute_node(self, input: ExecuteNodeInput) -> dict[str, Any]:
        if input.node_id in self.fail_node_ids:
            return {
                "node_id": input.node_id,
                "status": "FAILED",
                "outputs": {},
                "error": "Intentional test failure",
            }
        return {
            "node_id": input.node_id,
            "status": "SUCCESS",
            "outputs": {},
        }

    @activity.defn(name="mark_node_skipped_activity")
    async def mark_node_skipped(self, input: MarkNodeSkippedInput) -> dict[str, Any]:
        return {
            "node_id": input.node_id,
            "status": "SUCCESS",
        }

    @activity.defn(name="collect_outputs_activity")
    async def collect_outputs(self, input: CollectOutputsInput) -> dict[str, Any]:
        return {
            "graph_execution_id": input.graph_execution_id,
            "output_payload": {},
            "status": "SUCCESS",
        }

    @activity.defn(name="finalize_graph_execution_activity")
    async def finalize_graph_execution(
        self, input: FinalizeGraphExecutionInput
    ) -> dict[str, Any]:
        self.finalized.append(input)
        return {
            "graph_execution_id": input.graph_execution_id,
            "status": "SUCCESS",
        }

    def all(self):
        return [
            self.analyze_graph,
            self.inject_inputs,
            self.get_ready_nodes,
            self.execute_node,
            self.mark_node_skipped,
            self.collect_outputs,
            self.finalize_graph_execution,
        ]


def _branch_script() -> dict[str, Any]:
    return {
        "node_ids": ["cond", "a", "b"],
        "ready_steps": [
            {
                "ready_node_ids": ["cond"],
                "skip_nodes": [],
                "pending_node_ids": ["a", "b"],
                "branch_skip_node_ids": [],
            },
            {
                "ready_node_ids": ["a"],
                "skip_nodes": [["b", BRANCH_NOT_TAKEN_REASON]],
                "pending_node_ids": [],
                "branch_skip_node_ids": ["b"],
            },
            {
                "ready_node_ids": [],
                "skip_nodes": [],
                "pending_node_ids": [],
                "branch_skip_node_ids": [],
            },
        ],
    }


def _failure_script() -> dict[str, Any]:
    return {
        "node_ids": ["a", "b"],
        "fail_node_ids": ["a"],
        "ready_steps": [
            {
                "ready_node_ids": ["a"],
                "skip_nodes": [],
                "pending_node_ids": ["b"],
                "branch_skip_node_ids": [],
            },
            {
                "ready_node_ids": [],
                "skip_nodes": [
                    [
                        "b",
                        "Upstream node a is failed, port 'x' has no default value",
                    ]
                ],
                "pending_node_ids": [],
                "branch_skip_node_ids": [],
            },
            {
                "ready_node_ids": [],
                "skip_nodes": [],
                "pending_node_ids": [],
                "branch_skip_node_ids": [],
            },
        ],
    }


@workflow.defn(name="GraphExecutionWorkflow")
class _PreBranchSkipWorkflow(GraphExecutionWorkflow):
    """Stand-in for pre-change workflow code where every skip fails the run."""

    @workflow.run
    async def run(self, input: ExecuteGraphInput) -> ExecuteGraphOutput:
        return await super().run(input)

    def _skip_fails_run(self, node_id: str, branch_skip_ids: set[str]) -> bool:
        return True


@workflow.defn(name="GraphExecutionWorkflow")
class _PatchedButFailingWorkflow(GraphExecutionWorkflow):
    """Calls patched() like the new workflow but still fails on skip."""

    @workflow.run
    async def run(self, input: ExecuteGraphInput) -> ExecuteGraphOutput:
        return await super().run(input)

    def _skip_fails_run(self, node_id: str, branch_skip_ids: set[str]) -> bool:
        if node_id in branch_skip_ids:
            workflow.patched(BRANCH_SKIP_PATCH)
        return True


def _replay(history, workflow_class=GraphExecutionWorkflow):
    return Replayer(
        workflows=[workflow_class],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history, raise_on_replay_failure=False)


def _patch_markers(history, patch_id: bytes) -> list:
    return [
        e
        for e in history.events
        if e.HasField("marker_recorded_event_attributes")
        and any(
            patch_id in payload.data
            for detail in e.marker_recorded_event_attributes.details.values()
            for payload in detail.payloads
        )
    ]


def _scheduled_activities(history) -> list[str]:
    return [
        e.activity_task_scheduled_event_attributes.activity_type.name
        for e in history.events
        if e.HasField("activity_task_scheduled_event_attributes")
    ]


async def _run(
    acts: FakeActivities,
    options: dict[str, Any],
    *,
    workflow_class=GraphExecutionWorkflow,
):
    workflow_id = f"graph-execution-{uuid.uuid4()}"
    workflow_input = ExecuteGraphInput(
        graph_execution_id=str(uuid.uuid4()),
        graph_version_id=str(uuid.uuid4()),
        input_payload={},
        task_queue=TASK_QUEUE,
    )
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[workflow_class],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                workflow_class.run,
                workflow_input,
                id=workflow_id,
                task_queue=TASK_QUEUE,
            )
            result = await asyncio.wait_for(handle.result(), timeout=60)
        history = await handle.fetch_history()
        return result, history


@pytest.mark.asyncio
async def test_branch_skip_succeeds_and_records_marker(temporal_test_server_options):
    acts = FakeActivities(_branch_script())
    result, history = await _run(acts, temporal_test_server_options)

    assert result.status == "SUCCESS"
    assert [f.status for f in acts.finalized] == ["SUCCESS"]
    assert len(_patch_markers(history, BRANCH_SKIP_PATCH.encode())) == 1
    assert (await _replay(history)).replay_failure is None


@pytest.mark.asyncio
async def test_legacy_result_without_field_fails(temporal_test_server_options):
    acts = FakeActivities(_branch_script(), legacy=True)
    result, history = await _run(acts, temporal_test_server_options)

    assert result.status == "FAILED"
    assert _patch_markers(history, BRANCH_SKIP_PATCH.encode()) == []
    assert (await _replay(history)).replay_failure is None


@pytest.mark.asyncio
async def test_pre_change_workflow_history_replays(temporal_test_server_options):
    acts = FakeActivities(_branch_script())
    result, history = await _run(
        acts, temporal_test_server_options, workflow_class=_PreBranchSkipWorkflow
    )

    assert result.status == "FAILED"
    assert _patch_markers(history, BRANCH_SKIP_PATCH.encode()) == []
    assert (await _replay(history)).replay_failure is None


@pytest.mark.asyncio
async def test_existing_failure_unchanged(temporal_test_server_options):
    old_acts = FakeActivities(_failure_script())
    old_result, old_history = await _run(
        old_acts, temporal_test_server_options, workflow_class=_PreBranchSkipWorkflow
    )

    new_acts = FakeActivities(_failure_script())
    new_result, new_history = await _run(new_acts, temporal_test_server_options)

    assert old_result.status == "FAILED"
    assert new_result.status == "FAILED"
    assert _patch_markers(old_history, BRANCH_SKIP_PATCH.encode()) == []
    assert _patch_markers(new_history, BRANCH_SKIP_PATCH.encode()) == []
    assert _scheduled_activities(old_history) == _scheduled_activities(new_history)
    assert (await _replay(new_history)).replay_failure is None


@pytest.mark.asyncio
async def test_finalize_input_change_replays(temporal_test_server_options):
    acts = FakeActivities(_branch_script())
    result, history = await _run(acts, temporal_test_server_options)
    assert result.status == "SUCCESS"

    replay_result = await _replay(history, workflow_class=_PatchedButFailingWorkflow)
    assert replay_result.replay_failure is None


@pytest.mark.asyncio
async def test_rollback_replay_characterized(temporal_test_server_options):
    acts = FakeActivities(_branch_script())
    result, history = await _run(acts, temporal_test_server_options)
    assert result.status == "SUCCESS"

    # Replaying a history containing the patch marker on pre-change workflow code
    # that never calls workflow.patched() fails with a nondeterminism error.
    replay_result = await _replay(history, workflow_class=_PreBranchSkipWorkflow)
    assert replay_result.replay_failure is not None
