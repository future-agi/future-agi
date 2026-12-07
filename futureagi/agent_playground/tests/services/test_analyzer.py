import pytest

from agent_playground.models.choices import NodeType
from agent_playground.models.node import Node
from agent_playground.services.engine.analyzer import GraphAnalyzer
from agent_playground.services.engine.exceptions import GraphValidationError


def _subgraph_node(graph_version, ref_graph_version, name):
    return Node.no_workspace_objects.create(
        graph_version=graph_version,
        ref_graph_version=ref_graph_version,
        type=NodeType.SUBGRAPH,
        name=name,
        config={},
        position={},
    )


@pytest.mark.django_db
def test_analyze_refuses_stored_reference_to_other_org_version(
    graph_version,
    active_referenced_graph_version,
    active_template_graph_version,
    other_org_active_graph_version,
):
    _subgraph_node(graph_version, active_referenced_graph_version, "Own")
    _subgraph_node(graph_version, active_template_graph_version, "Shared")

    topology = GraphAnalyzer.analyze(graph_version.id)
    assert len(topology.nodes) == 2

    _subgraph_node(graph_version, other_org_active_graph_version, "Other")

    with pytest.raises(GraphValidationError, match="not found"):
        GraphAnalyzer.analyze(graph_version.id)


@pytest.mark.django_db
def test_analyze_refuses_stored_reference_to_sibling_workspace_version(
    graph_version, sibling_workspace_active_graph_version
):
    _subgraph_node(graph_version, sibling_workspace_active_graph_version, "Sibling")

    with pytest.raises(GraphValidationError, match="not found"):
        GraphAnalyzer.analyze(graph_version.id)
