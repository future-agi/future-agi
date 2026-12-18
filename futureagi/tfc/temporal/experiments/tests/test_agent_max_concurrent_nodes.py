import json
import os
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from temporalio import activity, workflow
from temporalio.client import WorkflowHistory
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from agent_playground.models import Graph, GraphVersion
from agent_playground.models.choices import GraphVersionStatus
from model_hub.models.experiments import ExperimentAgentConfig, ExperimentDatasetTable
from tfc.temporal.agent_playground.types import ExecuteGraphInput
from tfc.temporal.experiments import activities as experiment_activities
from tfc.temporal.experiments import workflows as experiment_workflows
from tfc.temporal.experiments.activities import (
    _setup_agent_sync,
    setup_agent_activity,
)
from tfc.temporal.experiments.types import (
    CheckStatusInput,
    PrepareAgentRowInput,
    ProcessAgentWorkflowInput,
    ProcessAgentWorkflowOutput,
    SetupAgentInput,
)
from tfc.temporal.experiments.workflows import ProcessAgentWorkflow

SETUP: dict[str, Any] = {
    "experiment_id": "exp-1",
    "experiment_agent_config_id": "eac-1",
    "experiment_dataset_id": "",
    "graph_version_id": "gv-1",
    "node_column_mapping": {"node-1": "col-1"},
    "row_ids": ["row-1"],
    "terminal_column_ids": [],
    "status": "READY",
}


@workflow.defn(name="GraphExecutionWorkflow")
class FakeGraphExecutionWorkflow:
    @workflow.run
    async def run(self, input: ExecuteGraphInput) -> dict[str, str]:
        return {
            "graph_execution_id": input.graph_execution_id,
            "status": "SUCCESS",
        }


def _make_fake_activities(setup: dict[str, Any]) -> list[Any]:
    @activity.defn(name="setup_agent_activity")
    async def fake_setup_agent(input: SetupAgentInput) -> dict[str, Any]:
        return setup

    @activity.defn(name="prepare_agent_row_activity")
    async def fake_prepare_agent_row(
        input: PrepareAgentRowInput,
    ) -> dict[str, Any]:
        return {
            "row_id": input.row_id,
            "graph_execution_id": "ge-1",
            "input_payload": {},
            "status": "READY",
        }

    @activity.defn(name="check_column_status_activity")
    async def fake_check_column_status(input: CheckStatusInput) -> None:
        return None

    return [fake_setup_agent, fake_prepare_agent_row, fake_check_column_status]


async def _run(
    setup: dict[str, Any],
) -> tuple[ProcessAgentWorkflowOutput, WorkflowHistory]:
    options: dict[str, Any] = {}
    if path := os.environ.get("TEMPORAL_TEST_SERVER"):
        options["test_server_existing_path"] = path

    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        queue = f"agent-max-concurrency-{uuid.uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[ProcessAgentWorkflow, FakeGraphExecutionWorkflow],
            activities=_make_fake_activities(setup),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                ProcessAgentWorkflow.run,
                ProcessAgentWorkflowInput(
                    experiment_id="exp-1",
                    dataset_id="ds-1",
                    experiment_agent_config_id="eac-1",
                    task_queue=queue,
                ),
                id=f"process-agent-mcn-{uuid.uuid4()}",
                task_queue=queue,
            )
            return await handle.result(), await handle.fetch_history()


def _child_max(history: WorkflowHistory) -> int:
    (event,) = [
        e
        for e in history.events
        if e.HasField("start_child_workflow_execution_initiated_event_attributes")
    ]
    attrs = event.start_child_workflow_execution_initiated_event_attributes
    payload = json.loads(attrs.input.payloads[0].data)
    return int(payload["max_concurrent_nodes"])


@pytest.mark.asyncio
async def test_process_agent_workflow_passes_saved_max_concurrent_nodes() -> None:
    result, history = await _run({**SETUP, "max_concurrent_nodes": 7})

    assert result.status == "COMPLETED"
    assert _child_max(history) == 7


@pytest.mark.asyncio
async def test_process_agent_workflow_without_saved_value_uses_default() -> None:
    result, history = await _run(dict(SETUP))

    assert result.status == "COMPLETED"
    assert _child_max(history) == 10


@pytest.mark.asyncio
async def test_process_agent_workflow_replay_ignores_child_input_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, history = await _run(dict(SETUP))
    assert _child_max(history) == 10

    monkeypatch.setattr(experiment_workflows, "MAX_CONCURRENT_NODES_DEFAULT", 11)
    replayer = Replayer(
        workflows=[ProcessAgentWorkflow, FakeGraphExecutionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    await replayer.replay_workflow(history)


@pytest.mark.asyncio
async def test_setup_agent_activity_forwards_max_concurrent_nodes() -> None:
    def fake_setup_agent_sync(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {**SETUP, "max_concurrent_nodes": 7}

    with patch.object(
        experiment_activities, "_setup_agent_sync", fake_setup_agent_sync
    ):
        out = await ActivityEnvironment().run(
            setup_agent_activity,
            SetupAgentInput(
                experiment_id="exp-1",
                dataset_id="ds-1",
                experiment_agent_config_id="eac-1",
            ),
        )

    assert out.status == "READY"
    assert out.max_concurrent_nodes == 7


@pytest.fixture
def llm_agent_config(
    experiment: Any, organization: Any, workspace: Any, user: Any
) -> ExperimentAgentConfig:
    """Agent config for a graph with no nodes."""
    graph = Graph.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name="Max Concurrency Graph",
        created_by=user,
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph, version_number=1, status=GraphVersionStatus.ACTIVE
    )
    edt = ExperimentDatasetTable.objects.create(
        name="Agent: Max Concurrency", experiment=experiment, status="NotStarted"
    )
    return ExperimentAgentConfig.objects.create(
        experiment_dataset=edt,
        graph=graph,
        graph_version=version,
        name="Agent: Max Concurrency",
        order=0,
    )


@pytest.mark.django_db(transaction=True)
def test_setup_agent_sync_returns_graph_max_concurrent_nodes(
    experiment: Any, llm_agent_config: ExperimentAgentConfig
) -> None:
    g = llm_agent_config.graph_version.graph
    g.max_concurrent_nodes = 7
    g.save()

    result = _setup_agent_sync(
        str(experiment.id),
        str(experiment.snapshot_dataset_id),
        str(llm_agent_config.id),
    )

    assert result["status"] == "READY"
    assert result["max_concurrent_nodes"] == 7
