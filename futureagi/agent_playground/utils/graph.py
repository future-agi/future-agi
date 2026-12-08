from django.db.models import Count, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce

from agent_playground.models.choices import GraphVersionStatus, PortDirection
from agent_playground.models.edge import Edge
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.port import Port
from agent_playground.utils.graph_validation import (
    can_reference_graph_version,
    nested_references_allowed,
)


def get_exposed_ports_for_versions(version_ids: list) -> dict:
    """
    Get exposed (unconnected) ports for a list of graph version IDs.

    Exposed ports are:
    - Input ports with no incoming edges (entry points)
    - Output ports with no outgoing edges (exit points)

    Ports of a subgraph node mirror the graph version that node links to.
    They are left out unless the node's own graph may use that version,
    including every link nested inside it (``can_reference_graph_version``).

    Returns a dict mapping version_id -> list of port dicts.

    Executes 2 queries:
    1. All ports for the given versions
    2. All edges for the given versions (to determine connected ports)
    plus the nested-link lookups for each distinct subgraph link that has
    an exposed port.
    """
    if not version_ids:
        return {}

    all_ports = list(
        Port.no_workspace_objects.filter(node__graph_version_id__in=version_ids)
        .select_related(
            "node__graph_version__graph",
            "node__ref_graph_version__graph",
        )
        .order_by("node__name", "key")
    )

    if not all_ports:
        return {}

    connected_input_port_ids = set()
    connected_output_port_ids = set()
    for source_id, target_id in Edge.no_workspace_objects.filter(
        graph_version_id__in=version_ids
    ).values_list("source_port_id", "target_port_id"):
        connected_output_port_ids.add(source_id)
        connected_input_port_ids.add(target_id)

    link_usable: dict = {}

    def _node_link_usable(node) -> bool:
        if node.ref_graph_version_id is None:
            return True
        owner_graph = node.graph_version.graph
        link = (owner_graph.id, node.ref_graph_version_id)
        if link not in link_usable:
            link_usable[link] = can_reference_graph_version(
                owner_graph, node.ref_graph_version
            )
        return link_usable[link]

    result: dict = {}
    for port in all_ports:
        is_unconnected_input = (
            port.direction == PortDirection.INPUT
            and port.id not in connected_input_port_ids
        )
        is_unconnected_output = (
            port.direction == PortDirection.OUTPUT
            and port.id not in connected_output_port_ids
        )

        if is_unconnected_input or is_unconnected_output:
            if not _node_link_usable(port.node):
                continue
            version_id = port.node.graph_version_id
            bucket = result.setdefault(version_id, {"seen": set(), "ports": []})
            if port.display_name not in bucket["seen"]:
                bucket["seen"].add(port.display_name)
                bucket["ports"].append(
                    {
                        "id": port.id,
                        "display_name": port.display_name,
                        "direction": port.direction,
                        "data_schema": port.data_schema,
                        "required": port.required,
                        "default_value": port.default_value,
                        "metadata": port.metadata,
                    }
                )

    return {vid: data["ports"] for vid, data in result.items()}


def get_global_variable_names_for_versions(version_ids: list) -> dict:
    """
    Get global variable names (exposed input port display_names) per version.

    Uses ``get_exposed_ports_for_versions``, so ports of subgraph nodes whose
    link may not be used by their graph are not listed.
    """
    exposed = get_exposed_ports_for_versions(version_ids)
    return {
        vid: [p["display_name"] for p in ports if p["direction"] == PortDirection.INPUT]
        for vid, ports in exposed.items()
    }


def get_versions_with_allowed_links(version_ids: list) -> set:
    """
    Return the IDs in ``version_ids`` whose subgraph links, including every
    link nested inside them, are allowed for the graph that holds each link.

    Versions without subgraph links are returned after one query; only
    versions that hold links are followed with ``nested_references_allowed``.
    """
    if not version_ids:
        return set()

    linked_version_ids = set(
        Node.no_workspace_objects.filter(
            graph_version_id__in=version_ids,
            ref_graph_version__isnull=False,
        ).values_list("graph_version_id", flat=True)
    )
    return {
        version_id
        for version_id in version_ids
        if version_id not in linked_version_ids
        or nested_references_allowed([version_id])
    }


def annotate_graph_list_fields(queryset):
    """Annotate a Graph queryset with latest version fields for GraphListSerializer."""
    latest_version_sq = GraphVersion.no_workspace_objects.filter(
        graph=OuterRef("pk"),
    ).order_by("-version_number")

    return queryset.annotate(
        _active_version_id=Subquery(latest_version_sq.values("id")[:1]),
        _active_version_number=Subquery(latest_version_sq.values("version_number")[:1]),
        _node_count=Coalesce(
            Subquery(
                latest_version_sq.annotate(
                    _nc=Count("nodes", filter=Q(nodes__deleted=False))
                ).values("_nc")[:1]
            ),
            Value(0),
        ),
    )


def get_graph_and_version(request, pk, version_id):
    """Look up graph + version, raising DoesNotExist on miss."""
    organization = request.organization
    workspace = request.workspace

    qs = Graph.no_workspace_objects.filter(organization=organization)
    if workspace:
        qs = qs.filter(workspace=workspace)
    graph = qs.get(id=pk)

    version = GraphVersion.no_workspace_objects.get(id=version_id, graph=graph)
    return graph, version


def require_draft(version):
    """Return True if version is NOT draft, else False."""
    if version.status != GraphVersionStatus.DRAFT:
        return True
    return False
