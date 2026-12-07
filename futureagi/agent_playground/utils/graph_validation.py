from collections import defaultdict
from collections.abc import Iterable
from typing import Optional
from uuid import UUID

from django.core.exceptions import ValidationError

# Deepest chain of nested subgraph links that is followed before a version
# is treated as unusable.
MAX_REFERENCE_DEPTH = 32

# Fixed text used whenever a referenced graph version may not be used.
REFERENCE_NOT_FOUND_MESSAGE = "Referenced graph version not found"


def validate_version_for_activation(version) -> None:
    """
    Holistic validation of all nodes and ports in a graph version.

    Called before activation (draft/inactive → active) to ensure the
    entire version is consistent. Collects all errors into a single
    ValidationError instead of failing fast.

    Args:
        version: The GraphVersion being activated.

    Raises:
        ValidationError: With a list of all validation errors found.
    """
    from agent_playground.models.node import Node
    from agent_playground.models.port import Port

    errors: list[str] = []

    # Batch-fetch all nodes with related objects needed by _validate_* methods
    nodes = list(
        Node.no_workspace_objects.filter(graph_version=version).select_related(
            "node_template",
            "ref_graph_version",
            "ref_graph_version__graph",
            "graph_version",
            "graph_version__graph",
        )
    )

    # Batch-fetch all ports with related objects needed by _validate_* methods
    ports = list(
        Port.no_workspace_objects.filter(node__graph_version=version).select_related(
            "node",
            "node__node_template",
            "node__ref_graph_version",
            "ref_port",
            "ref_port__node",
        )
    )

    # Check reference scope first. A node whose referenced version (or
    # anything nested in it) may not be used gets one fixed error, and the
    # node and its ports skip the checks that describe the referenced graph.
    unusable_node_ids: set[UUID] = set()
    chain_allowed: dict[UUID, bool] = {}
    for node in nodes:
        ref_version = node.ref_graph_version
        if ref_version is None:
            continue
        if ref_version.id not in chain_allowed:
            chain_allowed[ref_version.id] = can_reference_graph_version(
                node.graph_version.graph, ref_version
            )
        if not chain_allowed[ref_version.id]:
            unusable_node_ids.add(node.id)
            errors.append(f"Node '{node.name}': {REFERENCE_NOT_FOUND_MESSAGE}")

    # Validate each node via clean()
    for node in nodes:
        if node.id in unusable_node_ids:
            continue
        try:
            node.clean()
        except ValidationError as e:
            for msg in e.messages:
                errors.append(f"Node '{node.name}': {msg}")

    # Validate each port via clean()
    for port in ports:
        if port.node_id in unusable_node_ids:
            continue
        try:
            port.clean()
        except ValidationError as e:
            for msg in e.messages:
                errors.append(
                    f"Port '{port.node.name}.{port.key}' ({port.direction}): {msg}"
                )

    if errors:
        raise ValidationError(errors)


def can_reference_graph(owner_graph, ref_graph) -> bool:
    """
    Return whether a subgraph node in ``owner_graph`` may use ``ref_graph``.

    Template graphs are shared and may always be referenced. Any other
    graph must belong to the owner's organization and, when the owner has
    a workspace, to that same workspace.

    Args:
        owner_graph: The Graph whose version contains the subgraph node.
        ref_graph: The Graph of the referenced GraphVersion.

    Returns:
        True if the reference is allowed, False otherwise.
    """
    if owner_graph is None or ref_graph is None:
        return False
    if ref_graph.is_template:
        return True
    if owner_graph.organization_id is None:
        return False
    if ref_graph.organization_id != owner_graph.organization_id:
        return False
    if owner_graph.workspace_id is None:
        return True
    return bool(ref_graph.workspace_id == owner_graph.workspace_id)


def nested_references_allowed(
    version_ids: Iterable[UUID],
    max_depth: int = MAX_REFERENCE_DEPTH,
) -> bool:
    """
    Return whether every subgraph link reachable from ``version_ids`` is
    allowed for the graph that holds it.

    Each link is checked with ``can_reference_graph`` against its immediate
    owner graph, so a chain is only as wide as its narrowest link. Versions
    are visited once (cycle guard), and a chain with more than
    ``max_depth`` levels of links is treated as not allowed.

    Args:
        version_ids: GraphVersion IDs whose nested links should be checked.
        max_depth: Maximum number of link levels to follow.

    Returns:
        True if every reachable link is allowed, False otherwise.
    """
    from agent_playground.models.node import Node

    visited: set[UUID] = set(version_ids)
    frontier: list[UUID] = list(visited)
    depth = 0
    while frontier:
        links = list(
            Node.no_workspace_objects.filter(
                graph_version_id__in=frontier,
                ref_graph_version__isnull=False,
            ).select_related("graph_version__graph", "ref_graph_version__graph")
        )
        if not links:
            return True
        depth += 1
        if depth > max_depth:
            return False
        next_frontier: list[UUID] = []
        for link in links:
            child_version = link.ref_graph_version
            if child_version is None or not can_reference_graph(
                link.graph_version.graph, child_version.graph
            ):
                return False
            if child_version.id not in visited:
                visited.add(child_version.id)
                next_frontier.append(child_version.id)
        frontier = next_frontier
    return True


def can_reference_graph_version(
    owner_graph,
    ref_version,
    max_depth: int = MAX_REFERENCE_DEPTH,
) -> bool:
    """
    Return whether ``owner_graph`` may run ``ref_version`` as a subgraph.

    The direct link must pass ``can_reference_graph`` and so must every
    link nested inside ``ref_version`` (see ``nested_references_allowed``).

    Args:
        owner_graph: The Graph whose version contains the subgraph node.
        ref_version: The referenced GraphVersion (with ``graph`` loaded).
        max_depth: Maximum number of nested link levels to follow.

    Returns:
        True if the referenced version and its nested links may be used.
    """
    if ref_version is None:
        return False
    if not can_reference_graph(owner_graph, ref_version.graph):
        return False
    return nested_references_allowed([ref_version.id], max_depth=max_depth)


def node_reference_unusable(node) -> bool:
    """
    Return whether ``node`` links to a graph version its own graph may not
    use directly.

    Used by responses to decide whether details derived from the
    referenced graph may be shown. Nodes without a reference return False.
    """
    if node is None or node.ref_graph_version_id is None:
        return False
    ref_version = node.ref_graph_version
    if ref_version is None:
        return True
    return not can_reference_graph(node.graph_version.graph, ref_version.graph)


def would_create_graph_reference_cycle(
    source_graph_id: UUID,
    target_graph_id: UUID,
) -> bool:
    """
    Check whether adding a reference from source_graph to target_graph
    would create a cycle in the cross-graph reference DAG.

    Considers ALL non-deleted subgraph nodes across ALL graph versions
    (draft, active, inactive) because a draft could be promoted to active.

    Args:
        source_graph_id: The graph that would contain the new subgraph node.
        target_graph_id: The graph being referenced by the new subgraph node.

    Returns:
        True if the reference would create a cycle, False otherwise.
    """
    if source_graph_id == target_graph_id:
        return True

    from agent_playground.models.node import Node

    refs = Node.no_workspace_objects.filter(
        type="subgraph",
        ref_graph_version__isnull=False,
    ).values_list(
        "graph_version__graph_id",
        "ref_graph_version__graph_id",
    )

    adjacency: dict[UUID, list[UUID]] = defaultdict(list)
    for src, tgt in refs:
        adjacency[src].append(tgt)

    # DFS from target_graph looking for source_graph
    visited: set[UUID] = set()
    stack: list[UUID] = [target_graph_id]
    while stack:
        current = stack.pop()
        if current == source_graph_id:
            return True
        if current in visited:
            continue
        visited.add(current)
        stack.extend(adjacency.get(current, []))

    return False


def would_create_cycle(
    source_node_id: UUID,
    target_node_id: UUID,
    graph_version_id: UUID,
    exclude_edge_id: Optional[UUID] = None,
) -> bool:
    """
    Check whether adding an edge from source_node to target_node would
    create a cycle in the graph.

    Uses DFS reachability: if source_node is reachable from target_node
    via existing edges, then the new edge would close a cycle.

    Args:
        source_node_id: The node the edge originates from.
        target_node_id: The node the edge points to.
        graph_version_id: The GraphVersion to scope the check to.
        exclude_edge_id: Optional edge ID to exclude (for update case).

    Returns:
        True if the edge would create a cycle, False otherwise.
    """
    if source_node_id == target_node_id:
        return True

    from agent_playground.models.edge import Edge

    edges_qs = Edge.no_workspace_objects.filter(graph_version_id=graph_version_id)
    if exclude_edge_id is not None:
        edges_qs = edges_qs.exclude(id=exclude_edge_id)

    adjacency: dict[UUID, list[UUID]] = defaultdict(list)
    for src, tgt in edges_qs.values_list(
        "source_port__node_id", "target_port__node_id"
    ):
        adjacency[src].append(tgt)

    # DFS from target_node looking for source_node
    visited: set[UUID] = set()
    stack: list[UUID] = [target_node_id]
    while stack:
        current = stack.pop()
        if current == source_node_id:
            return True

        # path already visited
        if current in visited:
            continue

        visited.add(current)
        stack.extend(adjacency.get(current, []))

    return False
