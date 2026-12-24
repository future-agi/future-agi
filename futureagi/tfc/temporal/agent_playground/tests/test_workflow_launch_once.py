"""A graph node is launched once, however its activity or the database behaves.

GraphExecutionWorkflow re-reads the ready nodes each time a running node
finishes. Two windows made it launch a node it had already launched:

* the node's activity has not started yet, so the database still shows it
  pending (the activity waits for a worker slot);
* the node's activity returned FAILED before it wrote a node row, so the
  database never shows it as anything but pending.

The fake activities below keep exactly that database state, so each window is
hit on every run instead of one run in three.

The tests need no database. They run on Temporal's time-skipping test server,
the one Backend CI provides through TEMPORAL_TEST_SERVER.
"""

import asyncio
import os
import uuid
from collections import Counter
from pathlib import Path

import pytest_asyncio
from temporalio import activity
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from tfc.temporal.agent_playground.types import ExecuteGraphInput
from tfc.temporal.agent_playground.workflows import GraphExecutionWorkflow

TASK_QUEUE = "test-agent-playground-launch-once"

# node -> the nodes it needs
RACE_GRAPH = {"fast": [], "slow_a": [], "slow_b": []}
FAILING_GRAPH = {"bad": [], "after": ["bad"]}
# "skipme" is skipped on the first read, while "keep" runs.
SKIP_GRAPH = {"keep": [], "skipme": []}


@pytest_asyncio.fixture
async def launch_environment():
    options = {}
    path = os.environ.get("TEMPORAL_TEST_SERVER")
    if path:
        options["test_server_existing_path"] = path
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        yield env


def _fake_activities(
    graph,
    executions: Counter,
    skipped: list,
    fail_before_row=(),
    skip_first_read=(),
    stale_second_read=(),
    stale_second_skip=(),
    hold_until_second_read=(),
):
    """Activities over an in-memory "database" where a node is ready until it is done.

    A launched node is not marked as started anywhere, as when its activity is
    still waiting for a worker, so it stays ready until it finishes. A node in
    `fail_before_row` returns FAILED without ever being recorded as done. A node
    in `hold_until_second_read` stays running until the second readiness read.

    The first readiness read reports `skip_first_read` as nodes to skip. The
    second read is stale: it still offers `stale_second_read` as ready and
    `stale_second_skip` as nodes to skip, as a read served before the status
    write of the skip is visible.
    """
    node_ids = list(graph)
    done: set[str] = set()
    reads = 0
    second_read = asyncio.Event()

    def not_settled(node_id):
        return node_id not in done and node_id not in skipped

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
        nonlocal reads
        reads += 1
        if reads >= 2:
            second_read.set()
        waiting = [n for n in node_ids if not_settled(n)]
        skip = []
        if reads == 1:
            skip = [(n, "upstream failed") for n in skip_first_read]
            waiting = [n for n in waiting if n not in skip_first_read]
        if reads == 2:
            skip = [(n, "upstream failed") for n in stale_second_skip]
        ready = [n for n in waiting if all(d in done for d in graph[n])]
        if reads == 2:
            ready += [n for n in stale_second_read if n not in ready]
        return {
            "status": "SUCCESS",
            "ready_node_ids": ready,
            "skip_nodes": skip,
            "pending_node_ids": [n for n in waiting if n not in ready],
        }

    @activity.defn(name="mark_node_skipped_activity")
    async def mark_skipped(input) -> dict:
        skipped.append(input["node_id"])
        return {"status": "SUCCESS"}

    @activity.defn(name="execute_node_activity")
    async def execute_node(input) -> dict:
        node_id = input["node_id"]
        executions[node_id] += 1
        if node_id in hold_until_second_read:
            await asyncio.wait_for(second_read.wait(), timeout=30)
        if node_id in fail_before_row:
            return {"status": "FAILED", "node_id": node_id}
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


async def run_graph(env, graph, **fakes):
    executions: Counter = Counter()
    skipped: list = []
    async with Worker(
        env.client,
        task_queue=TASK_QUEUE,
        workflows=[GraphExecutionWorkflow],
        activities=_fake_activities(graph, executions, skipped, **fakes),
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        handle = await env.client.start_workflow(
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
        result = await handle.result()
    return result, executions, skipped, handle


async def test_node_still_pending_when_a_neighbour_finishes_is_not_launched_again(
    launch_environment,
):
    result, executions, _skipped, _handle = await run_graph(
        launch_environment, RACE_GRAPH, hold_until_second_read=("slow_a", "slow_b")
    )

    assert result.status == "SUCCESS", result.error
    assert executions == Counter({"fast": 1, "slow_a": 1, "slow_b": 1})


async def test_node_whose_activity_fails_before_writing_a_row_is_launched_once(
    launch_environment,
):
    result, executions, skipped, _handle = await run_graph(
        launch_environment, FAILING_GRAPH, fail_before_row={"bad"}
    )

    # It has no row, so the database still shows it ready; it is not run again.
    assert executions == Counter({"bad": 1})
    # Its downstream node never becomes ready and is skipped, so the run fails.
    assert skipped == ["after"]
    assert result.status == "FAILED"


async def test_a_skipped_node_is_not_launched_when_a_stale_read_offers_it(
    launch_environment,
):
    result, executions, skipped, _handle = await run_graph(
        launch_environment,
        SKIP_GRAPH,
        skip_first_read=("skipme",),
        stale_second_read=("skipme",),
    )

    # The second read still offers the node it skipped; it is not run.
    assert skipped == ["skipme"]
    assert executions == Counter({"keep": 1})
    assert result.status == "FAILED"


async def test_a_skipped_node_offered_again_to_skip_is_marked_once(
    launch_environment,
):
    result, executions, skipped, _handle = await run_graph(
        launch_environment,
        SKIP_GRAPH,
        skip_first_read=("skipme",),
        stale_second_skip=("skipme",),
    )

    # The stale second read lists the node to skip again; it is marked once and
    # the sibling still runs to the end.
    assert skipped == ["skipme"]
    assert executions == Counter({"keep": 1})
    assert result.status == "FAILED"


async def test_replays_a_history_recorded_before_the_launch_once_change():
    """Recorded on dev with a node launched twice, before the patch existed."""
    fixture = Path(__file__).parent / "fixtures" / "graph-duplicate-launch-dev.json"
    history = WorkflowHistory.from_json("recorded-on-dev", fixture.read_text())

    await Replayer(
        workflows=[GraphExecutionWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)
