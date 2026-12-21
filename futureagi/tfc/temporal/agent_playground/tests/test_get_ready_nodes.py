"""get_ready_nodes activity: which skips are reported as branch-not-taken."""

import pytest

from agent_playground.models import ExecutionData, GraphExecution, NodeExecution
from agent_playground.models.choices import (
    GraphExecutionStatus,
    NodeExecutionStatus,
    PortDirection,
)
from agent_playground.services.engine import GraphAnalyzer
from agent_playground.services.engine.branching import BRANCH_NOT_TAKEN_REASON
from agent_playground.templates.conditional import CONDITIONAL_TEMPLATE_NAME
from tfc.temporal.agent_playground.activities import _get_ready_nodes_sync

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def test_branch_skip_ids_list_only_branch_skips(graph_builder):
    cond = graph_builder.add_node(
        "Cond",
        template_name=CONDITIONAL_TEMPLATE_NAME,
        inputs=[],
        outputs=["if", "else"],
    )
    node_a = graph_builder.add_node("A", inputs=["Cond.if"], outputs=["out"])
    node_b = graph_builder.add_node("B", inputs=["Cond.else"], outputs=["out"])
    failed = graph_builder.add_node("E", inputs=[], outputs=["out"])
    node_d = graph_builder.add_node("D", inputs=["E.out"], outputs=["out"])
    graph_builder.add_edge(cond, "if", node_a, "Cond.if")
    graph_builder.add_edge(cond, "else", node_b, "Cond.else")
    graph_builder.add_edge(failed, "out", node_d, "E.out")
    version = graph_builder.build()
    nodes = {n.name: n for n in version.nodes.all()}

    execution = GraphExecution.no_workspace_objects.create(
        graph_version=version, status=GraphExecutionStatus.RUNNING
    )
    cond_exec = NodeExecution.no_workspace_objects.create(
        graph_execution=execution,
        node=nodes["Cond"],
        status=NodeExecutionStatus.SUCCESS,
    )
    ExecutionData.no_workspace_objects.create(
        node_execution=cond_exec,
        node=nodes["Cond"],
        port=nodes["Cond"].ports.get(direction=PortDirection.OUTPUT, display_name="if"),
        payload={},
    )
    NodeExecution.no_workspace_objects.create(
        graph_execution=execution,
        node=nodes["E"],
        status=NodeExecutionStatus.FAILED,
    )
    topology_data = GraphAnalyzer.analyze(version.id).to_dict()

    result = _get_ready_nodes_sync(str(execution.id), str(version.id), topology_data)

    assert result["status"] == "SUCCESS"
    assert result["ready_node_ids"] == [str(nodes["A"].id)]
    skips = dict(result["skip_nodes"])
    assert skips[str(nodes["B"].id)] == BRANCH_NOT_TAKEN_REASON
    assert skips[str(nodes["D"].id)] != BRANCH_NOT_TAKEN_REASON
    assert result["branch_skip_node_ids"] == [str(nodes["B"].id)]
