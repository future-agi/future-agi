"""Tests for GraphExecutionViewSet."""

import uuid
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    NodeExecutionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.execution_data import ExecutionData
from agent_playground.models.graph import Graph
from agent_playground.models.graph_execution import GraphExecution
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.node_execution import NodeExecution
from agent_playground.models.port import Port

# =============================================================================
# GraphExecution list
# =============================================================================


@pytest.mark.unit
class TestGraphExecutionList:
    """Tests for GET /graphs/<graph_id>/executions/."""

    def test_success_returns_paginated_executions(
        self, authenticated_client, graph, active_graph_version
    ):
        """Create 2 executions, GET → 200, executions has 2 items, metadata present."""
        GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
        )
        GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.FAILED,
        )

        url = reverse("graph-execution-list", kwargs={"graph_id": graph.id})
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert len(result["executions"]) == 2
        assert "metadata" in result
        assert result["metadata"]["total_count"] == 2

    def test_empty_list(self, authenticated_client, graph):
        """Graph with no executions returns 200 with empty list."""
        url = reverse("graph-execution-list", kwargs={"graph_id": graph.id})
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["executions"] == []
        assert result["metadata"]["total_count"] == 0

    def test_pagination_metadata(
        self, authenticated_client, graph, active_graph_version
    ):
        """Pagination metadata is correct."""
        for _ in range(3):
            GraphExecution.no_workspace_objects.create(
                graph_version=active_graph_version,
                status=GraphExecutionStatus.PENDING,
            )

        url = reverse("graph-execution-list", kwargs={"graph_id": graph.id})
        response = authenticated_client.get(url, {"page_size": 2, "page_number": 1})

        assert response.status_code == status.HTTP_200_OK
        metadata = response.data["result"]["metadata"]
        assert metadata["total_count"] == 3
        assert metadata["total_pages"] == 2
        assert metadata["next_page"] == 2
        assert len(response.data["result"]["executions"]) == 2

    def test_ordered_by_newest_first(
        self, authenticated_client, graph, active_graph_version
    ):
        """Results are ordered by created_at descending."""
        older = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
        )
        newer = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.FAILED,
        )

        url = reverse("graph-execution-list", kwargs={"graph_id": graph.id})
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        executions = response.data["result"]["executions"]
        assert executions[0]["id"] == str(newer.id)
        assert executions[1]["id"] == str(older.id)

    def test_child_executions_excluded_from_list(
        self, authenticated_client, graph, active_graph_version, node_template
    ):
        """Child (subgraph) executions should not appear in the list."""
        top_exec = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
        )
        # Create a node and its execution
        node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Subgraph Node",
            config={},
            position={"x": 0, "y": 0},
        )
        node_exec = NodeExecution.no_workspace_objects.create(
            graph_execution=top_exec,
            node=node,
            status=NodeExecutionStatus.SUCCESS,
        )
        # Create a child execution spawned by the subgraph node
        GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            parent_node_execution=node_exec,
            status=GraphExecutionStatus.SUCCESS,
        )

        url = reverse("graph-execution-list", kwargs={"graph_id": graph.id})
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        executions = response.data["result"]["executions"]
        assert len(executions) == 1
        assert executions[0]["id"] == str(top_exec.id)

    def test_unauthenticated(self, api_client, graph):
        """Unauthenticated request returns 401 or 403."""
        url = reverse("graph-execution-list", kwargs={"graph_id": graph.id})
        response = api_client.get(url)
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


# =============================================================================
# GraphExecution retrieve
# =============================================================================


@pytest.mark.unit
class TestGraphExecutionRetrieve:
    """Tests for GET /graphs/<graph_id>/executions/<execution_id>/."""

    def test_success(
        self,
        authenticated_client,
        graph,
        active_graph_version,
        node_template,
    ):
        """Retrieve returns execution detail with nodes and edges."""
        # Create a node with ports on the active version
        node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Exec Node",
            config={},
            position={"x": 0, "y": 0},
        )
        Port.no_workspace_objects.create(
            node=node,
            key="input1",
            display_name="input1",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
            required=True,
        )

        execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
            input_payload={"key": "value"},
        )
        NodeExecution.no_workspace_objects.create(
            graph_execution=execution,
            node=node,
            status=NodeExecutionStatus.SUCCESS,
        )

        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert "nodes" in result
        assert len(result["nodes"]) == 1
        assert result["nodes"][0]["node_execution"] is not None

    def test_non_subgraph_node_has_null_sub_graph(
        self,
        authenticated_client,
        graph,
        active_graph_version,
        node_template,
    ):
        """Atomic nodes have sub_graph=None."""
        node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Atomic Node",
            config={},
            position={"x": 0, "y": 0},
        )
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
        )
        NodeExecution.no_workspace_objects.create(
            graph_execution=execution,
            node=node,
            status=NodeExecutionStatus.SUCCESS,
        )

        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["nodes"][0]["sub_graph"] is None

    @pytest.mark.parametrize(
        "ref_fixture",
        [
            "other_org_active_graph_version",
            "sibling_workspace_active_graph_version",
        ],
    )
    def test_sub_graph_only_for_graphs_the_graph_may_use(
        self,
        request,
        authenticated_client,
        graph,
        active_graph_version,
        active_referenced_graph_version,
        node_template,
        store_reference,
        ref_fixture,
    ):
        """A child run of a graph this graph may not use is not shown, and the
        subgraph node linking to it keeps only its own fields."""
        other_version = request.getfixturevalue(ref_fixture)
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
        )

        inner_ports = {}
        module_ports = {}
        for name, ref_version, port_name in (
            ("Own Subgraph", active_referenced_graph_version, "own_answer"),
            ("Other Subgraph", other_version, "other_answer"),
        ):
            inner_node = Node.no_workspace_objects.create(
                graph_version=ref_version,
                node_template=node_template,
                type=NodeType.ATOMIC,
                name=f"{name} Inner",
                config={},
                position={"x": 0, "y": 0},
            )
            inner_ports[name] = Port.no_workspace_objects.create(
                node=inner_node,
                key="output1",
                display_name="output1",
                direction=PortDirection.OUTPUT,
                data_schema={"type": "string"},
            )
            subgraph_node = Node(
                graph_version=active_graph_version,
                type=NodeType.SUBGRAPH,
                name=name,
                config={},
                position={"x": 0, "y": 0},
            )
            subgraph_node.save(skip_validation=True)
            subgraph_node = store_reference(subgraph_node, ref_version)
            module_ports[name] = Port.no_workspace_objects.create(
                node=subgraph_node,
                key="custom",
                display_name=port_name,
                direction=PortDirection.OUTPUT,
                data_schema={"type": "string", "title": port_name},
                ref_port=inner_ports[name],
            )
            node_exec = NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=subgraph_node,
                status=NodeExecutionStatus.SUCCESS,
            )
            child_exec = GraphExecution.no_workspace_objects.create(
                graph_version=ref_version,
                parent_node_execution=node_exec,
                status=GraphExecutionStatus.SUCCESS,
            )
            NodeExecution.no_workspace_objects.create(
                graph_execution=child_exec,
                node=inner_node,
                status=NodeExecutionStatus.SUCCESS,
            )

        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        nodes = {n["name"]: n for n in response.data["result"]["nodes"]}

        own = nodes["Own Subgraph"]
        assert own["sub_graph"] is not None
        assert own["ref_graph_name"] == active_referenced_graph_version.graph.name
        assert str(own["ref_graph_version_id"]) == str(
            active_referenced_graph_version.id
        )
        assert [p["display_name"] for p in own["ports"]] == ["own_answer"]
        assert own["ports"][0]["data_schema"]["title"] == "own_answer"
        assert str(own["ports"][0]["ref_port_id"]) == str(
            inner_ports["Own Subgraph"].id
        )

        other = nodes["Other Subgraph"]
        assert other["sub_graph"] is None
        assert other["ref_graph_name"] is None
        assert other["ref_graph_id"] is None
        assert other["ref_graph_version_id"] is None
        assert other["input_mappings"] is None
        other_port = module_ports["Other Subgraph"]
        assert len(other["ports"]) == 1
        assert str(other["ports"][0]["id"]) == str(other_port.id)
        assert other["ports"][0]["display_name"] == ""
        assert other["ports"][0]["data_schema"] == {}
        assert other["ports"][0]["default_value"] is None
        assert other["ports"][0]["metadata"] == {}
        assert other["ports"][0]["ref_port_id"] is None
        other_text = str(other)
        assert str(other_version.id) not in other_text
        assert str(inner_ports["Other Subgraph"].id) not in other_text
        assert "other_answer" not in other_text
        assert "Other Subgraph Inner" not in other_text

    def test_detail_hides_run_message_and_payload_keys_of_unusable_link(
        self,
        authenticated_client,
        graph,
        active_graph_version,
        active_referenced_graph_version,
        other_org_active_graph_version,
        store_reference,
    ):
        """A run of a subgraph node whose link may not be used shows no error
        message, and the run's payloads drop the keys of that node's ports.
        A usable link keeps both."""
        payloads = {
            "own_question": "a",
            "other_question": "b",
            "own_answer": "c",
            "other_answer": "d",
        }
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.FAILED,
            input_payload={"own_question": "a", "other_question": "b"},
            output_payload={"own_answer": "c", "other_answer": "d"},
        )
        messages = {}
        for prefix, ref_version in (
            ("own", active_referenced_graph_version),
            ("other", other_org_active_graph_version),
        ):
            node = Node(
                graph_version=active_graph_version,
                type=NodeType.SUBGRAPH,
                name=f"{prefix} subgraph",
                config={},
                position={"x": 0, "y": 0},
            )
            node.save(skip_validation=True)
            node = store_reference(node, ref_version)
            ports = [
                Port.no_workspace_objects.create(
                    node=node,
                    key="custom",
                    display_name=f"{prefix}_{label}",
                    direction=direction,
                    data_schema={"type": "string"},
                )
                for direction, label in (
                    (PortDirection.INPUT, "question"),
                    (PortDirection.OUTPUT, "answer"),
                )
            ]
            messages[prefix] = f"Inner run of {ref_version.graph.name} failed"
            run = NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=node,
                status=NodeExecutionStatus.FAILED,
                error_message=messages[prefix],
            )
            # The run's payload keys are shown only with the port data the
            # run recorded under them.
            for port in ports:
                ExecutionData.no_workspace_objects.create(
                    node_execution=run,
                    port=port,
                    payload=payloads[port.display_name],
                )

        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["input_payload"] == {"own_question": "a"}
        assert result["output_payload"] == {"own_answer": "c"}
        nodes = {n["name"]: n for n in result["nodes"]}
        own_run = nodes["own subgraph"]["node_execution"]
        other_run = nodes["other subgraph"]["node_execution"]
        assert own_run["error_message"] == messages["own"]
        assert other_run["error_message"] is None
        content = response.content.decode()
        assert other_org_active_graph_version.graph.name not in content
        assert "other_answer" not in content

    def test_not_found_random_execution_id(self, authenticated_client, graph):
        """404 when execution_id doesn't exist."""
        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": uuid.uuid4()},
        )
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_not_found_graph_mismatch(
        self,
        authenticated_client,
        graph,
        active_graph_version,
        organization,
        workspace,
        user,
    ):
        """404 when graph_id doesn't match the execution's graph."""
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.PENDING,
        )
        from agent_playground.models.graph import Graph

        other_graph = Graph.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            name="Other Graph",
            created_by=user,
        )

        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": other_graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_unauthenticated(self, api_client, graph):
        """403 when not authenticated."""
        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": uuid.uuid4()},
        )
        response = api_client.get(url)
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_graph_execution_node_connections_empty_when_no_connections(
        self, authenticated_client, graph, active_graph_version, node_template, user
    ):
        """Graph execution returns empty node_connections at the top level when none exist."""
        node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Isolated Node",
            config={},
            position={"x": 0, "y": 0},
        )

        execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
            input_payload={"test": "data"},
            output_payload={"result": "success"},
        )

        NodeExecution.no_workspace_objects.create(
            graph_execution=execution,
            node=node,
            status=NodeExecutionStatus.SUCCESS,
        )

        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert "node_connections" in result
        assert result["node_connections"] == []

    def test_graph_execution_node_connections_at_top_level(
        self, authenticated_client, graph, active_graph_version, node_template, user
    ):
        """Graph execution returns node_connections at the top level of the response."""
        # Create three nodes: A -> B -> C
        node_a = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Node A",
            config={},
            position={"x": 0, "y": 0},
        )
        node_b = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Node B",
            config={},
            position={"x": 100, "y": 0},
        )
        node_c = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Node C",
            config={},
            position={"x": 200, "y": 0},
        )

        # Create connections: A -> B -> C
        nc_ab = NodeConnection.no_workspace_objects.create(
            graph_version=active_graph_version,
            source_node=node_a,
            target_node=node_b,
        )
        nc_bc = NodeConnection.no_workspace_objects.create(
            graph_version=active_graph_version,
            source_node=node_b,
            target_node=node_c,
        )

        execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
            input_payload={"test": "data"},
        )

        for node in [node_a, node_b, node_c]:
            NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=node,
                status=NodeExecutionStatus.SUCCESS,
            )

        url = reverse(
            "graph-execution-detail",
            kwargs={"graph_id": graph.id, "execution_id": execution.id},
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]

        # node_connections should be at the top level, not inside nodes
        assert "node_connections" in result
        assert len(result["node_connections"]) == 2

        connections_by_id = {str(nc["id"]): nc for nc in result["node_connections"]}

        # Verify A -> B connection
        ab = connections_by_id[str(nc_ab.id)]
        assert str(ab["source_node_id"]) == str(node_a.id)
        assert str(ab["target_node_id"]) == str(node_b.id)

        # Verify B -> C connection
        bc = connections_by_id[str(nc_bc.id)]
        assert str(bc["source_node_id"]) == str(node_b.id)
        assert str(bc["target_node_id"]) == str(node_c.id)

        # Verify nodes do NOT have node_connections
        for node_data in result["nodes"]:
            assert "node_connections" not in node_data


# =============================================================================
# Node execution detail
# =============================================================================


@pytest.mark.unit
class TestNodeExecutionDetail:
    """Tests for GET /executions/<execution_id>/nodes/<node_execution_id>/."""

    def _create_execution_with_data(self, active_graph_version, node_template):
        """Helper to create an execution with input/output execution data."""
        node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Detail Node",
            config={},
            position={"x": 0, "y": 0},
        )
        input_port = Port.no_workspace_objects.create(
            node=node,
            key="input1",
            display_name="input1",
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
            required=True,
        )
        output_port = Port.no_workspace_objects.create(
            node=node,
            key="output1",
            display_name="output1",
            direction=PortDirection.OUTPUT,
            data_schema={"type": "string"},
            required=True,
        )

        now = timezone.now()
        graph_execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
        )
        node_execution = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution,
            node=node,
            status=NodeExecutionStatus.SUCCESS,
            started_at=now - timedelta(seconds=5),
            completed_at=now,
        )
        ExecutionData.no_workspace_objects.create(
            node_execution=node_execution,
            port=input_port,
            payload="input value",
        )
        ExecutionData.no_workspace_objects.create(
            node_execution=node_execution,
            port=output_port,
            payload="output value",
        )
        return graph_execution, node_execution

    def test_success_with_inputs_and_outputs(
        self, authenticated_client, active_graph_version, node_template
    ):
        """Returns inputs and outputs grouped by port direction."""
        graph_exec, node_exec = self._create_execution_with_data(
            active_graph_version, node_template
        )

        url = reverse(
            "graph-node-execution-detail",
            kwargs={
                "execution_id": graph_exec.id,
                "node_execution_id": node_exec.id,
            },
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert len(result["inputs"]) == 1
        assert len(result["outputs"]) == 1
        assert result["inputs"][0]["port_direction"] == "input"
        assert result["outputs"][0]["port_direction"] == "output"

    def test_names_template_and_ports_from_the_run(
        self, authenticated_client, active_graph_version, node_template
    ):
        """The run carries the template name and port names; no canvas lookup."""
        graph_exec, node_exec = self._create_execution_with_data(
            active_graph_version, node_template
        )

        url = reverse(
            "graph-node-execution-detail",
            kwargs={
                "execution_id": graph_exec.id,
                "node_execution_id": node_exec.id,
            },
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["node_template_name"] == "test_template"
        assert result["inputs"][0]["port_display_name"] == "input1"
        assert result["outputs"][0]["port_display_name"] == "output1"

    def test_duration_calculated(
        self, authenticated_client, active_graph_version, node_template
    ):
        """Duration is computed when both timestamps are present."""
        graph_exec, node_exec = self._create_execution_with_data(
            active_graph_version, node_template
        )

        url = reverse(
            "graph-node-execution-detail",
            kwargs={
                "execution_id": graph_exec.id,
                "node_execution_id": node_exec.id,
            },
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        duration = response.data["result"]["duration_seconds"]
        assert duration is not None
        assert duration == pytest.approx(5.0, abs=0.1)

    def test_duration_none_without_timestamps(
        self, authenticated_client, active_graph_version, node_template
    ):
        """Duration is None when timestamps are missing."""
        node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="No-ts Node",
            config={},
            position={"x": 0, "y": 0},
        )
        graph_execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.RUNNING,
        )
        node_execution = NodeExecution.no_workspace_objects.create(
            graph_execution=graph_execution,
            node=node,
            status=NodeExecutionStatus.PENDING,
        )

        url = reverse(
            "graph-node-execution-detail",
            kwargs={
                "execution_id": graph_execution.id,
                "node_execution_id": node_execution.id,
            },
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["duration_seconds"] is None

    def test_not_found_execution(self, authenticated_client):
        """404 when execution doesn't exist."""
        url = reverse(
            "graph-node-execution-detail",
            kwargs={
                "execution_id": uuid.uuid4(),
                "node_execution_id": uuid.uuid4(),
            },
        )
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_not_found_node_execution(self, authenticated_client, active_graph_version):
        """404 when node_execution doesn't exist for the given execution."""
        graph_execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
        )

        url = reverse(
            "graph-node-execution-detail",
            kwargs={
                "execution_id": graph_execution.id,
                "node_execution_id": uuid.uuid4(),
            },
        )
        response = authenticated_client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_success_for_child_execution(
        self, authenticated_client, active_graph_version, node_template
    ):
        """node_detail returns 200 when execution_id is a child (subgraph) execution."""
        # Create a separate graph + active version for the subgraph reference
        ref_graph = Graph.no_workspace_objects.create(
            organization=active_graph_version.graph.organization,
            workspace=active_graph_version.graph.workspace,
            name="Referenced Graph",
            created_by=active_graph_version.graph.created_by,
        )
        ref_graph_version = GraphVersion.no_workspace_objects.create(
            graph=ref_graph,
            version_number=1,
            status=GraphVersionStatus.ACTIVE,
            tags=[],
        )

        # Create a top-level execution and a node execution that spawns a subgraph
        top_exec = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.SUCCESS,
        )
        parent_node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            ref_graph_version=ref_graph_version,
            type=NodeType.SUBGRAPH,
            name="Subgraph Node",
            config={},
            position={"x": 0, "y": 0},
        )
        parent_node_exec = NodeExecution.no_workspace_objects.create(
            graph_execution=top_exec,
            node=parent_node,
            status=NodeExecutionStatus.SUCCESS,
        )

        # Create the child execution (has parent_node_execution set)
        child_exec = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            parent_node_execution=parent_node_exec,
            status=GraphExecutionStatus.SUCCESS,
        )

        # Create a node and node execution inside the child execution
        child_node = Node.no_workspace_objects.create(
            graph_version=active_graph_version,
            node_template=node_template,
            type=NodeType.ATOMIC,
            name="Inner Node",
            config={},
            position={"x": 0, "y": 0},
        )
        child_node_exec = NodeExecution.no_workspace_objects.create(
            graph_execution=child_exec,
            node=child_node,
            status=NodeExecutionStatus.SUCCESS,
        )

        url = reverse(
            "graph-node-execution-detail",
            kwargs={
                "execution_id": child_exec.id,
                "node_execution_id": child_node_exec.id,
            },
        )
        response = authenticated_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert str(result["node_execution_id"]) == str(child_node_exec.id)
        assert result["node_name"] == "Inner Node"

    def test_run_of_unusable_link_shows_no_payloads_or_message(
        self,
        authenticated_client,
        active_graph_version,
        active_referenced_graph_version,
        other_org_active_graph_version,
        store_reference,
    ):
        """A node run whose link may not be used shows no payloads,
        validation errors or error message. A usable link shows all three."""
        execution = GraphExecution.no_workspace_objects.create(
            graph_version=active_graph_version,
            status=GraphExecutionStatus.FAILED,
        )
        runs = {}
        for prefix, ref_version in (
            ("own", active_referenced_graph_version),
            ("other", other_org_active_graph_version),
        ):
            node = Node(
                graph_version=active_graph_version,
                type=NodeType.SUBGRAPH,
                name=f"{prefix} subgraph",
                config={},
                position={"x": 0, "y": 0},
            )
            node.save(skip_validation=True)
            node = store_reference(node, ref_version)
            port = Port.no_workspace_objects.create(
                node=node,
                key="custom",
                display_name="answer",
                direction=PortDirection.OUTPUT,
                data_schema={"type": "string"},
            )
            runs[prefix] = NodeExecution.no_workspace_objects.create(
                graph_execution=execution,
                node=node,
                status=NodeExecutionStatus.FAILED,
                error_message=f"GraphVersion not found: {ref_version.id}",
            )
            # An integer fails the string schema, so validation errors are set.
            ExecutionData.no_workspace_objects.create(
                node_execution=runs[prefix],
                port=port,
                payload=123,
            )

        results = {}
        for prefix, run in runs.items():
            url = reverse(
                "graph-node-execution-detail",
                kwargs={"execution_id": execution.id, "node_execution_id": run.id},
            )
            response = authenticated_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            results[prefix] = response

        own = results["own"].data["result"]
        assert own["error_message"] == runs["own"].error_message
        assert own["outputs"][0]["payload"] == 123
        assert own["outputs"][0]["validation_errors"] is not None

        other = results["other"].data["result"]
        assert other["error_message"] is None
        assert other["outputs"][0]["payload"] is None
        assert other["outputs"][0]["validation_errors"] is None
        assert other["node_name"] == "other subgraph"
        other_text = results["other"].content.decode()
        assert str(other_org_active_graph_version.id) not in other_text

    def test_unauthenticated(self, api_client):
        """403/401 when not authenticated."""
        url = reverse(
            "graph-node-execution-detail",
            kwargs={
                "execution_id": uuid.uuid4(),
                "node_execution_id": uuid.uuid4(),
            },
        )
        response = api_client.get(url)
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
