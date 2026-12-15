"""Tests for cascade soft-delete utilities."""

from unittest.mock import patch

import pytest
from django.db import OperationalError, transaction

from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    NodeExecutionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.edge import Edge
from agent_playground.models.execution_data import ExecutionData
from agent_playground.models.graph import Graph
from agent_playground.models.graph_dataset import GraphDataset
from agent_playground.models.graph_execution import GraphExecution
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.node_execution import NodeExecution
from agent_playground.models.port import Port
from agent_playground.models.prompt_template_node import PromptTemplateNode
from agent_playground.utils.cascade_delete import (
    cascade_soft_delete_graph,
    cascade_soft_delete_version_content,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401

_CANCEL_EXECUTION = "agent_playground.utils.cascade_delete.cancel_graph_execution"


@pytest.fixture
def graph_with_content(graph, graph_version, node_template):
    """Create a graph with versions, nodes, ports, and edges.

    Uses existing graph and graph_version fixtures.
    """
    # Update version to active
    graph_version.status = GraphVersionStatus.ACTIVE
    graph_version.save()

    # Create nodes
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

    # Create ports (use valid STRICT template keys)
    port1_out = Port.no_workspace_objects.create(
        node=node1,
        key="output1",
        display_name="output1",
        direction=PortDirection.OUTPUT,
    )
    port2_in = Port.no_workspace_objects.create(
        node=node2,
        key="input1",
        display_name="input1",
        direction=PortDirection.INPUT,
    )

    NodeConnection.no_workspace_objects.create(
        graph_version=graph_version,
        source_node=node1,
        target_node=node2,
    )

    # Create edge
    edge = Edge.no_workspace_objects.create(
        graph_version=graph_version,
        source_port=port1_out,
        target_port=port2_in,
    )

    return {
        "graph": graph,
        "version": graph_version,
        "nodes": [node1, node2],
        "ports": [port1_out, port2_in],
        "edge": edge,
    }


@pytest.fixture
def graph_with_executions(graph_with_content):
    """Add executions to the graph."""
    version = graph_with_content["version"]
    node1 = graph_with_content["nodes"][0]
    port1_out = graph_with_content["ports"][0]

    # Create graph execution
    graph_execution = GraphExecution.no_workspace_objects.create(
        graph_version=version,
        status=GraphExecutionStatus.SUCCESS,
    )

    # Create node execution
    node_execution = NodeExecution.no_workspace_objects.create(
        graph_execution=graph_execution,
        node=node1,
        status=NodeExecutionStatus.SUCCESS,
    )

    # Create execution data
    execution_data = ExecutionData.no_workspace_objects.create(
        node_execution=node_execution,
        node=node1,
        port=port1_out,
        payload={"result": "test"},
    )

    graph_with_content["graph_execution"] = graph_execution
    graph_with_content["node_execution"] = node_execution
    graph_with_content["execution_data"] = execution_data

    return graph_with_content


class TestCascadeSoftDeleteGraph:
    """Tests for cascade_soft_delete_graph function."""

    def test_soft_deletes_graph(self, graph_with_content):
        """Test that the graph itself is soft-deleted."""
        graph = graph_with_content["graph"]

        cascade_soft_delete_graph(graph)

        graph.refresh_from_db()
        assert graph.deleted is True

    def test_soft_deletes_versions(self, graph_with_content):
        """Test that all versions are soft-deleted."""
        graph = graph_with_content["graph"]
        version = graph_with_content["version"]

        cascade_soft_delete_graph(graph)

        # Check version is soft-deleted (not visible in regular managers)
        assert GraphVersion.objects.filter(id=version.id).exists() is False
        assert GraphVersion.no_workspace_objects.filter(id=version.id).exists() is False
        # But still exists in database (all_objects includes deleted)
        assert GraphVersion.all_objects.filter(id=version.id).exists() is True

        version.refresh_from_db()
        assert version.deleted is True

    def test_soft_deletes_nodes(self, graph_with_content):
        """Test that all nodes are soft-deleted."""
        graph = graph_with_content["graph"]
        nodes = graph_with_content["nodes"]

        cascade_soft_delete_graph(graph)

        for node in nodes:
            node.refresh_from_db()
            assert node.deleted is True

    def test_soft_deletes_ports(self, graph_with_content):
        """Test that all ports are soft-deleted."""
        graph = graph_with_content["graph"]
        ports = graph_with_content["ports"]

        cascade_soft_delete_graph(graph)

        for port in ports:
            port.refresh_from_db()
            assert port.deleted is True

    def test_soft_deletes_edges(self, graph_with_content):
        """Test that all edges are soft-deleted."""
        graph = graph_with_content["graph"]
        edge = graph_with_content["edge"]

        cascade_soft_delete_graph(graph)

        edge.refresh_from_db()
        assert edge.deleted is True

    def test_soft_deletes_prompt_template_nodes(
        self, graph_with_content, prompt_template_node
    ):
        """Test that prompt-template node links are soft-deleted."""
        graph = graph_with_content["graph"]

        cascade_soft_delete_graph(graph)

        prompt_template_node.refresh_from_db()
        assert prompt_template_node.deleted is True
        assert not PromptTemplateNode.no_workspace_objects.filter(
            id=prompt_template_node.id
        ).exists()

    def test_soft_deletes_graph_dataset(
        self, graph_with_content, graph_dataset, dataset_columns, dataset_row_with_cells
    ):
        """Test that the linked dataset and table data are soft-deleted."""
        graph = graph_with_content["graph"]
        dataset = graph_dataset.dataset
        row, cells = dataset_row_with_cells

        cascade_soft_delete_graph(graph)

        graph_dataset.refresh_from_db()
        dataset.refresh_from_db()
        row.refresh_from_db()
        for column in dataset_columns:
            column.refresh_from_db()
        for cell in cells:
            cell.refresh_from_db()

        assert graph_dataset.deleted is True
        assert dataset.deleted is True
        assert row.deleted is True
        assert all(column.deleted for column in dataset_columns)
        assert all(cell.deleted for cell in cells)
        assert not GraphDataset.no_workspace_objects.filter(
            id=graph_dataset.id
        ).exists()
        assert not Dataset.no_workspace_objects.filter(id=dataset.id).exists()
        assert not Row.no_workspace_objects.filter(id=row.id).exists()
        assert not Column.no_workspace_objects.filter(
            id__in=[column.id for column in dataset_columns]
        ).exists()
        assert not Cell.no_workspace_objects.filter(
            id__in=[cell.id for cell in cells]
        ).exists()

    def test_soft_deletes_executions(self, graph_with_executions):
        """Test that all executions are soft-deleted."""
        graph = graph_with_executions["graph"]
        graph_execution = graph_with_executions["graph_execution"]
        node_execution = graph_with_executions["node_execution"]
        execution_data = graph_with_executions["execution_data"]

        cascade_soft_delete_graph(graph)

        graph_execution.refresh_from_db()
        assert graph_execution.deleted is True

        node_execution.refresh_from_db()
        assert node_execution.deleted is True

        execution_data.refresh_from_db()
        assert execution_data.deleted is True


@pytest.mark.django_db(transaction=True)
def test_cascade_deletes_writer_only_dataset_link_and_contents(
    graph,
    dataset,
    dataset_columns,
    dataset_row_with_cells,
    lagging_replica,  # noqa: F811
    settings,
):
    settings.READ_REPLICA_OPT_IN = ["GraphDataset"]
    lagging_replica.freeze()
    link = GraphDataset.no_workspace_objects.create(graph=graph, dataset=dataset)
    assert not GraphDataset.no_workspace_objects.filter(pk=link.pk).exists()

    with transaction.atomic():
        cascade_soft_delete_graph(graph)

    row, cells = dataset_row_with_cells
    for instance in (link, dataset, row, *dataset_columns, *cells):
        instance.refresh_from_db(using="default")
        assert instance.deleted


@pytest.mark.django_db(transaction=True)
def test_cascade_validates_connected_outputs_on_writer(
    graph_version,
    edge,
    second_node_output_port,
    lagging_replica,  # noqa: F811
    settings,
):
    # Only the second output is exposed, so sharing its name is valid.
    assert edge.source_port.display_name == second_node_output_port.display_name
    settings.READ_REPLICA_OPT_IN = ["Port"]
    lagging_replica.freeze()
    with transaction.atomic():
        cascade_soft_delete_version_content(graph_version)

    graph_version.refresh_from_db(using="default")
    assert graph_version.deleted


@pytest.mark.django_db(transaction=True)
def test_cascade_cancels_writer_only_execution_after_commit(
    graph,
    active_graph_version,
    lagging_replica,  # noqa: F811
    settings,
):
    settings.READ_REPLICA_OPT_IN = ["GraphExecution"]
    lagging_replica.freeze()
    execution = GraphExecution.no_workspace_objects.create(
        graph_version=active_graph_version, status=GraphExecutionStatus.RUNNING
    )
    assert not GraphExecution.no_workspace_objects.filter(pk=execution.pk).exists()

    with patch(_CANCEL_EXECUTION) as cancel:
        with transaction.atomic():
            cascade_soft_delete_graph(graph)
            cancel.assert_not_called()
        cancel.assert_called_once_with(str(execution.pk))
    execution.refresh_from_db(using="default")
    assert execution.deleted


@pytest.mark.django_db(transaction=True)
def test_rolled_back_graph_delete_does_not_cancel_execution(
    graph, running_graph_execution
):
    with patch(_CANCEL_EXECUTION) as cancel:
        with transaction.atomic():
            cascade_soft_delete_graph(graph)
            transaction.set_rollback(True)
        cancel.assert_not_called()
    running_graph_execution.refresh_from_db(using="default")
    assert not running_graph_execution.deleted


@pytest.mark.django_db(transaction=True)
def test_cascade_retires_descendant_executions_of_referenced_graph(
    graph,
    graph_execution,
    node_execution,
    active_referenced_graph_version,
    node_template,
):
    ref_node = Node.no_workspace_objects.create(
        graph_version=active_referenced_graph_version,
        type=NodeType.ATOMIC,
        name="Referenced Node",
        node_template=node_template,
    )
    child = GraphExecution.no_workspace_objects.create(
        graph_version=active_referenced_graph_version,
        status=GraphExecutionStatus.RUNNING,
        parent_node_execution=node_execution,
    )
    child_node_execution = NodeExecution.no_workspace_objects.create(
        graph_execution=child, node=ref_node, status=NodeExecutionStatus.RUNNING
    )
    grandchild = GraphExecution.no_workspace_objects.create(
        graph_version=active_referenced_graph_version,
        status=GraphExecutionStatus.RUNNING,
        parent_node_execution=child_node_execution,
    )
    grandchild_node_execution = NodeExecution.no_workspace_objects.create(
        graph_execution=grandchild, node=ref_node, status=NodeExecutionStatus.RUNNING
    )
    unrelated = GraphExecution.no_workspace_objects.create(
        graph_version=active_referenced_graph_version,
        status=GraphExecutionStatus.RUNNING,
    )

    with patch(_CANCEL_EXECUTION) as cancel:
        with transaction.atomic():
            cascade_soft_delete_graph(graph)
            cancel.assert_not_called()

    cancelled = {call.args[0] for call in cancel.call_args_list}
    assert cancelled == {
        str(graph_execution.pk),
        str(child.pk),
        str(grandchild.pk),
    }
    for row in (
        graph_execution,
        node_execution,
        child,
        child_node_execution,
        grandchild,
        grandchild_node_execution,
    ):
        row.refresh_from_db(using="default")
        assert row.deleted
    for row in (active_referenced_graph_version, ref_node, unrelated):
        row.refresh_from_db(using="default")
        assert not row.deleted


class TestCascadeSoftDeleteVersionContent:
    """Tests for cascade_soft_delete_version_content function."""

    def test_soft_deletes_version_and_nodes(self, graph_with_content):
        """Test that the version and its nodes are soft-deleted."""
        version = graph_with_content["version"]
        nodes = graph_with_content["nodes"]

        cascade_soft_delete_version_content(version)

        # Version should be soft-deleted
        version.refresh_from_db()
        assert version.deleted is True

        # Nodes should be soft-deleted
        for node in nodes:
            node.refresh_from_db()
            assert node.deleted is True

    def test_soft_deletes_ports(self, graph_with_content):
        """Test that ports are soft-deleted."""
        version = graph_with_content["version"]
        ports = graph_with_content["ports"]

        cascade_soft_delete_version_content(version)

        for port in ports:
            port.refresh_from_db()
            assert port.deleted is True

    def test_soft_deletes_edges(self, graph_with_content):
        """Test that edges are soft-deleted."""
        version = graph_with_content["version"]
        edge = graph_with_content["edge"]

        cascade_soft_delete_version_content(version)

        edge.refresh_from_db()
        assert edge.deleted is True

    def test_soft_deletes_executions(self, graph_with_executions):
        """Test that executions and their contents are soft-deleted."""
        version = graph_with_executions["version"]
        graph_execution = graph_with_executions["graph_execution"]
        node_execution = graph_with_executions["node_execution"]
        execution_data = graph_with_executions["execution_data"]

        cascade_soft_delete_version_content(version)

        graph_execution.refresh_from_db()
        assert graph_execution.deleted is True

        node_execution.refresh_from_db()
        assert node_execution.deleted is True

        execution_data.refresh_from_db()
        assert execution_data.deleted is True


CANCEL_MOCK_PATH = "agent_playground.utils.cascade_delete.cancel_graph_execution"


def _delete_graph(data):
    cascade_soft_delete_graph(data["graph"])


def _delete_version(data):
    cascade_soft_delete_version_content(data["version"])


@pytest.fixture
def two_executions(graph_with_executions):
    """Add a second, running execution to the version."""
    second = GraphExecution.no_workspace_objects.create(
        graph_version=graph_with_executions["version"],
        status=GraphExecutionStatus.RUNNING,
    )
    graph_with_executions["executions"] = [
        graph_with_executions["graph_execution"],
        second,
    ]
    return graph_with_executions


@pytest.mark.parametrize(
    "delete", [_delete_graph, _delete_version], ids=["graph", "version"]
)
class TestCascadeDeleteCancelsWorkflowsAfterCommit:
    """Temporal cancels run only once the delete transaction commits."""

    def test_rolled_back_delete_does_not_cancel_workflows(
        self, two_executions, delete, django_capture_on_commit_callbacks
    ):
        """A delete aborted after its cascade cancels nothing; rows stay live."""
        with (
            patch(CANCEL_MOCK_PATH) as mock_cancel,
            django_capture_on_commit_callbacks(execute=True),
            pytest.raises(OperationalError),
            transaction.atomic(),
        ):
            delete(two_executions)
            # Not issued inside the delete transaction.
            mock_cancel.assert_not_called()
            raise OperationalError("deadlock detected")

        mock_cancel.assert_not_called()
        version = two_executions["version"]
        version.refresh_from_db()
        assert version.deleted is False
        for execution in two_executions["executions"]:
            execution.refresh_from_db()
            assert execution.deleted is False

    def test_committed_delete_cancels_each_workflow_once_after_commit(
        self, two_executions, delete, django_capture_on_commit_callbacks
    ):
        """Each execution's workflow is cancelled exactly once, after commit."""
        expected = sorted(str(e.id) for e in two_executions["executions"])

        with (
            patch(CANCEL_MOCK_PATH) as mock_cancel,
            django_capture_on_commit_callbacks(execute=True),
        ):
            delete(two_executions)
            mock_cancel.assert_not_called()

        assert mock_cancel.call_count == len(expected)
        cancelled = sorted(call.args[0] for call in mock_cancel.call_args_list)
        assert cancelled == expected

    def test_failed_cancel_is_logged_not_raised(
        self, two_executions, delete, django_capture_on_commit_callbacks
    ):
        """A failing cancel does not fail the delete or skip later cancels."""
        with (
            patch(
                CANCEL_MOCK_PATH, side_effect=[RuntimeError("unreachable"), True]
            ) as mock_cancel,
            patch("agent_playground.utils.cascade_delete.logger") as mock_logger,
            django_capture_on_commit_callbacks(execute=True),
        ):
            delete(two_executions)

        assert mock_cancel.call_count == 2
        failed_id = mock_cancel.call_args_list[0].args[0]
        mock_logger.exception.assert_called_once()
        assert mock_logger.exception.call_args.kwargs["execution_id"] == failed_id
        version = two_executions["version"]
        version.refresh_from_db()
        assert version.deleted is True
