"""Branch-not-taken semantics shared by readiness and input collection."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from uuid import UUID

from agent_playground.models import ExecutionData, NodeExecution
from agent_playground.models.choices import NodeExecutionStatus
from agent_playground.templates.conditional import is_conditional_node

if TYPE_CHECKING:
    from agent_playground.models import Node
    from agent_playground.services.engine.analyzer import GraphTopology

# Persisted in NodeExecution.error_message by mark_node_skipped. Readiness
# matches it exactly to tell a benign skip from a failure on the next hop.
BRANCH_NOT_TAKEN_REASON: Final = "Branch not taken"
# What a merge node receives for an input whose branch was not taken.
BRANCH_NOT_TAKEN_VALUE: Final = ""


def is_branch_not_taken_skip(execution: NodeExecution) -> bool:
    return (
        execution.status == NodeExecutionStatus.SKIPPED
        and execution.error_message == BRANCH_NOT_TAKEN_REASON
    )


def branch_dependencies(
    node_id: UUID,
    topology: GraphTopology,
    _memo: dict[UUID, dict[UUID, set[UUID]]] | None = None,
) -> dict[UUID, set[UUID]]:
    """Conditional node id -> the branch (output) port ids this node's inputs flow through."""
    memo: dict[UUID, dict[UUID, set[UUID]]] = {} if _memo is None else _memo
    if node_id in memo:
        return memo[node_id]
    deps: dict[UUID, set[UUID]] = {}
    for port in topology.node_input_ports.get(node_id, []):
        edge = topology.edge_by_target_port.get(port.id)
        source_port = topology.ports.get(edge.source_port_id) if edge else None
        if source_port is None:
            continue
        if is_conditional_node(topology.nodes.get(source_port.node_id)):
            deps.setdefault(source_port.node_id, set()).add(source_port.id)
        for cond_id, port_ids in branch_dependencies(
            source_port.node_id, topology, memo
        ).items():
            deps.setdefault(cond_id, set()).update(port_ids)
    memo[node_id] = deps
    return deps


def on_taken_branches(
    node_id: UUID, topology: GraphTopology, graph_execution_id: UUID
) -> bool:
    """Every conditional this node depends on took a branch the node depends on.

    OR within one conditional (a merge of If and Else runs), AND across
    conditionals (a node needs a live branch of each one it depends on).
    """
    for port_ids in branch_dependencies(node_id, topology).values():
        if not ExecutionData.no_workspace_objects.filter(
            node_execution__graph_execution_id=graph_execution_id,
            node_execution__status=NodeExecutionStatus.SUCCESS,
            port_id__in=port_ids,
        ).exists():
            return False
    return True


def is_dead_input(
    upstream: NodeExecution | None, source_node: Node | None, has_data: bool
) -> bool:
    """The source produced nothing for this input because its branch was not taken.

    Dead when the source was skipped as branch-not-taken, or when it is a
    conditional that succeeded without data on the connected port.
    """
    if upstream is None:
        return False
    if is_branch_not_taken_skip(upstream):
        return True
    return (
        upstream.status == NodeExecutionStatus.SUCCESS
        and not has_data
        and is_conditional_node(source_node)
    )
