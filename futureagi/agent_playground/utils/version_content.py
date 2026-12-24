from typing import Any
from uuid import UUID

import structlog
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
    PortMode,
)
from agent_playground.models.edge import Edge
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.models.prompt_template_node import PromptTemplateNode
from agent_playground.services.dataset_bridge import activate_version_and_sync
from agent_playground.services.engine.utils.json_path import parse_variable
from agent_playground.services.node_crud import (
    _resolve_node_template,
    create_node_with_ports,
    deleted_prompt_template_ids,
    lock_prompt_templates,
)
from tfc.routers import primary_required

logger = structlog.get_logger(__name__)


@transaction.atomic
@primary_required
def update_version_content(
    graph,
    version: GraphVersion,
    nodes_data: list[dict[str, Any]],
    new_status: str,
    commit_message: str | None,
    node_connections_data: list[dict[str, Any]] | None = None,
    user: Any = None,
    organization: Any = None,
    workspace: Any = None,
) -> None:
    """
    Update version content with full snapshot replace.

    FE sends nodes + node_connections. Backend auto-creates ports and edges.

    Steps:
    1. Soft-delete all existing edges, node connections, ports, PTNs, and nodes
    2. Create Node objects with ports based on node type (respects FE ports when provided):
       - LLM nodes (DYNAMIC input_mode): input ports from {{variables}}, output ports from FE or default
       - Subgraph nodes: input ports from input_mappings, output ports from FE
       - Other atomic nodes: template ports merged with FE ports by key (DefaultHandler)
    3. Create PromptTemplateNode for LLM nodes
    4. Create NodeConnection objects from temp_ids
    5. Auto-create Edge objects via display_name matching + subgraph input_mappings
    6. If status == "active": run validation and promote

    Args:
        graph: The Graph instance this version belongs to.
        version: The version to replace, or an unsaved version to insert.
        nodes_data: List of node data dicts with temp_ids.
        new_status: Target status ("draft" or "active").
        commit_message: Optional commit message for the version.
        node_connections_data: List of node connection data dicts with node temp_ids.
        user: Current user (for PromptTemplate creation).
        organization: User's organization.
        workspace: Current workspace.

    Raises:
        ValidationError: If temp_ids cannot be resolved or validation fails.
    """
    if node_connections_data is None:
        node_connections_data = []

    # Only dynamic nodes use the supplied prompt; new prompts have no existing
    # parent to lock.
    template_ids = _dynamic_prompt_template_ids(nodes_data)
    deleted_ids = deleted_prompt_template_ids(template_ids, organization, workspace)
    if deleted_ids:
        nodes_data = _detach_prompts(nodes_data, deleted_ids)
        template_ids = _dynamic_prompt_template_ids(nodes_data)

    if not version._state.adding:
        # A replacement also writes existing nodes. Match PATCH's node-before-
        # template order rather than waiting on those nodes with a template held.
        list(
            Node.no_workspace_objects.filter(graph_version=version)
            .order_by("pk")
            .select_for_update(no_key=True)
            .values_list("pk", flat=True)
        )
    lock_prompt_templates(template_ids, organization, workspace)

    if version._state.adding:
        version.save(force_insert=True)
    else:
        _soft_delete_version_content(version)
    skip_validation = new_status != GraphVersionStatus.ACTIVE

    node_id_to_node: dict[UUID, Node] = {}
    for node_data in nodes_data:
        node_payload = (
            {
                **node_data,
                "ports": [
                    {k: v for k, v in port.items() if k != "id"}
                    for port in node_data["ports"]
                ],
            }
            if node_data.get("ports")
            else node_data
        )
        node = create_node_with_ports(
            version,
            node_payload,
            user,
            organization,
            workspace,
            skip_validation=skip_validation,
        )
        node_id_to_node[node.id] = node

    for nc_data in node_connections_data:
        source_node_id = nc_data["source_node_id"]
        target_node_id = nc_data["target_node_id"]

        if source_node_id not in node_id_to_node:
            raise ValidationError(
                f"Source node '{source_node_id}' not found in created nodes"
            )
        if target_node_id not in node_id_to_node:
            raise ValidationError(
                f"Target node '{target_node_id}' not found in created nodes"
            )

        create_node_connection(version, source_node_id, target_node_id)

    # Auto-create edges (display_name matching + subgraph input_mappings)
    _auto_create_edges(version, nodes_data, node_id_to_node)

    if new_status == GraphVersionStatus.ACTIVE:
        activate_version_and_sync(graph, version, commit_message)
    elif commit_message:
        version.commit_message = commit_message
        version.save()


def _dynamic_prompt_template_ids(nodes_data: list[dict[str, Any]]) -> set[Any]:
    """Existing prompt templates that LLM (DYNAMIC input) nodes will write."""
    template_ids = set()
    for data in nodes_data:
        if data.get("type") != NodeType.ATOMIC or not data.get("node_template_id"):
            continue
        node_template = _resolve_node_template(data["node_template_id"])
        if node_template.input_mode != PortMode.DYNAMIC:
            continue
        template_id = (data.get("prompt_template") or {}).get("prompt_template_id")
        if template_id:
            template_ids.add(template_id)
    return template_ids


def _detach_prompts(
    nodes_data: list[dict[str, Any]], template_ids: set[UUID]
) -> list[dict[str, Any]]:
    """Steps linked to ``template_ids`` start a prompt of their own instead.

    A saved version keeps a step whose prompt was deleted. A copy of it sends
    the step's whole prompt, so a new one can be made from that; the deleted
    prompt is not brought back.
    """
    deleted = {str(pk) for pk in template_ids}
    detached = []
    for data in nodes_data:
        prompt = data.get("prompt_template") or {}
        if str(prompt.get("prompt_template_id")) in deleted:
            prompt = {**prompt, "prompt_template_id": None, "prompt_version_id": None}
            data = {**data, "prompt_template": prompt}
        detached.append(data)
    return detached


def _soft_delete_version_content(version: GraphVersion) -> None:
    """Soft-delete all edges, node connections, ports, prompt template nodes, and nodes for a version."""
    now = timezone.now()
    Edge.no_workspace_objects.filter(graph_version=version).update(
        deleted=True, deleted_at=now
    )
    NodeConnection.no_workspace_objects.filter(graph_version=version).update(
        deleted=True, deleted_at=now
    )
    nodes = Node.no_workspace_objects.filter(graph_version=version)
    Port.no_workspace_objects.filter(node__in=nodes).update(
        deleted=True, deleted_at=now
    )
    PromptTemplateNode.no_workspace_objects.filter(node__in=nodes).update(
        deleted=True, deleted_at=now
    )
    nodes.update(deleted=True, deleted_at=now)


def _auto_create_edges(
    version: GraphVersion,
    nodes_data: list[dict[str, Any]],
    node_id_to_node: dict[UUID, Node],
) -> None:
    """Auto-create edges via display_name matching + subgraph input_mappings."""

    # Collect subgraph input_mappings keyed by node id
    subgraph_mappings: dict[UUID, list[dict]] = {}
    for node_data in nodes_data:
        mappings = node_data.get("input_mappings", [])
        if mappings:
            node_id = node_data["id"]
            if isinstance(node_id, str):
                node_id = UUID(node_id)
            subgraph_mappings[node_id] = mappings

    connections = NodeConnection.no_workspace_objects.filter(graph_version=version)

    for nc in connections:
        if nc.target_node_id in subgraph_mappings:
            # Subgraph target: use explicit input_mappings
            mappings = subgraph_mappings[nc.target_node_id]
            target_input_ports = {
                p.display_name: p
                for p in Port.no_workspace_objects.filter(
                    node=nc.target_node, direction=PortDirection.INPUT
                )
            }
            for mapping in mappings:
                input_display_name = mapping["key"]
                source_ref = mapping["value"]

                if source_ref is None:
                    continue  # globally exposed, no edge
                # Parse "NodeName.port_display_name"
                parts = source_ref.split(".", 1)
                if len(parts) != 2:
                    continue
                source_node_name, source_port_name = parts
                # Find source node by name in this version
                source_node = Node.no_workspace_objects.filter(
                    graph_version=version, name=source_node_name
                ).first()
                if not source_node:
                    continue
                source_port = Port.no_workspace_objects.filter(
                    node=source_node,
                    direction=PortDirection.OUTPUT,
                    display_name=source_port_name,
                ).first()
                target_port = target_input_ports.get(input_display_name)
                if source_port and target_port:
                    Edge(
                        graph_version=version,
                        source_port=source_port,
                        target_port=target_port,
                    ).save()
        else:
            # Non-subgraph: display_name matching (simple + dot-notation)
            output_ports_by_name = {
                p.display_name: p
                for p in Port.no_workspace_objects.filter(
                    node=nc.source_node, direction=PortDirection.OUTPUT
                )
            }
            input_ports = list(
                Port.no_workspace_objects.filter(
                    node=nc.target_node, direction=PortDirection.INPUT
                )
            )
            for in_port in input_ports:
                parsed = parse_variable(in_port.display_name)
                if parsed.is_dot_notation:
                    # Dot-notation: match source node by name, then output port
                    if nc.source_node.name == parsed.parent_node_name:
                        out_port = output_ports_by_name.get(parsed.output_port_name)
                        if out_port:
                            Edge(
                                graph_version=version,
                                source_port=out_port,
                                target_port=in_port,
                            ).save()
                else:
                    # Simple variable: match by display_name
                    out_port = output_ports_by_name.get(in_port.display_name)
                    if out_port:
                        Edge(
                            graph_version=version,
                            source_port=out_port,
                            target_port=in_port,
                        ).save()


def create_node_connection(
    version: GraphVersion,
    source_node_id: UUID,
    target_node_id: UUID,
) -> NodeConnection:
    """
    Create a node connection between two nodes.

    Args:
        version: The GraphVersion this connection belongs to.
        source_node_id: UUID of the source node.
        target_node_id: UUID of the target node.

    Returns:
        The created NodeConnection instance.
    """
    source_node = Node.no_workspace_objects.get(id=source_node_id)
    target_node = Node.no_workspace_objects.get(id=target_node_id)

    node_connection = NodeConnection(
        graph_version=version,
        source_node=source_node,
        target_node=target_node,
    )

    node_connection.save()
    return node_connection


def create_edge(
    version: GraphVersion,
    source_port_id: UUID,
    target_port_id: UUID,
) -> Edge:
    """
    Create an edge between two ports.

    Args:
        version: The GraphVersion this edge belongs to.
        source_port_id: UUID of the source (output) port.
        target_port_id: UUID of the target (input) port.

    Returns:
        The created Edge instance.
    """
    source_port = Port.no_workspace_objects.get(id=source_port_id)
    target_port = Port.no_workspace_objects.get(id=target_port_id)

    edge = Edge(
        graph_version=version,
        source_port=source_port,
        target_port=target_port,
    )

    edge.save()
    return edge
