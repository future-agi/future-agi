"""A node is launched once, even when it has not started when readiness is re-read.

GraphExecutionWorkflow re-reads the ready nodes each time a running node
finishes. A node it launched earlier stays "pending" in the database until its
activity starts, which can be after that re-read (the activity waits for a worker
slot). These tests stand in fake activities that keep exactly that state, so the
race happens on every run instead of one run in three.

IMPORTANT: run with -p no:xdist, like test_e2e_workflow.py.
"""

import asyncio
import uuid
from collections import Counter

import pytest
from temporalio import activity
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.agent_playground.types import ExecuteGraphInput
from tfc.temporal.agent_playground.workflows import GraphExecutionWorkflow

pytestmark = [pytest.mark.e2e, pytest.mark.xdist_group("temporal_e2e")]

TASK_QUEUE = "test-agent-playground-launch-once"

# Seconds each fake node takes: one finishes fast, the others stay running while
# the workflow re-reads readiness.
NODE_SECONDS = {"fast": 0.05, "slow_a": 0.6, "slow_b": 0.6}


def _fake_activities(executions: Counter):
    """Activities over an in-memory "database" where a node is not ready once done.

    A launched node is not marked as started anywhere, as when its activity is
    still waiting for a worker, so it stays ready until it finishes.
    """
    node_ids = list(NODE_SECONDS)
    done: set[str] = set()

    @activity.defn(name="analyze_graph_activity")
    async def analyze(_input) -> dict:
        return {
            "status": "SUCCESS",
            "node_ids": node_ids,
            "module_node_ids": [],
            "topology_data": {},
        }

    @activity.defn(name="inject_inputs_activity")
    async def inject(_input) -> dict:
        return {"status": "SUCCESS"}

    @activity.defn(name="get_ready_nodes_activity")
    async def get_ready(_input) -> dict:
        return {
            "status": "SUCCESS",
            "ready_node_ids": [n for n in node_ids if n not in done],
            "skip_nodes": [],
            "pending_node_ids": [],
        }

    @activity.defn(name="mark_node_skipped_activity")
    async def mark_skipped(_input) -> dict:
        return {"status": "SUCCESS"}

    @activity.defn(name="execute_node_activity")
    async def execute_node(input) -> dict:
        node_id = input["node_id"]
        executions[node_id] += 1
        await asyncio.sleep(NODE_SECONDS[node_id])
        done.add(node_id)
        return {"status": "SUCCESS", "node_id": node_id}

    @activity.defn(name="collect_outputs_activity")
    async def collect(_input) -> dict:
        return {"status": "SUCCESS", "output_payload": {}}

    @activity.defn(name="finalize_graph_execution_activity")
    async def finalize(_input) -> dict:
        return {"status": "SUCCESS"}

    return [
        analyze,
        inject,
        get_ready,
        mark_skipped,
        execute_node,
        collect,
        finalize,
    ]


async def test_node_still_pending_when_a_neighbour_finishes_is_not_launched_again(
    workflow_environment,
):
    executions: Counter = Counter()

    async with Worker(
        workflow_environment.client,
        task_queue=TASK_QUEUE,
        workflows=[GraphExecutionWorkflow],
        activities=_fake_activities(executions),
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await workflow_environment.client.execute_workflow(
            GraphExecutionWorkflow.run,
            ExecuteGraphInput(
                graph_execution_id=str(uuid.uuid4()),
                graph_version_id=str(uuid.uuid4()),
                input_payload={},
                max_concurrent_nodes=2,
                task_queue=TASK_QUEUE,
            ),
            id=f"graph-execution-{uuid.uuid4()}",
            task_queue=TASK_QUEUE,
        )

    assert result.status == "SUCCESS", result.error
    assert executions == Counter({"fast": 1, "slow_a": 1, "slow_b": 1})
