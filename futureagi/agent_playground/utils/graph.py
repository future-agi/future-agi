from django.db.models import Count, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce

from agent_playground.models.choices import GraphVersionStatus, PortDirection
from agent_playground.models.edge import Edge
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.port import Port
from agent_playground.templates.conditional import is_conditional_node
from agent_playground.utils.reference_locks import port_reference_unusable
from tfc.utils.base_viewset import reads_every_workspace_of


def _exposed_ports(version_ids: list) -> list[Port]:
    """
    Get the exposed (unconnected) ports of the given graph versions.

    Exposed ports are input ports with no incoming edge and output ports with
    no outgoing edge, ordered by node name and key. Unconnected If/Else branch
    ports are routing ports, not exits, and are left out. Each port comes with
    the node, graphs and linked port that ``port_reference_unusable`` reads.

    Executes exactly 2 queries:
    1. All ports for the given versions
    2. All edges for the given versions (to determine connected ports)
    """
    if not version_ids:
        return []

    all_ports = list(
        Port.no_workspace_objects.filter(node__graph_version_id__in=version_ids)
        .select_related(
            "node__graph_version__graph",
            "node__ref_graph_version__graph",
            "ref_port__node",
            "node__node_template",
        )
        .order_by("node__name", "key")
    )

    if not all_ports:
        return []

    connected_input_port_ids = set()
    connected_output_port_ids = set()
    for source_id, target_id in Edge.no_workspace_objects.filter(
        graph_version_id__in=version_ids
    ).values_list("source_port_id", "target_port_id"):
        connected_output_port_ids.add(source_id)
        connected_input_port_ids.add(target_id)

    exposed: list[Port] = []
    for port in all_ports:
        is_unconnected_input = (
            port.direction == PortDirection.INPUT
            and port.id not in connected_input_port_ids
        )
        is_unconnected_output = (
            port.direction == PortDirection.OUTPUT
            and port.id not in connected_output_port_ids
            and not is_conditional_node(port.node)
        )
        if is_unconnected_input or is_unconnected_output:
            exposed.append(port)
    return exposed


def get_exposed_ports_for_versions(
    version_ids: list, usable_only: bool = False
) -> dict:
    """
    Get exposed (unconnected) ports for a list of graph version IDs.

    Exposed ports are:
    - Input ports with no incoming edges (entry points)
    - Output ports with no outgoing edges (exit points)

    Returns a dict mapping version_id -> list of port dicts.

    With ``usable_only``, a port that mirrors a graph its node's graph may
    not use (see ``port_reference_unusable``) is left out; checking those
    links adds queries for each linked version. Without it, 2 queries.
    """
    result: dict = {}
    checks: dict = {}
    for port in _exposed_ports(version_ids):
        if usable_only and port_reference_unusable(port, checks):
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


def _exposed_input_names(version_ids: list) -> tuple[set[str], set[str]]:
    """
    Split the exposed input names of the given versions in two: names of
    ports that mirror a graph their node's graph may not use (see
    ``port_reference_unusable``), and names of the other ports.
    """
    hidden: set[str] = set()
    shown: set[str] = set()
    checks: dict = {}
    for port in _exposed_ports(version_ids):
        if port.direction != PortDirection.INPUT:
            continue
        if port_reference_unusable(port, checks):
            hidden.add(port.display_name)
        else:
            shown.add(port.display_name)
    return hidden, shown


def get_linked_only_input_names(version_ids: list) -> set[str]:
    """
    Get the exposed input names of the given versions that may not be shown.

    These are names exposed only by ports that mirror a graph their node's
    graph may not use (see ``port_reference_unusable``). A name that a usable
    port also exposes is not included.
    """
    hidden, shown = _exposed_input_names(version_ids)
    return hidden - shown


def get_usable_input_names(version_ids: list) -> set[str]:
    """
    Get the exposed input names of the given versions that a usable port
    exposes, i.e. one that mirrors no graph its node's graph may not use.
    """
    _, shown = _exposed_input_names(version_ids)
    return shown


def get_required_input_names(version_ids: list) -> set[str]:
    """
    Get the exposed input names of the given versions that need a value: at
    least one port of that name is required and has no default.
    """
    return {
        port.display_name
        for port in _exposed_ports(version_ids)
        if port.direction == PortDirection.INPUT
        and port.required
        and port.default_value is None
    }


def get_global_variable_names_for_versions(version_ids: list) -> dict:
    """Get global variable names (exposed input port display_names) per version.

    Ports that mirror a graph their node's graph may not use are left out.
    """
    exposed = get_exposed_ports_for_versions(version_ids, usable_only=True)
    return {
        vid: [p["display_name"] for p in ports if p["direction"] == PortDirection.INPUT]
        for vid, ports in exposed.items()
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
    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)

    if organization is None:
        raise Graph.DoesNotExist

    qs = Graph.no_workspace_objects.filter(organization=organization)
    if workspace is not None:
        if getattr(workspace, "organization_id", None) != getattr(
            organization, "pk", None
        ):
            raise Graph.DoesNotExist
        qs = qs.filter(workspace=workspace)
    elif not reads_every_workspace_of(request, organization):
        raise Graph.DoesNotExist
    graph = qs.get(id=pk)

    version = GraphVersion.no_workspace_objects.get(id=version_id, graph=graph)
    return graph, version


def require_draft(version):
    """Return True if version is NOT draft, else False."""
    if version.status != GraphVersionStatus.DRAFT:
        return True
    return False
