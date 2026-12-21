"""Regression tests for uniform port-rename rejection on unusable linked graphs."""

import pytest
from django.urls import reverse
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.port import Port


@pytest.mark.unit
class TestPortRenameUnusableReference:
    def test_port_rename_error_does_not_depend_on_unusable_linked_port_names(
        self,
        authenticated_client,
        user,
        graph,
        graph_version,
        node_template,
    ):
        other_org = Organization.objects.create(name="Other Org")
        other_ws = Workspace.objects.create(
            name="Other Workspace", organization=other_org
        )
        foreign_graph = Graph.no_workspace_objects.create(
            name="Foreign Graph",
            organization=other_org,
            workspace=other_ws,
            created_by=user,
            is_template=False,
        )
        foreign_version = GraphVersion.no_workspace_objects.create(
            graph=foreign_graph,
            version_number=1,
            status=GraphVersionStatus.ACTIVE,
            created_by=user,
        )
        foreign_node = Node.no_workspace_objects.create(
            graph_version=foreign_version,
            type=NodeType.ATOMIC,
            name="ForeignInner",
        )
        foreign_port_a = Port.no_workspace_objects.create(
            node=foreign_node,
            key="alpha",
            display_name="alpha_secret",
            direction=PortDirection.OUTPUT,
        )
        foreign_port_b = Port.no_workspace_objects.create(
            node=foreign_node,
            key="beta",
            display_name="beta_secret",
            direction=PortDirection.OUTPUT,
        )

        # Node carrying ports linked to the now-unusable foreign graph
        host_node = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.ATOMIC,
            name="HostNode",
            node_template=node_template,
        )
        port_a = Port.no_workspace_objects.create(
            node=host_node,
            key="alpha",
            display_name="alpha_secret",
            direction=PortDirection.OUTPUT,
            ref_port=foreign_port_a,
        )
        Port.no_workspace_objects.create(
            node=host_node,
            key="beta",
            display_name="beta_secret",
            direction=PortDirection.OUTPUT,
            ref_port=foreign_port_b,
        )

        url = reverse(
            "graph-version-port-update",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "port_id": port_a.id,
            },
        )

        resp_existing = authenticated_client.patch(
            url, {"display_name": "beta_secret"}, format="json"
        )
        resp_missing = authenticated_client.patch(
            url, {"display_name": "does_not_exist"}, format="json"
        )

        assert resp_existing.status_code == status.HTTP_400_BAD_REQUEST
        assert resp_missing.status_code == status.HTTP_400_BAD_REQUEST
        assert resp_existing.data == resp_missing.data
        port_a.refresh_from_db()
        assert port_a.display_name == "alpha_secret"
