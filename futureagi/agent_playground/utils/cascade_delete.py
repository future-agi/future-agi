from __future__ import annotations

from functools import partial
from uuid import UUID

import structlog
from django.db import transaction
from django.utils import timezone

from agent_playground.models import (
    Edge,
    ExecutionData,
    Graph,
    GraphDataset,
    GraphExecution,
    GraphVersion,
    Node,
    NodeConnection,
    NodeExecution,
    Port,
    PromptTemplateNode,
)
from agent_playground.models.choices import GraphExecutionStatus
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.routers import force_primary
from tfc.temporal.agent_playground.client import cancel_graph_execution

logger = structlog.get_logger(__name__)

_FINISHED_STATUSES = (
    GraphExecutionStatus.SUCCESS,
    GraphExecutionStatus.FAILED,
    GraphExecutionStatus.CANCELLED,
)


def cascade_soft_delete_graph(graph: Graph) -> None:
    """
    Cascade soft-delete a graph and all related objects.

    Soft-deletes in order:
    1. Execution data for each node execution
    2. Node executions for each graph execution
    3. Graph executions for each version, including descendant executions
       (module runs of referenced graphs); the referenced graphs' own
       content is kept
    4. Ports for each node
    5. Nodes for each version
    6. Edges and node connections for each version
    7. Prompt-template node links
    8. Graph versions
    9. Linked graph dataset, dataset columns, rows, and cells
    10. The graph itself

    Temporal cancellation of every retired execution is requested after the
    surrounding transaction commits.

    Args:
        graph: The Graph instance to soft-delete.
    """
    # A lagging replica can omit a live version from the cascade.
    versions = GraphVersion.no_workspace_objects.using("default").filter(graph=graph)
    for version in versions:
        cascade_soft_delete_version_content(version)

    cascade_soft_delete_graph_dataset(graph)

    with force_primary():
        graph.delete()


def _cancel_executions(execution_ids: list[UUID]) -> None:
    """Request cancellation after commit; a failed request does not skip later ones."""
    for execution_id in execution_ids:
        try:
            cancel_graph_execution(str(execution_id))
        except Exception:
            logger.exception(
                "Failed to cancel Temporal workflow for execution",
                execution_id=str(execution_id),
            )


def cascade_soft_delete_version_content(
    version: GraphVersion, *, keep_finished_runs: bool = False
) -> None:
    """
    Soft-delete a graph version and all its content
    (executions, node executions, execution data, nodes, ports, edges).

    Requests Temporal cancellation after the deletion transaction commits.

    Args:
        version: The GraphVersion instance to soft-delete.
        keep_finished_runs: Leave the finished executions of the version, with
            their node executions and data, in the execution history of the
            graph, which outlives the version. Their detail reads the content
            deleted here (see ``prefetch_run_version_detail``).
    """
    now = timezone.now()

    executions = GraphExecution.no_workspace_objects.using("default").filter(
        graph_version=version
    )
    if keep_finished_runs:
        executions = executions.exclude(status__in=_FINISHED_STATUSES)
    execution_ids = list(executions.values_list("pk", flat=True))

    # Module runs of referenced graphs are children of these executions.
    seen = set(execution_ids)
    frontier = set(execution_ids)
    while frontier:
        children = set(
            GraphExecution.no_workspace_objects.using("default")
            .filter(parent_node_execution__graph_execution_id__in=frontier)
            .values_list("pk", flat=True)
        )
        frontier = children - seen
        seen |= frontier
    execution_ids = list(seen)
    node_executions = NodeExecution.no_workspace_objects.filter(
        graph_execution_id__in=execution_ids
    )

    ExecutionData.no_workspace_objects.filter(
        node_execution__in=node_executions
    ).update(deleted=True, deleted_at=now)

    node_executions.update(deleted=True, deleted_at=now)
    GraphExecution.no_workspace_objects.using("default").filter(
        pk__in=execution_ids
    ).update(deleted=True, deleted_at=now)

    Edge.no_workspace_objects.filter(graph_version=version).update(
        deleted=True, deleted_at=now
    )
    NodeConnection.no_workspace_objects.filter(graph_version=version).update(
        deleted=True, deleted_at=now
    )

    nodes = Node.no_workspace_objects.filter(graph_version=version)

    PromptTemplateNode.no_workspace_objects.filter(node__in=nodes).update(
        deleted=True, deleted_at=now
    )

    Port.no_workspace_objects.filter(node__in=nodes).update(
        deleted=True, deleted_at=now
    )
    nodes.update(deleted=True, deleted_at=now)

    # The soft-delete calls save(), which validates versions, ports and edges.
    with force_primary():
        version.delete()
    # The content and the version share one deletion time, so a kept run can
    # find the content that was live until then.
    GraphVersion.all_objects.using("default").filter(pk=version.pk).update(
        deleted_at=now
    )
    version.deleted_at = now

    if execution_ids:
        transaction.on_commit(
            partial(_cancel_executions, execution_ids), using="default"
        )


def cascade_soft_delete_graph_dataset(graph: Graph) -> None:
    """
    Soft-delete the graph's linked dataset and table data.
    """
    now = timezone.now()
    graph_datasets = GraphDataset.no_workspace_objects.using("default").filter(
        graph=graph
    )
    dataset_ids = list(graph_datasets.values_list("dataset_id", flat=True))
    if not dataset_ids:
        return

    Cell.no_workspace_objects.filter(dataset_id__in=dataset_ids).update(
        deleted=True, deleted_at=now
    )
    Row.no_workspace_objects.filter(dataset_id__in=dataset_ids).update(
        deleted=True, deleted_at=now
    )
    Column.no_workspace_objects.filter(dataset_id__in=dataset_ids).update(
        deleted=True, deleted_at=now
    )
    Dataset.no_workspace_objects.filter(id__in=dataset_ids).update(
        deleted=True, deleted_at=now
    )
    graph_datasets.update(deleted=True, deleted_at=now)
