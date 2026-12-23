"""Query-count regression tests for node detail and possible-edge-mappings endpoints."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import status

from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.edge import Edge
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port


def _make_linked_subgraph_version(
    organization, workspace, user, node_template, name: str
):
    child_graph = Graph.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    child_version = GraphVersion.no_workspace_objects.create(
        graph=child_graph,
        version_number=1,
        status=GraphVersionStatus.ACTIVE,
    )
    child_node = Node.no_workspace_objects.create(
        graph_version=child_version,
        type=NodeType.ATOMIC,
        name=f"{name}-inner",
        node_template=node_template,
    )
    return child_version, child_node


@pytest.mark.unit
class TestNodeSubgraphQueryCounts:
    def test_possible_edge_mappings_query_count_is_constant_with_linked_ports(
        self,
        authenticated_client,
        organization,
        workspace,
        user,
        graph,
        graph_version,
        node_template,
        dynamic_node_template,
    ):
        target = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.ATOMIC,
            name="Target",
            node_template=node_template,
        )
        child_version, child_inner = _make_linked_subgraph_version(
            organization, workspace, user, dynamic_node_template, "LinkedChild"
        )

        def add_linked_source(idx: int, port_count: int) -> None:
            src = Node.no_workspace_objects.create(
                graph_version=graph_version,
                type=NodeType.SUBGRAPH,
                name=f"SubSource{idx}",
                ref_graph_version=child_version,
            )
            NodeConnection.no_workspace_objects.create(
                graph_version=graph_version,
                source_node=src,
                target_node=target,
            )
            for p_idx in range(port_count):
                ref_p = Port.no_workspace_objects.create(
                    node=child_inner,
                    key="custom",
                    display_name=f"out_{idx}_{p_idx}",
                    direction=PortDirection.OUTPUT,
                )
                Port.no_workspace_objects.create(
                    node=src,
                    key="custom",
                    display_name=f"out_{idx}_{p_idx}",
                    direction=PortDirection.OUTPUT,
                    ref_port=ref_p,
                )

        url = reverse(
            "node-possible-edge-mappings",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "node_id": target.id,
            },
        )

        add_linked_source(1, port_count=2)
        with CaptureQueriesContext(connection) as ctx_small:
            resp_small = authenticated_client.get(url)
        assert resp_small.status_code == status.HTTP_200_OK
        assert len(resp_small.data["result"]) == 1
        assert len(resp_small.data["result"][0]["output_ports"]) == 2

        add_linked_source(2, port_count=3)
        add_linked_source(3, port_count=3)
        with CaptureQueriesContext(connection) as ctx_large:
            resp_large = authenticated_client.get(url)
        assert resp_large.status_code == status.HTTP_200_OK
        assert len(resp_large.data["result"]) == 3
        assert len(ctx_large) == len(ctx_small)

    def test_node_retrieve_query_count_is_constant_with_linked_inputs(
        self,
        authenticated_client,
        organization,
        workspace,
        user,
        graph,
        graph_version,
        dynamic_node_template,
    ):
        child_version, child_inner = _make_linked_subgraph_version(
            organization, workspace, user, dynamic_node_template, "LinkedInputChild"
        )
        src = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.SUBGRAPH,
            name="Producer",
            ref_graph_version=child_version,
        )
        sub_node = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.SUBGRAPH,
            name="Consumer",
            ref_graph_version=child_version,
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=src,
            target_node=sub_node,
        )

        def add_linked_edge(idx: int) -> None:
            ref_out = Port.no_workspace_objects.create(
                node=child_inner,
                key="custom",
                display_name=f"src_{idx}",
                direction=PortDirection.OUTPUT,
            )
            src_port = Port.no_workspace_objects.create(
                node=src,
                key="custom",
                display_name=f"src_{idx}",
                direction=PortDirection.OUTPUT,
                ref_port=ref_out,
            )
            ref_in = Port.no_workspace_objects.create(
                node=child_inner,
                key="custom",
                display_name=f"in_{idx}",
                direction=PortDirection.INPUT,
            )
            dst_port = Port.no_workspace_objects.create(
                node=sub_node,
                key="custom",
                display_name=f"in_{idx}",
                direction=PortDirection.INPUT,
                ref_port=ref_in,
            )
            Edge.no_workspace_objects.create(
                graph_version=graph_version,
                source_port=src_port,
                target_port=dst_port,
            )

        url = reverse(
            "graph-version-node-detail",
            kwargs={
                "pk": graph.id,
                "version_id": graph_version.id,
                "node_id": sub_node.id,
            },
        )

        add_linked_edge(1)
        with CaptureQueriesContext(connection) as ctx_small:
            resp_small = authenticated_client.get(url)
        assert resp_small.status_code == status.HTTP_200_OK
        assert len(resp_small.data["result"]["input_mappings"]) == 1

        add_linked_edge(2)
        add_linked_edge(3)
        add_linked_edge(4)
        with CaptureQueriesContext(connection) as ctx_large:
            resp_large = authenticated_client.get(url)
        assert resp_large.status_code == status.HTTP_200_OK
        assert len(resp_large.data["result"]["input_mappings"]) == 4
        assert len(ctx_large) == len(ctx_small)

    def test_retrieve_version_query_count_is_constant_with_linked_subgraph_ports(
        self,
        authenticated_client,
        organization,
        workspace,
        user,
        graph,
        graph_version,
        dynamic_node_template,
    ):
        child_v1, child_inner_v1 = _make_linked_subgraph_version(
            organization, workspace, user, dynamic_node_template, "DetailChild"
        )
        child_v1.status = GraphVersionStatus.INACTIVE
        child_v1.save(update_fields=["status"])
        child_v2 = GraphVersion.no_workspace_objects.create(
            graph=child_v1.graph,
            version_number=2,
            status=GraphVersionStatus.ACTIVE,
        )
        src = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.SUBGRAPH,
            name="DetailSrc",
            ref_graph_version=child_v2,
        )
        dst = Node.no_workspace_objects.create(
            graph_version=graph_version,
            type=NodeType.SUBGRAPH,
            name="DetailDst",
            ref_graph_version=child_v2,
        )
        NodeConnection.no_workspace_objects.create(
            graph_version=graph_version,
            source_node=src,
            target_node=dst,
        )

        def add_earlier_ref_edge(idx: int) -> None:
            ref_out = Port.no_workspace_objects.create(
                node=child_inner_v1,
                key="custom",
                display_name=f"v1_out_{idx}",
                direction=PortDirection.OUTPUT,
            )
            ref_in = Port.no_workspace_objects.create(
                node=child_inner_v1,
                key="custom",
                display_name=f"v1_in_{idx}",
                direction=PortDirection.INPUT,
            )
            src_port, dst_port = Port.no_workspace_objects.bulk_create(
                [
                    Port(
                        node=src,
                        key="custom",
                        display_name=f"v1_out_{idx}",
                        direction=PortDirection.OUTPUT,
                        ref_port=ref_out,
                    ),
                    Port(
                        node=dst,
                        key="custom",
                        display_name=f"v1_in_{idx}",
                        direction=PortDirection.INPUT,
                        ref_port=ref_in,
                    ),
                ]
            )
            Edge.no_workspace_objects.create(
                graph_version=graph_version,
                source_port=src_port,
                target_port=dst_port,
            )

        url = reverse(
            "graph-version-detail",
            kwargs={"pk": graph.id, "version_id": graph_version.id},
        )

        add_earlier_ref_edge(1)
        with CaptureQueriesContext(connection) as ctx_small:
            resp_small = authenticated_client.get(url)
        assert resp_small.status_code == status.HTTP_200_OK

        add_earlier_ref_edge(2)
        add_earlier_ref_edge(3)
        add_earlier_ref_edge(4)
        with CaptureQueriesContext(connection) as ctx_large:
            resp_large = authenticated_client.get(url)
        assert resp_large.status_code == status.HTTP_200_OK
        assert len(ctx_large) == len(ctx_small)
