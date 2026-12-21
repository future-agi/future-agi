"""The node activity is safe to run twice, and a failure before its row leaves a row.

Temporal runs an activity again after a worker crash or a timeout, and a graph
run can reach a node it has already run. The activity must not call the node's
runner a second time once the node has finished (a second model call or HTTP
request is paid or has side effects), and when it fails before the runner is
reached it must leave the node FAILED, not PENDING.
"""

import uuid
from typing import Any
from unittest.mock import patch

import pytest
from django.db import DatabaseError

from agent_playground.models import GraphExecution, NodeExecution
from agent_playground.models.choices import GraphExecutionStatus, NodeExecutionStatus
from agent_playground.services.engine import GraphAnalyzer
from agent_playground.services.engine.node_runner import BaseNodeRunner, register_runner
from agent_playground.services.engine.output_sink import get_sink
from tfc.temporal.agent_playground.activities import (
    _execute_node_sync,
    _get_ready_nodes_sync,
    _inject_inputs_sync,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

SINKS = [{"name": "mock_sink", "config": {}}]


class CountingRunner(BaseNodeRunner):
    """Echoes the inputs, or raises, and counts how often it is called."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls = 0

    def run(
        self,
        config: dict[str, Any],
        inputs: dict[str, Any],
        execution_context: dict[str, Any],
    ) -> dict[str, Any]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("counted failure")
        return {out: inputs[inp] for inp, out in config["output_map"].items()}


def _started_run(graph_builder, template_name="test_template", config=None):
    """A one- or two-node run with its inputs injected: A, and B after A."""
    a = graph_builder.add_node(
        "A",
        template_name=template_name,
        inputs=["user_input"],
        outputs=["response"],
        config=config,
    )
    b = graph_builder.add_node(
        "B", template_name=template_name, inputs=["text"], outputs=["result"]
    )
    graph_builder.add_edge(a, "response", b, "text")
    version = graph_builder.build()
    execution = GraphExecution.no_workspace_objects.create(
        graph_version=version, status=GraphExecutionStatus.RUNNING
    )
    topology_data = GraphAnalyzer.analyze(version.id).to_dict()
    _inject_inputs_sync(
        str(execution.id), str(version.id), {"user_input": "hello"}, topology_data
    )
    return version, execution, topology_data


def _node_execution(execution, version, name):
    return NodeExecution.no_workspace_objects.get(
        graph_execution=execution, node=version.nodes.get(name=name)
    )


@pytest.mark.parametrize(
    ("fail", "expected_status"), [(False, "SUCCESS"), (True, "FAILED")]
)
def test_a_finished_node_is_not_run_again(graph_builder, fail, expected_status):
    runner = CountingRunner(fail=fail)
    register_runner("counting_template", runner)
    version, execution, topology_data = _started_run(graph_builder, "counting_template")
    node_id = str(version.nodes.get(name="A").id)

    def run_activity():
        return _execute_node_sync(
            str(execution.id),
            str(version.id),
            node_id,
            output_sink_configs=SINKS,
            topology_data=topology_data,
        )

    first = run_activity()
    second = run_activity()

    assert first["status"] == second["status"] == expected_status
    assert runner.calls == 1
    # The sinks heard of the node once, not once per attempt.
    assert len(get_sink("mock_sink").calls) == 1
    assert _node_execution(execution, version, "A").status == expected_status.lower()


def test_a_failure_before_the_runner_leaves_the_start_node_failed(graph_builder):
    version, execution, topology_data = _started_run(graph_builder)
    node_a = _node_execution(execution, version, "A")
    assert node_a.status == NodeExecutionStatus.PENDING

    result = _execute_node_sync(
        str(execution.id),
        str(uuid.uuid4()),  # no such graph version: fails before the row is touched
        str(version.nodes.get(name="A").id),
        topology_data=topology_data,
    )

    assert result["status"] == "FAILED"
    node_a.refresh_from_db()
    assert node_a.status == NodeExecutionStatus.FAILED
    assert node_a.error_message == result["error"]
    # The node after it is skipped for the failed upstream, not left to a deadlock.
    ready = _get_ready_nodes_sync(str(execution.id), str(version.id), topology_data)
    assert ready["ready_node_ids"] == []
    assert [node for node, _reason in ready["skip_nodes"]] == [
        str(version.nodes.get(name="B").id)
    ]
    assert "Deadlock" not in ready["skip_nodes"][0][1]


def test_a_failure_before_the_runner_writes_a_failed_row_for_a_node_without_one(
    graph_builder,
):
    version, execution, topology_data = _started_run(graph_builder)
    assert not NodeExecution.no_workspace_objects.filter(
        graph_execution=execution, node=version.nodes.get(name="B")
    ).exists()

    result = _execute_node_sync(
        str(execution.id),
        str(uuid.uuid4()),
        str(version.nodes.get(name="B").id),
        topology_data=topology_data,
    )

    assert result["status"] == "FAILED"
    node_b = _node_execution(execution, version, "B")
    assert node_b.status == NodeExecutionStatus.FAILED
    assert node_b.error_message == result["error"]


def _recorder_write_raises(error):
    """Make the failed-row write of the early-failure path raise `error`."""
    return patch.object(
        type(NodeExecution.no_workspace_objects),
        "update_or_create",
        side_effect=error,
    )


@pytest.mark.parametrize("error", [DatabaseError("db down"), ValueError("bad id")])
def test_a_database_or_id_error_while_recording_the_failure_still_returns_failed(
    graph_builder, error
):
    version, execution, topology_data = _started_run(graph_builder)

    with _recorder_write_raises(error):
        result = _execute_node_sync(
            str(execution.id),
            str(uuid.uuid4()),
            str(version.nodes.get(name="B").id),
            topology_data=topology_data,
        )

    assert result["status"] == "FAILED"


@pytest.mark.parametrize(
    "error", [RuntimeError("write broke"), TypeError("write broke")]
)
def test_any_other_error_while_recording_the_failure_fails_the_activity(
    graph_builder, error
):
    version, execution, topology_data = _started_run(graph_builder)

    # The node had no row and was never run, so Temporal's retry starts clean;
    # returning FAILED would hide a bug in the recorder as an ordinary node failure.
    with _recorder_write_raises(error), pytest.raises(type(error), match="write broke"):
        _execute_node_sync(
            str(execution.id),
            str(uuid.uuid4()),
            str(version.nodes.get(name="B").id),
            topology_data=topology_data,
        )
