"""Tests for agent_playground.utils.graph — get_exposed_ports_for_versions."""

import pytest

from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
    PortMode,
)
from agent_playground.models.edge import Edge
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.node_template import NodeTemplate
from agent_playground.models.port import Port
from agent_playground.utils.graph import (
    get_exposed_ports_for_versions,
    get_versions_with_allowed_links,
)


@pytest.fixture
def dynamic_template(db):
    """Dynamic template for graph util tests needing arbitrary port keys."""
    return NodeTemplate.no_workspace_objects.create(
        name="graph_utils_test_template",
        display_name="Graph Utils Test Template",
        description="Template for graph utils tests",
        categories=["testing"],
        input_definition=[],
        output_definition=[],
        input_mode=PortMode.DYNAMIC,
        output_mode=PortMode.DYNAMIC,
        config_schema={},
    )


@pytest.mark.unit
class TestGetExposedPortsForVersions:
    """Tests for get_exposed_ports_for_versions utility."""

    def test_empty_version_ids(self):
        """Returns empty dict for empty input."""
        assert get_exposed_ports_for_versions([]) == {}

    def test_returns_unconnected_ports(self, db, graph, dynamic_template):
        """Returns unconnected input and output ports."""
        version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=20, status=GraphVersionStatus.DRAFT
        )
        node = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="Solo Node",
            config={},
        )
        Port.no_workspace_objects.create(
            node=node,
            key="custom",
            display_name="Input 1",
            direction=PortDirection.INPUT,
        )
        Port.no_workspace_objects.create(
            node=node,
            key="custom",
            display_name="Output 1",
            direction=PortDirection.OUTPUT,
        )
        result = get_exposed_ports_for_versions([version.id])
        ports = result[version.id]
        assert len(ports) == 2
        names = {p["display_name"] for p in ports}
        assert names == {"Input 1", "Output 1"}

    def test_connected_ports_excluded(self, db, graph, dynamic_template):
        """Connected ports are not returned as exposed."""
        version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=21, status=GraphVersionStatus.DRAFT
        )
        node_a = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="A",
            config={},
        )
        node_b = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="B",
            config={},
        )
        out_a = Port.no_workspace_objects.create(
            node=node_a,
            key="custom",
            display_name="Out A",
            direction=PortDirection.OUTPUT,
        )
        in_b = Port.no_workspace_objects.create(
            node=node_b,
            key="custom",
            display_name="In B",
            direction=PortDirection.INPUT,
        )
        # Unconnected ports that should appear
        Port.no_workspace_objects.create(
            node=node_a,
            key="custom",
            display_name="In A",
            direction=PortDirection.INPUT,
        )
        Port.no_workspace_objects.create(
            node=node_b,
            key="custom",
            display_name="Out B",
            direction=PortDirection.OUTPUT,
        )
        # Connect out_a -> in_b
        NodeConnection.no_workspace_objects.create(
            graph_version=version, source_node=node_a, target_node=node_b
        )
        Edge.no_workspace_objects.create(
            graph_version=version,
            source_port=out_a,
            target_port=in_b,
        )
        result = get_exposed_ports_for_versions([version.id])
        ports = result[version.id]
        names = {p["display_name"] for p in ports}
        # Only unconnected ports should appear
        assert "In A" in names
        assert "Out B" in names
        assert "Out A" not in names
        assert "In B" not in names

    def test_deduplicates_by_display_name(self, db, graph, dynamic_template):
        """Ports with the same display_name are deduplicated."""
        version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=22, status=GraphVersionStatus.DRAFT
        )
        node_a = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="LLM 1",
            config={},
        )
        node_b = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="LLM 2",
            config={},
        )
        Port.no_workspace_objects.create(
            node=node_a,
            key="custom",
            display_name="response",
            direction=PortDirection.OUTPUT,
        )
        Port.no_workspace_objects.create(
            node=node_b,
            key="custom",
            display_name="response",  # Same display_name
            direction=PortDirection.OUTPUT,
        )
        result = get_exposed_ports_for_versions([version.id])
        ports = result[version.id]
        # Should be deduplicated to 1
        response_ports = [p for p in ports if p["display_name"] == "response"]
        assert len(response_ports) == 1

    def test_different_display_names_not_deduplicated(
        self, db, graph, dynamic_template
    ):
        """Ports with different display_names are not deduplicated."""
        version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=23, status=GraphVersionStatus.DRAFT
        )
        node_a = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="LLM 1",
            config={},
        )
        node_b = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="LLM 2",
            config={},
        )
        Port.no_workspace_objects.create(
            node=node_a,
            key="custom",
            display_name="LLM 1 Response",
            direction=PortDirection.OUTPUT,
        )
        Port.no_workspace_objects.create(
            node=node_b,
            key="custom",
            display_name="LLM 2 Response",
            direction=PortDirection.OUTPUT,
        )
        result = get_exposed_ports_for_versions([version.id])
        ports = result[version.id]
        names = {p["display_name"] for p in ports}
        assert names == {"LLM 1 Response", "LLM 2 Response"}

    def test_display_name_included_in_output(self, db, graph, dynamic_template):
        """Each returned port dict includes both key and display_name."""
        version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=24, status=GraphVersionStatus.DRAFT
        )
        node = Node.no_workspace_objects.create(
            graph_version=version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="Test",
            config={},
        )
        port = Port.no_workspace_objects.create(
            node=node,
            key="custom",
            display_name="My Custom Name",
            direction=PortDirection.OUTPUT,
        )
        result = get_exposed_ports_for_versions([version.id])
        port_dict = result[version.id][0]
        assert port_dict["display_name"] == "My Custom Name"
        assert "direction" in port_dict
        assert "data_schema" in port_dict

    def test_version_with_no_ports(self, db, graph, node_template):
        """Version with no ports returns empty list."""
        version = GraphVersion.no_workspace_objects.create(
            graph=graph, version_number=25, status=GraphVersionStatus.DRAFT
        )
        Node.no_workspace_objects.create(
            graph_version=version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Empty",
            config={},
        )
        result = get_exposed_ports_for_versions([version.id])
        # Version may not be in result or may have empty list
        assert result.get(version.id, []) == []


def _store_link_node_with_port(version, ref_version, port_name):
    """Store a subgraph node in ``version`` with one unconnected input port."""
    link_node = Node(
        graph_version=version,
        ref_graph_version=ref_version,
        type=NodeType.SUBGRAPH,
        name=f"Link {port_name}",
        config={},
        position={},
    )
    link_node.save(skip_validation=True)
    Port(
        node=link_node,
        key="custom",
        display_name=port_name,
        direction=PortDirection.INPUT,
        data_schema={"type": "string"},
    ).save(skip_validation=True)


@pytest.mark.unit
class TestExposedPortsReferenceScope:
    """Ports of subgraph nodes follow the reference rule of their graph."""

    def test_leaves_out_ports_of_other_org_link(
        self, db, graph_version, other_org_active_graph_version
    ):
        _store_link_node_with_port(
            graph_version, other_org_active_graph_version, "linked_only_input"
        )

        result = get_exposed_ports_for_versions([graph_version.id])

        assert result.get(graph_version.id, []) == []

    def test_leaves_out_ports_of_link_with_other_org_nested_link(
        self,
        db,
        graph_version,
        active_referenced_graph_version,
        other_org_active_graph_version,
    ):
        _store_link_node_with_port(
            active_referenced_graph_version,
            other_org_active_graph_version,
            "nested_only_input",
        )
        _store_link_node_with_port(
            graph_version, active_referenced_graph_version, "linked_only_input"
        )

        result = get_exposed_ports_for_versions([graph_version.id])

        assert result.get(graph_version.id, []) == []

    def test_keeps_ports_of_allowed_link(
        self, db, graph_version, active_referenced_graph_version
    ):
        _store_link_node_with_port(
            graph_version, active_referenced_graph_version, "allowed_input"
        )

        result = get_exposed_ports_for_versions([graph_version.id])

        names = [p["display_name"] for p in result[graph_version.id]]
        assert names == ["allowed_input"]

    def test_left_out_port_does_not_hide_same_named_port(
        self, db, graph_version, other_org_active_graph_version, dynamic_template
    ):
        _store_link_node_with_port(
            graph_version, other_org_active_graph_version, "question"
        )
        plain_node = Node.no_workspace_objects.create(
            graph_version=graph_version,
            node_template=dynamic_template,
            type=NodeType.ATOMIC,
            name="Plain",
            config={},
        )
        plain_port = Port.no_workspace_objects.create(
            node=plain_node,
            key="custom",
            display_name="question",
            direction=PortDirection.INPUT,
        )

        result = get_exposed_ports_for_versions([graph_version.id])

        assert [p["id"] for p in result[graph_version.id]] == [plain_port.id]


@pytest.mark.unit
class TestGetVersionsWithAllowedLinks:
    """Tests for get_versions_with_allowed_links."""

    def test_empty_version_ids(self):
        assert get_versions_with_allowed_links([]) == set()

    def test_keeps_versions_without_links_and_with_allowed_links(
        self, db, graph_version, active_graph_version, active_referenced_graph_version
    ):
        _store_link_node_with_port(
            active_graph_version, active_referenced_graph_version, "allowed_input"
        )

        result = get_versions_with_allowed_links(
            [graph_version.id, active_graph_version.id]
        )

        assert result == {graph_version.id, active_graph_version.id}

    def test_leaves_out_version_with_other_org_link(
        self, db, graph_version, active_graph_version, other_org_active_graph_version
    ):
        _store_link_node_with_port(
            active_graph_version, other_org_active_graph_version, "linked_only_input"
        )

        result = get_versions_with_allowed_links(
            [graph_version.id, active_graph_version.id]
        )

        assert result == {graph_version.id}
