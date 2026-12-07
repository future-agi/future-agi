"""Tests for version content management utilities."""

import uuid

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction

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
from agent_playground.models.prompt_template_node import PromptTemplateNode
from agent_playground.tests.conftest import _make_ref_port
from agent_playground.utils.version_content import (
    create_edge,
    update_version_content,
)

# Use fixtures from conftest.py: node_template, graph, graph_version, etc.


@pytest.fixture
def strict_template(db):
    """Strict template with defined input/output ports."""
    return NodeTemplate.no_workspace_objects.create(
        name="vc_strict_template",
        display_name="VC Strict Template",
        description="Strict template for version content tests",
        categories=["testing"],
        input_definition=[
            {
                "key": "data_in",
                "display_name": "data_input",
                "data_schema": {"type": "string"},
            },
        ],
        output_definition=[
            {
                "key": "data_out",
                "display_name": "data_output",
                "data_schema": {"type": "string"},
            },
        ],
        input_mode=PortMode.STRICT,
        output_mode=PortMode.STRICT,
        config_schema={},
    )


class TestCreateEdge:
    """Tests for create_edge function."""

    def test_creates_edge_between_ports(self, graph_version, node_template):
        """Test creating an edge between two ports."""
        node1 = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.ATOMIC,
            name="Node 1",
            node_template=node_template,
        )
        node2 = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.ATOMIC,
            name="Node 2",
            node_template=node_template,
        )

        output_port = Port.no_workspace_objects.create(
            node=node1,
            key="output1",
            display_name="output1",
            direction=PortDirection.OUTPUT,
        )
        input_port = Port.no_workspace_objects.create(
            node=node2,
            key="input1",
            display_name="input1",
            direction=PortDirection.INPUT,
        )

        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version, source_node=node1, target_node=node2
        )
        edge = create_edge(graph_version, output_port.id, input_port.id)

        assert edge.id is not None
        assert edge.graph_version == graph_version
        assert edge.source_port == output_port
        assert edge.target_port == input_port


class TestUpdateVersionContent:
    """Tests for update_version_content function."""

    def test_creates_nodes_with_auto_ports_from_template(
        self, graph, graph_version, strict_template
    ):
        """Test creating nodes with auto-created ports from strict template definitions."""
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Node 1",
                "node_template_id": str(strict_template.id),
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
        )

        nodes = Node.no_workspace_objects.filter(graph_version=graph_version)
        assert nodes.count() == 1

        ports = Port.no_workspace_objects.filter(node__graph_version=graph_version)
        assert ports.count() == 2
        port_info = {(p.display_name, p.direction) for p in ports}
        assert ("data_input", PortDirection.INPUT) in port_info
        assert ("data_output", PortDirection.OUTPUT) in port_info

    def test_auto_creates_edges_by_name_matching(self, graph, graph_version, db):
        """Test that edges are auto-created by matching display_names across connections."""
        # Use STRICT templates so ports are created from template definitions
        producer = NodeTemplate.no_workspace_objects.create(
            name="vc_edge_producer",
            display_name="Edge Producer",
            description="test",
            categories=["test"],
            input_definition=[],
            output_definition=[
                {
                    "key": "out1",
                    "display_name": "data",
                    "data_schema": {"type": "string"},
                },
            ],
            input_mode=PortMode.STRICT,
            output_mode=PortMode.STRICT,
            config_schema={},
        )
        consumer = NodeTemplate.no_workspace_objects.create(
            name="vc_edge_consumer",
            display_name="Edge Consumer",
            description="test",
            categories=["test"],
            input_definition=[
                {
                    "key": "in1",
                    "display_name": "data",
                    "data_schema": {"type": "string"},
                },
            ],
            output_definition=[],
            input_mode=PortMode.STRICT,
            output_mode=PortMode.STRICT,
            config_schema={},
        )

        node_1_id = str(uuid.uuid4())
        node_2_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": node_1_id,
                "type": NodeType.ATOMIC,
                "name": "Node 1",
                "node_template_id": str(producer.id),
            },
            {
                "id": node_2_id,
                "type": NodeType.ATOMIC,
                "name": "Node 2",
                "node_template_id": str(consumer.id),
            },
        ]
        node_connections_data = [
            {
                "source_node_id": node_1_id,
                "target_node_id": node_2_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
        )

        # producer output "data" matches consumer input "data" → 1 edge
        edges = Edge.no_workspace_objects.filter(graph_version=graph_version)
        assert edges.count() == 1

    def test_no_edges_when_names_dont_match(self, graph, graph_version, db):
        """Test that no edges are created when display_names don't match."""
        producer = NodeTemplate.no_workspace_objects.create(
            name="vc_producer",
            display_name="Producer",
            description="test",
            categories=["test"],
            input_definition=[],
            output_definition=[
                {
                    "key": "out1",
                    "display_name": "alpha",
                    "data_schema": {"type": "string"},
                },
            ],
            input_mode=PortMode.DYNAMIC,
            output_mode=PortMode.STRICT,
            config_schema={},
        )
        consumer = NodeTemplate.no_workspace_objects.create(
            name="vc_consumer",
            display_name="Consumer",
            description="test",
            categories=["test"],
            input_definition=[
                {
                    "key": "in1",
                    "display_name": "beta",
                    "data_schema": {"type": "string"},
                },
            ],
            output_definition=[],
            input_mode=PortMode.STRICT,
            output_mode=PortMode.DYNAMIC,
            config_schema={},
        )

        node_1_id = str(uuid.uuid4())
        node_2_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": node_1_id,
                "type": NodeType.ATOMIC,
                "name": "Node 1",
                "node_template_id": str(producer.id),
            },
            {
                "id": node_2_id,
                "type": NodeType.ATOMIC,
                "name": "Node 2",
                "node_template_id": str(consumer.id),
            },
        ]
        node_connections_data = [
            {
                "source_node_id": node_1_id,
                "target_node_id": node_2_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
        )

        edges = Edge.no_workspace_objects.filter(graph_version=graph_version)
        assert edges.count() == 0

    def test_preserves_port_required_default_value_and_metadata(
        self, graph, graph_version, strict_template
    ):
        """Saving version content preserves FE port required, default_value, and metadata."""
        port_id = str(uuid.uuid4())
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Node With Port Meta",
                "node_template_id": str(strict_template.id),
                "ports": [
                    {
                        "id": port_id,
                        "key": "data_out",
                        "display_name": "data_output",
                        "direction": PortDirection.OUTPUT,
                        "data_schema": {"type": "string"},
                        "required": False,
                        "default_value": "fallback",
                        "metadata": {"source": "trace"},
                    },
                ],
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
        )

        port = Port.no_workspace_objects.get(
            node__graph_version=graph_version, display_name="data_output"
        )
        assert port.required is False
        assert port.default_value == "fallback"
        assert port.metadata == {"source": "trace"}

    def test_preserves_valid_ref_port_id_and_port_defaults(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        organization,
        workspace,
    ):
        """Saving version content stores valid ref_port_id and defaults omitted port fields."""
        exposed_out = _make_ref_port(
            active_referenced_graph_version, PortDirection.OUTPUT, "summary"
        )
        sub_id = str(uuid.uuid4())
        nodes_data = [
            {
                "id": sub_id,
                "type": NodeType.SUBGRAPH,
                "name": "Sub With Ref Port",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "custom",
                        "display_name": "summary",
                        "direction": PortDirection.OUTPUT,
                        "ref_port_id": exposed_out.id,
                    },
                ],
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            organization=organization,
            workspace=workspace,
        )

        port = Port.no_workspace_objects.get(
            node_id=sub_id, direction=PortDirection.OUTPUT
        )
        assert port.ref_port_id == exposed_out.id
        assert port.required is True
        assert port.default_value is None
        assert port.metadata == {}
        assert port.data_schema == {}

    def test_rejects_invalid_ref_port_id_on_fe_port(
        self, graph, graph_version, strict_template
    ):
        """Atomic FE port with ref_port_id is rejected before lookup."""
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Bad Ref Port Node",
                "node_template_id": str(strict_template.id),
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "data_out",
                        "display_name": "data_output",
                        "direction": PortDirection.OUTPUT,
                        "ref_port_id": str(uuid.uuid4()),
                    },
                ],
            },
        ]

        with pytest.raises(
            ValidationError, match="only allowed on ports of subgraph nodes"
        ):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=nodes_data,
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
            )

    def test_validates_subgraph_ref_port_id_against_exposed_ports(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        node_template,
        organization,
        workspace,
    ):
        """update_version_content rejects subgraph FE ports whose ref_port_id is not exposed in ref_graph_version."""
        # Create an unrelated port not belonging to active_referenced_graph_version
        other_node = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.ATOMIC,
            name="Unrelated Node",
            node_template=node_template,
        )
        unrelated_port = Port.no_workspace_objects.create(
            node=other_node,
            key="output1",
            display_name="output1",
            direction=PortDirection.OUTPUT,
        )

        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.SUBGRAPH,
                "name": "Sub With Bad Ref Port",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "custom",
                        "display_name": "summary",
                        "direction": PortDirection.OUTPUT,
                        "ref_port_id": str(unrelated_port.id),
                    },
                ],
            },
        ]

        with pytest.raises(ValidationError, match="does not match any exposed port"):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=nodes_data,
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                organization=organization,
                workspace=workspace,
            )

    def test_rejects_cross_tenant_ref_graph_version(
        self, graph, graph_version, organization, workspace, user
    ):
        """update_version_content rejects ref_graph_version_id from another org or workspace."""
        from accounts.models import User
        from accounts.models.organization import Organization
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import Workspace
        from agent_playground.models.graph import Graph

        other_org = Organization.objects.create(name="Foreign Org")
        other_user = User.objects.create_user(
            email="foreign-org@test.com",
            password="testpass",
            name="Foreign User",
            organization=other_org,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=other_user, organization=other_org, defaults={"is_active": True}
        )
        other_org_graph = Graph.no_workspace_objects.create(
            organization=other_org,
            workspace=None,
            name="Foreign Graph",
            created_by=other_user,
        )
        other_org_version = GraphVersion.no_workspace_objects.create(
            graph=other_org_graph,
            version_number=1,
            status=GraphVersionStatus.ACTIVE,
        )

        other_ws = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_ws_graph = Graph.no_workspace_objects.create(
            organization=organization,
            workspace=other_ws,
            name="Other WS Graph",
            created_by=user,
        )
        other_ws_version = GraphVersion.no_workspace_objects.create(
            graph=other_ws_graph,
            version_number=1,
            status=GraphVersionStatus.ACTIVE,
        )

        for forbidden_id in (other_org_version.id, other_ws_version.id, uuid.uuid4()):
            with pytest.raises(
                ValidationError, match="Referenced graph version not found"
            ):
                update_version_content(
                    graph=graph,
                    version=graph_version,
                    nodes_data=[
                        {
                            "id": str(uuid.uuid4()),
                            "type": NodeType.SUBGRAPH,
                            "name": "Cross Tenant Sub",
                            "ref_graph_version_id": str(forbidden_id),
                        },
                    ],
                    new_status=GraphVersionStatus.DRAFT,
                    commit_message=None,
                    user=user,
                    organization=organization,
                    workspace=workspace,
                )

    def test_rejects_draft_ref_graph_version(
        self,
        graph,
        graph_version,
        referenced_graph_version,
        user,
        organization,
        workspace,
    ):
        """update_version_content rejects subgraph references to DRAFT versions."""
        with pytest.raises(
            ValidationError, match="Draft versions cannot be referenced"
        ):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=[
                    {
                        "id": str(uuid.uuid4()),
                        "type": NodeType.SUBGRAPH,
                        "name": "Draft Ref Sub",
                        "ref_graph_version_id": str(referenced_graph_version.id),
                    },
                ],
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_rejects_same_graph_ref_graph_version(
        self,
        graph,
        graph_version,
        user,
        organization,
        workspace,
    ):
        """update_version_content rejects subgraph references to versions of the same graph."""
        same_graph_active = GraphVersion.no_workspace_objects.create(
            graph=graph,
            version_number=2,
            status=GraphVersionStatus.ACTIVE,
        )
        with pytest.raises(
            ValidationError, match="cannot reference versions of the same graph"
        ):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=[
                    {
                        "id": str(uuid.uuid4()),
                        "type": NodeType.SUBGRAPH,
                        "name": "Self Ref Sub",
                        "ref_graph_version_id": str(same_graph_active.id),
                    },
                ],
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_rejects_cyclic_ref_graph_version(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        user,
        organization,
        workspace,
    ):
        """update_version_content rejects subgraph references that create a two-graph cycle."""
        active_owner_version = GraphVersion.no_workspace_objects.create(
            graph=graph,
            version_number=2,
            status=GraphVersionStatus.ACTIVE,
        )
        Node.no_workspace_objects.create(
            graph_version=active_referenced_graph_version,
            type=NodeType.SUBGRAPH,
            name="Back Ref",
            ref_graph_version=active_owner_version,
        )
        with pytest.raises(ValidationError, match="circular dependency between graphs"):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=[
                    {
                        "id": str(uuid.uuid4()),
                        "type": NodeType.SUBGRAPH,
                        "name": "Cycle Sub",
                        "ref_graph_version_id": str(active_referenced_graph_version.id),
                    },
                ],
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_replaces_existing_content(self, graph, graph_version, llm_node_template):
        """Test that update replaces existing content."""
        # Create initial content
        node1 = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.ATOMIC,
            name="Old Node",
            node_template=llm_node_template,
        )
        port = Port(
            node=node1,
            key="custom",
            display_name="old_port",
            direction=PortDirection.OUTPUT,
        )
        port.save(skip_validation=True)

        # Update with new content
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "New Node",
                "node_template_id": str(llm_node_template.id),
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
        )

        # Verify old content is gone
        nodes = Node.no_workspace_objects.filter(graph_version=graph_version)
        assert nodes.count() == 1
        assert nodes.first().name == "New Node"

    def test_promotes_version_to_active(self, graph, graph_version, strict_template):
        """Test that setting status to active promotes the version."""
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Node 1",
                "node_template_id": str(strict_template.id),
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.ACTIVE,
            commit_message="Publishing version",
        )

        graph_version.refresh_from_db()
        assert graph_version.status == GraphVersionStatus.ACTIVE
        assert graph_version.commit_message == "Publishing version"

    def test_deactivates_previous_active_version(
        self, graph, graph_version, strict_template
    ):
        """Test that promoting a version deactivates the previous active version."""
        graph_version.status = GraphVersionStatus.ACTIVE
        graph_version.save()

        new_version = GraphVersion.no_workspace_objects.create(
            graph=graph,
            version_number=2,
            status=GraphVersionStatus.DRAFT,
        )

        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Node 1",
                "node_template_id": str(strict_template.id),
            },
        ]

        update_version_content(
            graph=graph,
            version=new_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.ACTIVE,
            commit_message="New active version",
        )

        graph_version.refresh_from_db()
        assert graph_version.status == GraphVersionStatus.INACTIVE

        new_version.refresh_from_db()
        assert new_version.status == GraphVersionStatus.ACTIVE

    def test_saves_commit_message_for_draft(
        self, graph, graph_version, llm_node_template
    ):
        """Test that commit message is saved even for draft saves."""
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Node 1",
                "node_template_id": str(llm_node_template.id),
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message="Work in progress",
        )

        graph_version.refresh_from_db()
        assert graph_version.status == GraphVersionStatus.DRAFT
        assert graph_version.commit_message == "Work in progress"

    def test_creates_subgraph_node_with_input_mappings(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        llm_node_template,
        organization,
        workspace,
    ):
        """Test creating a subgraph node with input_mappings creates input ports."""
        atomic_node_id = str(uuid.uuid4())
        subgraph_node_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": atomic_node_id,
                "type": NodeType.ATOMIC,
                "name": "Source Node",
                "node_template_id": str(llm_node_template.id),
            },
            {
                "id": subgraph_node_id,
                "type": NodeType.SUBGRAPH,
                "name": "Subgraph Node",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "custom",
                        "display_name": "summary",
                        "direction": PortDirection.OUTPUT,
                        "data_schema": {"type": "string"},
                    },
                ],
                "input_mappings": [
                    {"key": "context", "value": "Source Node.response"},
                    {"key": "question", "value": None},
                ],
            },
        ]
        node_connections_data = [
            {
                "source_node_id": atomic_node_id,
                "target_node_id": subgraph_node_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            organization=organization,
            workspace=workspace,
        )

        nodes = Node.no_workspace_objects.filter(graph_version=graph_version)
        assert nodes.count() == 2

        subgraph_node = nodes.get(type=NodeType.SUBGRAPH)
        subgraph_ports = Port.no_workspace_objects.filter(node=subgraph_node)
        assert subgraph_ports.count() == 3  # 1 output + 2 input from mappings

        port_info = {(p.display_name, p.direction) for p in subgraph_ports}
        assert ("summary", PortDirection.OUTPUT) in port_info
        assert ("context", PortDirection.INPUT) in port_info
        assert ("question", PortDirection.INPUT) in port_info

    def test_subgraph_input_mappings_create_edges(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        llm_node_template,
        organization,
        workspace,
    ):
        """Test that non-null input_mappings values create edges from source node."""
        # Source node needs an output port named "response" for the mapping to resolve
        source_node_id = str(uuid.uuid4())
        subgraph_node_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": source_node_id,
                "type": NodeType.ATOMIC,
                "name": "Source Node",
                "node_template_id": str(llm_node_template.id),
                # Dynamic template: ports come from prompt_template. Let's add manually.
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "Hello {{name}}"}],
                        }
                    ],
                    "response_format": "text",
                },
            },
            {
                "id": subgraph_node_id,
                "type": NodeType.SUBGRAPH,
                "name": "Sub",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [],
                "input_mappings": [
                    {"key": "context", "value": "Source Node.response"},
                ],
            },
        ]
        node_connections_data = [
            {
                "source_node_id": source_node_id,
                "target_node_id": subgraph_node_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            organization=organization,
            workspace=workspace,
        )

        edges = Edge.no_workspace_objects.filter(graph_version=graph_version)
        assert edges.count() == 1

        edge = edges.first()
        assert edge.source_port.display_name == "response"
        assert edge.target_port.display_name == "context"

    def test_subgraph_null_mapping_creates_no_edge(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        llm_node_template,
        organization,
        workspace,
    ):
        """Test that null input_mappings values create no edge."""
        source_node_id = str(uuid.uuid4())
        subgraph_node_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": source_node_id,
                "type": NodeType.ATOMIC,
                "name": "Source Node",
                "node_template_id": str(llm_node_template.id),
            },
            {
                "id": subgraph_node_id,
                "type": NodeType.SUBGRAPH,
                "name": "Sub",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [],
                "input_mappings": [
                    {"key": "question", "value": None},
                ],
            },
        ]
        node_connections_data = [
            {
                "source_node_id": source_node_id,
                "target_node_id": subgraph_node_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            organization=organization,
            workspace=workspace,
        )

        edges = Edge.no_workspace_objects.filter(graph_version=graph_version)
        assert edges.count() == 0

    def test_subgraph_without_mappings_or_ports_uses_exposed_ports(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        strict_template,
        organization,
        workspace,
    ):
        exposed_in = _make_ref_port(
            active_referenced_graph_version, PortDirection.INPUT, "context"
        )
        exposed_out = _make_ref_port(
            active_referenced_graph_version, PortDirection.OUTPUT, "answer"
        )

        source_id = str(uuid.uuid4())
        sub_id = str(uuid.uuid4())
        sink_id = str(uuid.uuid4())
        nodes_data = [
            {
                "id": source_id,
                "type": NodeType.ATOMIC,
                "name": "Source",
                "node_template_id": str(strict_template.id),
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "data_out",
                        "display_name": "context",
                        "direction": PortDirection.OUTPUT,
                        "data_schema": {"type": "string"},
                    },
                ],
            },
            {
                "id": sub_id,
                "type": NodeType.SUBGRAPH,
                "name": "Sub",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
            },
            {
                "id": sink_id,
                "type": NodeType.ATOMIC,
                "name": "Sink",
                "node_template_id": str(strict_template.id),
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "data_in",
                        "display_name": "answer",
                        "direction": PortDirection.INPUT,
                        "data_schema": {"type": "string"},
                    },
                ],
            },
        ]
        node_connections_data = [
            {"source_node_id": source_id, "target_node_id": sub_id},
            {"source_node_id": sub_id, "target_node_id": sink_id},
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            organization=organization,
            workspace=workspace,
        )

        assert {
            (p.display_name, p.direction, p.ref_port_id)
            for p in Port.no_workspace_objects.filter(node_id=sub_id)
        } == {
            ("context", PortDirection.INPUT, exposed_in.id),
            ("answer", PortDirection.OUTPUT, exposed_out.id),
        }

        edges = Edge.no_workspace_objects.filter(
            graph_version=graph_version
        ).select_related("source_port__node", "target_port__node")
        assert {
            (
                e.source_port.node.name,
                e.source_port.display_name,
                e.target_port.node.name,
                e.target_port.display_name,
            )
            for e in edges
        } == {
            ("Source", "context", "Sub", "context"),
            ("Sub", "answer", "Sink", "answer"),
        }

    def test_llm_node_creates_ptn_and_ports(
        self, graph, graph_version, user, organization, workspace, llm_node_template
    ):
        """Test that LLM prompt node creates PTN + ports from {{variables}}."""
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "LLM Node",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Summarize {{text}} for {{audience}}",
                                }
                            ],
                        },
                    ],
                    "response_format": "text",
                    "model": "gpt-4o",
                },
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        node = Node.no_workspace_objects.filter(graph_version=graph_version).first()
        assert node is not None

        # Check ports
        ports = Port.no_workspace_objects.filter(node=node)
        port_names = {p.display_name for p in ports}
        assert "text" in port_names
        assert "audience" in port_names
        assert "response" in port_names
        assert ports.count() == 3

        # Check PTN was created
        ptn = PromptTemplateNode.no_workspace_objects.filter(node=node).first()
        assert ptn is not None
        assert ptn.prompt_template is not None
        assert ptn.prompt_version is not None

    def test_template_node_creates_ports_from_definition(
        self, graph, graph_version, strict_template
    ):
        """Test that strict/extensible template auto-creates ports from definitions."""
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Strict Node",
                "node_template_id": str(strict_template.id),
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
        )

        node = Node.no_workspace_objects.filter(graph_version=graph_version).first()
        ports = Port.no_workspace_objects.filter(node=node)
        assert ports.count() == 2

        port_info = {(p.key, p.display_name, p.direction) for p in ports}
        assert ("data_in", "data_input", PortDirection.INPUT) in port_info
        assert ("data_out", "data_output", PortDirection.OUTPUT) in port_info

    def test_empty_nodes_and_edges(self, graph, graph_version):
        """Test update with empty nodes list."""
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=[],
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
        )

        nodes = Node.no_workspace_objects.filter(graph_version=graph_version)
        assert nodes.count() == 0

        edges = Edge.no_workspace_objects.filter(graph_version=graph_version)
        assert edges.count() == 0

    def test_update_clears_existing_content_even_with_empty_data(
        self, graph, graph_version, llm_node_template
    ):
        """Test that updating with empty data clears existing content."""
        node = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.ATOMIC,
            name="Existing Node",
            node_template=llm_node_template,
        )
        port = Port(
            node=node,
            key="custom",
            display_name="existing_port",
            direction=PortDirection.OUTPUT,
        )
        port.save(skip_validation=True)

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=[],
            new_status=GraphVersionStatus.DRAFT,
            commit_message="Cleared all content",
        )

        nodes = Node.no_workspace_objects.filter(graph_version=graph_version)
        assert nodes.count() == 0

        ports = Port.no_workspace_objects.filter(node__graph_version=graph_version)
        assert ports.count() == 0

    def test_raises_on_invalid_node_connection_temp_id(
        self, graph, graph_version, llm_node_template
    ):
        """Test that invalid temp_id in node_connections raises ValidationError."""
        node_1_id = str(uuid.uuid4())
        nonexistent_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": node_1_id,
                "type": NodeType.ATOMIC,
                "name": "Node 1",
                "node_template_id": str(llm_node_template.id),
            },
        ]
        node_connections_data = [
            {
                "source_node_id": node_1_id,
                "target_node_id": nonexistent_id,
            },
        ]

        with pytest.raises(ValidationError, match=nonexistent_id):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=nodes_data,
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                node_connections_data=node_connections_data,
            )

    def test_dot_notation_edge_auto_creation(
        self, graph, graph_version, user, organization, workspace, llm_node_template
    ):
        """Test that dot-notation input ports create edges to the correct source port."""
        producer_id = str(uuid.uuid4())
        consumer_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": producer_id,
                "type": NodeType.ATOMIC,
                "name": "Producer",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "Hello {{name}}"}],
                        }
                    ],
                    "response_format": "text",
                },
            },
            {
                "id": consumer_id,
                "type": NodeType.ATOMIC,
                "name": "Consumer",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-1",
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Summarize {{Producer.response}}",
                                }
                            ],
                        }
                    ],
                    "response_format": "text",
                },
            },
        ]
        node_connections_data = [
            {
                "source_node_id": producer_id,
                "target_node_id": consumer_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        edges = Edge.no_workspace_objects.filter(graph_version=graph_version)
        assert edges.count() == 1
        edge = edges.first()
        assert edge.source_port.display_name == "response"
        assert edge.target_port.display_name == "Producer.response"

    def test_dot_notation_with_extraction_path_creates_edge(
        self, graph, graph_version, user, organization, workspace, llm_node_template
    ):
        """Test that deep dot-notation (with extraction path) still creates the edge."""
        producer_id = str(uuid.uuid4())
        consumer_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": producer_id,
                "type": NodeType.ATOMIC,
                "name": "Producer",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "Hello {{name}}"}],
                        }
                    ],
                    "response_format": "json",
                },
            },
            {
                "id": consumer_id,
                "type": NodeType.ATOMIC,
                "name": "Consumer",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-1",
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Use {{Producer.response.data.name}}",
                                }
                            ],
                        }
                    ],
                    "response_format": "text",
                },
            },
        ]
        node_connections_data = [
            {
                "source_node_id": producer_id,
                "target_node_id": consumer_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        edges = Edge.no_workspace_objects.filter(graph_version=graph_version)
        assert edges.count() == 1
        edge = edges.first()
        assert edge.source_port.display_name == "response"
        assert edge.target_port.display_name == "Producer.response.data.name"

    def test_dot_notation_no_edge_when_source_name_doesnt_match(
        self, graph, graph_version, user, organization, workspace, llm_node_template
    ):
        """Test that dot-notation doesn't create an edge when source node name differs."""
        producer_id = str(uuid.uuid4())
        consumer_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": producer_id,
                "type": NodeType.ATOMIC,
                "name": "Producer",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "Hello {{name}}"}],
                        }
                    ],
                    "response_format": "text",
                },
            },
            {
                "id": consumer_id,
                "type": NodeType.ATOMIC,
                "name": "Consumer",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-1",
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Use {{OtherNode.response}}"}
                            ],
                        }
                    ],
                    "response_format": "text",
                },
            },
        ]
        node_connections_data = [
            {
                "source_node_id": producer_id,
                "target_node_id": consumer_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        edges = Edge.no_workspace_objects.filter(graph_version=graph_version)
        assert edges.count() == 0

    def test_draft_rejects_invalid_node_config(
        self, graph, graph_version, node_template
    ):
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Bad Config Node",
                "node_template_id": str(node_template.id),
                "config": {"param1": 5},
            },
        ]
        with pytest.raises(ValidationError, match="Invalid config"):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=nodes_data,
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
            )

    def test_draft_rejects_subgraph_node_config(self, graph, graph_version):
        node_id = str(uuid.uuid4())
        nodes_data = [
            {
                "id": node_id,
                "type": NodeType.SUBGRAPH,
                "name": "Sub With Config",
                "config": {"a": 1},
            },
        ]
        with pytest.raises(
            ValidationError, match="Subgraph nodes must have empty config"
        ):
            with transaction.atomic():
                update_version_content(
                    graph=graph,
                    version=graph_version,
                    nodes_data=nodes_data,
                    new_status=GraphVersionStatus.DRAFT,
                    commit_message=None,
                )
        assert not Node.all_objects.filter(id=node_id).exists()

    def test_draft_rejects_ref_port_id_on_llm_node(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        llm_node_template,
        user,
        organization,
        workspace,
    ):
        ref_port = _make_ref_port(
            active_referenced_graph_version, PortDirection.OUTPUT, "ref_out"
        )
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "LLM Ref Port",
                "node_template_id": str(llm_node_template.id),
                "ports": [
                    {
                        "key": "response",
                        "display_name": "response",
                        "direction": PortDirection.OUTPUT,
                        "ref_port_id": ref_port.id,
                    }
                ],
            },
        ]
        with pytest.raises(
            ValidationError, match="only allowed on ports of subgraph nodes"
        ):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=nodes_data,
                new_status=GraphVersionStatus.DRAFT,
                commit_message=None,
                user=user,
                organization=organization,
                workspace=workspace,
            )

    def test_draft_accepts_valid_node_config(self, graph, graph_version, node_template):
        node_id = str(uuid.uuid4())
        nodes_data = [
            {
                "id": node_id,
                "type": NodeType.ATOMIC,
                "name": "Valid Config Node",
                "node_template_id": str(node_template.id),
                "config": {"param1": "ok"},
            },
        ]
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
        )
        node = Node.no_workspace_objects.get(id=node_id)
        assert node.config == {"param1": "ok"}

    def test_draft_llm_node_config_exempt_via_ptn(
        self,
        graph,
        graph_version,
        typed_llm_node_template,
        user,
        organization,
        workspace,
    ):
        node_id = str(uuid.uuid4())
        nodes_data = [
            {
                "id": node_id,
                "type": NodeType.ATOMIC,
                "name": "LLM Node",
                "node_template_id": str(typed_llm_node_template.id),
                "config": {"model": 5},
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "Hi {{x}}"}],
                        }
                    ],
                },
            },
        ]
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            user=user,
            organization=organization,
            workspace=workspace,
        )
        assert PromptTemplateNode.no_workspace_objects.filter(node_id=node_id).exists()

    def test_draft_snapshot_accepts_partial_config_for_required_schema(
        self, graph, graph_version, required_config_template
    ):
        node_id = str(uuid.uuid4())
        nodes_data = [
            {
                "id": node_id,
                "type": NodeType.ATOMIC,
                "name": "Partial Draft Node",
                "node_template_id": str(required_config_template.id),
                "config": {},
            },
        ]
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
        )
        node = Node.no_workspace_objects.get(id=node_id)
        assert node.config == {}

    def test_active_snapshot_rejects_missing_required_config(
        self, graph, graph_version, required_config_template
    ):
        nodes_data = [
            {
                "id": str(uuid.uuid4()),
                "type": NodeType.ATOMIC,
                "name": "Active Missing Required",
                "node_template_id": str(required_config_template.id),
                "config": {"mode": "fast"},
            },
        ]
        with pytest.raises(ValidationError, match="Invalid config"):
            update_version_content(
                graph=graph,
                version=graph_version,
                nodes_data=nodes_data,
                new_status=GraphVersionStatus.ACTIVE,
                commit_message=None,
            )

    def test_strict_template_fe_output_only_creates_template_input(
        self, graph, graph_version, strict_template
    ):
        node_id = str(uuid.uuid4())
        nodes_data = [
            {
                "id": node_id,
                "type": NodeType.ATOMIC,
                "name": "Strict FE Out Only",
                "node_template_id": str(strict_template.id),
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "data_out",
                        "display_name": "data_output",
                        "direction": PortDirection.OUTPUT,
                    }
                ],
            },
        ]
        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
        )
        port_keys = set(
            Port.no_workspace_objects.filter(node_id=node_id).values_list(
                "key", flat=True
            )
        )
        assert port_keys == {"data_in", "data_out"}


class TestInputMappingsEndToEnd:
    """End-to-end tests verifying input_mappings round-trip through serializer.

    These tests call update_version_content() then serialize via
    prefetch_version_detail + GraphVersionDetailSerializer to verify
    that input_mappings values are correctly reconstructed (not null).
    """

    def test_input_mappings_roundtrip_with_values(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        llm_node_template,
        user,
        organization,
        workspace,
    ):
        """Test that input_mappings with non-null values are correctly
        reconstructed in the serialized response."""
        from agent_playground.serializers.graph_version import (
            GraphVersionDetailSerializer,
            prefetch_version_detail,
        )

        source_node_id = str(uuid.uuid4())
        subgraph_node_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": source_node_id,
                "type": NodeType.ATOMIC,
                "name": "Source Node",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "Hello {{name}}"}],
                        }
                    ],
                    "response_format": "text",
                },
            },
            {
                "id": subgraph_node_id,
                "type": NodeType.SUBGRAPH,
                "name": "Sub",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [
                    {
                        "id": str(uuid.uuid4()),
                        "key": "custom",
                        "display_name": "summary",
                        "direction": PortDirection.OUTPUT,
                        "data_schema": {"type": "string"},
                    },
                ],
                "input_mappings": [
                    {"key": "context", "value": "Source Node.response"},
                    {"key": "question", "value": None},
                ],
            },
        ]
        node_connections_data = [
            {
                "source_node_id": source_node_id,
                "target_node_id": subgraph_node_id,
            },
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        # Serialize via the same path as the API view
        prefetched = prefetch_version_detail(graph_version)
        data = GraphVersionDetailSerializer(prefetched).data

        # Find the subgraph node in the response
        sub_node_data = next(n for n in data["nodes"] if n["type"] == NodeType.SUBGRAPH)

        assert sub_node_data["input_mappings"] is not None
        mappings = {m["key"]: m["value"] for m in sub_node_data["input_mappings"]}
        assert mappings["context"] == "Source Node.response"
        assert mappings["question"] is None

    def test_input_mappings_all_null_values(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        llm_node_template,
        organization,
        workspace,
    ):
        """Test that all-null input_mappings (globally exposed inputs)
        serialize correctly."""
        from agent_playground.serializers.graph_version import (
            GraphVersionDetailSerializer,
            prefetch_version_detail,
        )

        source_id = str(uuid.uuid4())
        subgraph_id = str(uuid.uuid4())

        nodes_data = [
            {
                "id": source_id,
                "type": NodeType.ATOMIC,
                "name": "Source",
                "node_template_id": str(llm_node_template.id),
            },
            {
                "id": subgraph_id,
                "type": NodeType.SUBGRAPH,
                "name": "Sub",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [],
                "input_mappings": [
                    {"key": "field_a", "value": None},
                    {"key": "field_b", "value": None},
                ],
            },
        ]
        node_connections_data = [
            {"source_node_id": source_id, "target_node_id": subgraph_id},
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=node_connections_data,
            organization=organization,
            workspace=workspace,
        )

        prefetched = prefetch_version_detail(graph_version)
        data = GraphVersionDetailSerializer(prefetched).data

        sub_node_data = next(n for n in data["nodes"] if n["type"] == NodeType.SUBGRAPH)
        mappings = {m["key"]: m["value"] for m in sub_node_data["input_mappings"]}
        assert mappings["field_a"] is None
        assert mappings["field_b"] is None

    def test_input_mappings_update_replaces_previous(
        self,
        graph,
        graph_version,
        active_referenced_graph_version,
        user,
        organization,
        workspace,
        llm_node_template,
    ):
        """Test that calling update_version_content again replaces old
        input_mappings with new ones."""
        from agent_playground.serializers.graph_version import (
            GraphVersionDetailSerializer,
            prefetch_version_detail,
        )

        source_id = str(uuid.uuid4())
        subgraph_id = str(uuid.uuid4())

        # First save — map context to Source.response
        nodes_data = [
            {
                "id": source_id,
                "type": NodeType.ATOMIC,
                "name": "Source",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "{{q}}"}],
                        }
                    ],
                    "response_format": "text",
                },
            },
            {
                "id": subgraph_id,
                "type": NodeType.SUBGRAPH,
                "name": "Sub",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [],
                "input_mappings": [
                    {"key": "context", "value": "Source.response"},
                ],
            },
        ]
        nc_data = [
            {"source_node_id": source_id, "target_node_id": subgraph_id},
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=nc_data,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        # Second save — change mapping to null (globally exposed)
        source_id2 = str(uuid.uuid4())
        subgraph_id2 = str(uuid.uuid4())

        nodes_data2 = [
            {
                "id": source_id2,
                "type": NodeType.ATOMIC,
                "name": "Source",
                "node_template_id": str(llm_node_template.id),
                "prompt_template": {
                    "messages": [
                        {
                            "id": "msg-0",
                            "role": "user",
                            "content": [{"type": "text", "text": "{{q}}"}],
                        }
                    ],
                    "response_format": "text",
                },
            },
            {
                "id": subgraph_id2,
                "type": NodeType.SUBGRAPH,
                "name": "Sub",
                "ref_graph_version_id": str(active_referenced_graph_version.id),
                "ports": [],
                "input_mappings": [
                    {"key": "context", "value": None},
                ],
            },
        ]
        nc_data2 = [
            {"source_node_id": source_id2, "target_node_id": subgraph_id2},
        ]

        update_version_content(
            graph=graph,
            version=graph_version,
            nodes_data=nodes_data2,
            new_status=GraphVersionStatus.DRAFT,
            commit_message=None,
            node_connections_data=nc_data2,
            user=user,
            organization=organization,
            workspace=workspace,
        )

        prefetched = prefetch_version_detail(graph_version)
        data = GraphVersionDetailSerializer(prefetched).data

        sub_node_data = next(n for n in data["nodes"] if n["type"] == NodeType.SUBGRAPH)
        mappings = {m["key"]: m["value"] for m in sub_node_data["input_mappings"]}
        # After second save, context should be null (no edge)
        assert mappings["context"] is None
