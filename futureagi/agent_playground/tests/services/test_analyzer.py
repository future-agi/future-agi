import pytest

from agent_playground.models.choices import GraphVersionStatus, NodeType
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.services.engine.analyzer import GraphAnalyzer
from agent_playground.services.engine.exceptions import GraphValidationError
from agent_playground.utils.graph_validation import (
    can_reference_graph_version,
    nested_references_allowed,
)


def _subgraph_node(graph_version, ref_graph_version, name):
    return Node.no_workspace_objects.create(
        graph_version=graph_version,
        ref_graph_version=ref_graph_version,
        type=NodeType.SUBGRAPH,
        name=name,
        config={},
        position={},
    )


def _atomic_node(graph_version, node_template, name):
    return Node.no_workspace_objects.create(
        graph_version=graph_version,
        node_template=node_template,
        type=NodeType.ATOMIC,
        name=name,
        config={},
        position={},
    )


def _own_active_version(organization, workspace, user, name):
    graph = Graph.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name=name,
        created_by=user,
    )
    return GraphVersion.no_workspace_objects.create(
        graph=graph,
        version_number=1,
        status=GraphVersionStatus.ACTIVE,
        tags=[],
    )


def _template_active_version(name):
    graph = Graph.no_workspace_objects.create(
        organization=None,
        workspace=None,
        name=name,
        is_template=True,
        created_by=None,
    )
    return GraphVersion.no_workspace_objects.create(
        graph=graph,
        version_number=1,
        status=GraphVersionStatus.ACTIVE,
        tags=[],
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

    with pytest.raises(GraphValidationError, match="not found") as exc_info:
        GraphAnalyzer.analyze(graph_version.id)
    message = str(exc_info.value)
    assert str(other_org_active_graph_version.id) not in message
    assert other_org_active_graph_version.graph.name not in message


@pytest.mark.django_db
def test_analyze_refuses_stored_reference_to_sibling_workspace_version(
    graph_version, sibling_workspace_active_graph_version
):
    _subgraph_node(graph_version, sibling_workspace_active_graph_version, "Sibling")

    with pytest.raises(GraphValidationError, match="not found"):
        GraphAnalyzer.analyze(graph_version.id)


@pytest.mark.django_db
def test_owner_without_workspace_is_bound_by_organization_only(
    graph_version_no_ws,
    sibling_workspace_active_graph_version,
    other_org_active_graph_version,
):
    """Same organization, any workspace: allowed. Other organization: refused."""
    _subgraph_node(graph_version_no_ws, sibling_workspace_active_graph_version, "Org")

    topology = GraphAnalyzer.analyze(graph_version_no_ws.id)
    assert len(topology.nodes) == 1

    _subgraph_node(graph_version_no_ws, other_org_active_graph_version, "Other Org")

    with pytest.raises(GraphValidationError, match="not found"):
        GraphAnalyzer.analyze(graph_version_no_ws.id)


@pytest.mark.django_db
def test_analyze_accepts_template_with_content_and_nested_template(
    graph_version, active_template_graph_version, node_template
):
    """A template version with real content, nesting another template, runs."""
    nested_template_version = _template_active_version("Nested Template")
    _atomic_node(nested_template_version, node_template, "Nested Step")
    _atomic_node(active_template_graph_version, node_template, "Template Step")
    _subgraph_node(
        active_template_graph_version, nested_template_version, "Nested Shared"
    )
    _subgraph_node(graph_version, active_template_graph_version, "Shared")

    topology = GraphAnalyzer.analyze(graph_version.id)

    assert len(topology.nodes) == 1
    assert can_reference_graph_version(
        graph_version.graph, active_template_graph_version
    )


@pytest.mark.django_db
def test_analyze_refuses_template_holding_a_private_graph(
    graph_version,
    active_template_graph_version,
    active_referenced_graph_version,
    node_template,
):
    """A template that nests a non-template graph cannot be run by anyone."""
    _atomic_node(active_template_graph_version, node_template, "Template Step")
    _subgraph_node(
        active_template_graph_version,
        active_referenced_graph_version,
        "Private Inside Template",
    )
    _subgraph_node(graph_version, active_template_graph_version, "Shared")

    with pytest.raises(GraphValidationError, match="not found") as exc_info:
        GraphAnalyzer.analyze(graph_version.id)
    assert active_referenced_graph_version.graph.name not in str(exc_info.value)
    assert not can_reference_graph_version(
        graph_version.graph, active_template_graph_version
    )


@pytest.mark.django_db
def test_analyze_checks_each_nested_link_against_its_own_graph(
    organization,
    workspace,
    user,
    graph_version,
    active_referenced_graph_version,
    sibling_workspace_active_graph_version,
):
    """Own graph -> own graph is fine; a deeper link to another workspace is not."""
    inner_version = _own_active_version(organization, workspace, user, "Inner")
    _subgraph_node(active_referenced_graph_version, inner_version, "Inner Link")
    _subgraph_node(graph_version, active_referenced_graph_version, "Own")

    topology = GraphAnalyzer.analyze(graph_version.id)
    assert len(topology.nodes) == 1

    _subgraph_node(inner_version, sibling_workspace_active_graph_version, "Deep")

    with pytest.raises(GraphValidationError, match="not found"):
        GraphAnalyzer.analyze(graph_version.id)


@pytest.mark.django_db
def test_nested_reference_walk_stops_on_cycles(organization, workspace, user):
    """A stored cycle between versions does not loop the walk."""
    first = _own_active_version(organization, workspace, user, "First")
    second = _own_active_version(organization, workspace, user, "Second")
    Node(
        graph_version=first,
        ref_graph_version=second,
        type=NodeType.SUBGRAPH,
        name="To Second",
        config={},
        position={},
    ).save(skip_validation=True)
    Node(
        graph_version=second,
        ref_graph_version=first,
        type=NodeType.SUBGRAPH,
        name="To First",
        config={},
        position={},
    ).save(skip_validation=True)

    assert nested_references_allowed([first.id]) is True


@pytest.mark.django_db
def test_nested_reference_walk_is_depth_bounded(organization, workspace, user):
    """A chain deeper than the bound is treated as not allowed."""
    top = _own_active_version(organization, workspace, user, "Level 0")
    previous = top
    for level in range(1, 4):
        current = _own_active_version(organization, workspace, user, f"Level {level}")
        _subgraph_node(previous, current, f"Link {level}")
        previous = current

    assert nested_references_allowed([top.id], max_depth=3) is True
    assert nested_references_allowed([top.id], max_depth=2) is False
