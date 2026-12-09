"""Service functions for GraphVersion lifecycle helpers."""

from uuid import UUID

from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion


def resolve_base_version(
    graph: Graph, base_version_id: UUID | None
) -> GraphVersion | None:
    """Return the graph's non-deleted version with this id; None when no id is given."""
    if base_version_id is None:
        return None
    return GraphVersion.no_workspace_objects.get(graph=graph, id=base_version_id)
