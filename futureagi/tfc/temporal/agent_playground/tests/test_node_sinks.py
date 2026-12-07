"""Node activity sink calls: sinks come from the workflow input only and carry
the run id."""

import pytest

from agent_playground.models import GraphExecution, NodeExecution
from agent_playground.models.choices import GraphExecutionStatus, NodeExecutionStatus
from agent_playground.services.engine import GraphAnalyzer
from agent_playground.services.engine.output_sink import get_sink
from tfc.temporal.agent_playground.activities import (
    _execute_node_sync,
    _finalize_module_execution_sync,
    _inject_inputs_sync,
    _mark_node_skipped_sync,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

WORKFLOW_SINKS = [{"name": "mock_sink", "config": {"from": "workflow"}}]


def _execution(version) -> GraphExecution:
    return GraphExecution.no_workspace_objects.create(
        graph_version=version, status=GraphExecutionStatus.RUNNING
    )


@pytest.mark.parametrize(
    ("template_name", "expected_status"),
    [("test_template", "SUCCESS"), ("fail_template", "FAILED")],
)
def test_node_config_output_sinks_are_not_called(
    graph_builder, template_name, expected_status
):
    graph_builder.add_node(
        "A",
        template_name=template_name,
        inputs=["user_input"],
        outputs=["response"],
        config={"_output_sinks": [{"name": "mock_sink", "config": {"from": "node"}}]},
    )
    version = graph_builder.build()
    node_id = str(version.nodes.get(name="A").id)
    execution = _execution(version)
    topology_data = GraphAnalyzer.analyze(version.id).to_dict()
    _inject_inputs_sync(
        str(execution.id), str(version.id), {"user_input": "hello"}, topology_data
    )

    result = _execute_node_sync(
        str(execution.id),
        str(version.id),
        node_id,
        output_sink_configs=WORKFLOW_SINKS,
        topology_data=topology_data,
    )

    assert result["status"] == expected_status
    calls = get_sink("mock_sink").calls
    assert [c.config for c in calls] == [{"from": "workflow"}]
    assert calls[0].status == expected_status
    assert calls[0].graph_execution_id == execution.id
    assert calls[0].metadata["graph_execution_id"] == str(execution.id)


def test_skipped_node_sink_carries_run_id(graph_builder):
    graph_builder.add_node("A", inputs=["user_input"], outputs=["response"])
    version = graph_builder.build()
    execution = _execution(version)

    _mark_node_skipped_sync(
        str(execution.id),
        str(version.nodes.get(name="A").id),
        "upstream failed",
        output_sink_configs=WORKFLOW_SINKS,
    )

    calls = get_sink("mock_sink").calls
    assert len(calls) == 1
    assert calls[0].status == "SKIPPED"
    assert calls[0].graph_execution_id == execution.id
    assert calls[0].metadata == {
        "graph_execution_id": str(execution.id),
        "error": "upstream failed",
    }


@pytest.mark.parametrize(
    ("child_status", "has_node_execution", "expected_status"),
    [
        ("FAILED", True, "FAILED"),
        ("SUCCESS", True, "SUCCESS"),
        ("SUCCESS", False, "FAILED"),  # error path
    ],
)
def test_module_finalize_sink_carries_parent_run_id(
    organization,
    workspace,
    user,
    child_status,
    has_node_execution,
    expected_status,
):
    from tfc.temporal.agent_playground.tests.conftest import GraphBuilder

    child_builder = GraphBuilder(organization, workspace, user).set_name("Child")
    child_builder.add_node("X", inputs=["input1"], outputs=["output1"])
    child_version = child_builder.build()
    parent_builder = GraphBuilder(organization, workspace, user).set_name("Parent")
    parent_builder.add_module_node("M", ref_graph_version=child_version)
    parent_version = parent_builder.build()
    module_node = parent_version.nodes.get(name="M")
    parent = _execution(parent_version)
    child = _execution(child_version)
    if has_node_execution:
        NodeExecution.no_workspace_objects.create(
            graph_execution=parent,
            node=module_node,
            status=NodeExecutionStatus.RUNNING,
        )

    _finalize_module_execution_sync(
        str(parent.id),
        str(parent_version.id),
        str(child.id),
        str(child_version.id),
        str(module_node.id),
        child_status,
        topology_data=GraphAnalyzer.analyze(parent_version.id).to_dict(),
        output_sink_configs=WORKFLOW_SINKS,
    )

    calls = get_sink("mock_sink").calls
    assert len(calls) == 1
    assert calls[0].status == expected_status
    assert calls[0].graph_execution_id == parent.id
    assert calls[0].metadata["graph_execution_id"] == str(parent.id)
