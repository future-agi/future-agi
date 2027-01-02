"""
Business logic for granular Node / Port / NodeConnection CRUD operations.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import jsonschema
import structlog
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

from agent_playground.models.choices import (
    GraphVersionStatus,
    NodeType,
    PortDirection,
    PortMode,
)
from agent_playground.models.edge import Edge
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node, validate_config_schema
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.node_template import NodeTemplate
from agent_playground.models.port import Port
from agent_playground.models.prompt_template_node import PromptTemplateNode
from agent_playground.services.engine.utils.json_path import parse_variable
from agent_playground.utils.graph import get_exposed_ports_for_versions
from agent_playground.utils.graph_validation import would_create_graph_reference_cycle
from agent_playground.utils.placeholders import iter_placeholders
from agent_playground.utils.reference_locks import (
    lock_reference_graphs,
    node_reference_unusable,
    reference_versions,
)
from model_hub.models.run_prompt import (
    PromptTemplate,
    PromptVersion,
    UserResponseSchema,
)
from model_hub.serializers.prompt_template import (
    PROMPT_NAME_MAX_LENGTH,
    lock_prompt_name,
)
from tfc.routers import primary_required
from tfc.utils.base_model import workspace_scope_q
from tfc.utils.error_codes import get_error_message

if TYPE_CHECKING:
    from agent_playground.services.handlers.base import NodePortHandler

logger = structlog.get_logger(__name__)

_DRAFT_INPUT_FIELDS = (
    "prompt_config_snapshot",
    "variable_names",
    "metadata",
    "updated_at",
)


def _default_prompt_data() -> dict[str, Any]:
    """Default prompt data for LLM nodes created without explicit prompt data.

    Returns:
        Dict with empty messages array and "text" response format (plain text).
        This creates a basic LLM node that accepts no input variables and
        outputs plain text.
    """
    return {"messages": [], "response_format": "text"}


def _auto_create_edges_for_node(
    node: Node, input_mappings: list[dict[str, str | None]] | None = None
) -> None:
    """
    Auto-create edges for a node based on its input ports and existing NodeConnections.

    If input_mappings is provided (for subgraph nodes), use explicit mappings.
    Otherwise, use display_name matching logic.

    For each NodeConnection where this node is the target:
    - Iterate through the node's input ports
    - Parse the input port display_name to check if it's dot-notation (e.g., "node_3.llm_output")
    - If dot-notation and the source node name matches the NodeConnection's source node:
      - Find the output port on the source node with matching display_name
      - Create an Edge if both ports exist and no edge exists yet
    - If simple variable (e.g., "question"), try to match by display_name

    This mirrors the logic in version_content.py:_auto_create_edges() but simplified
    for single-node context.

    Args:
        node: The target node for which to create edges.
        input_mappings: Optional list of {key, value} dicts mapping input port display_name to source reference.
    """
    # If explicit input_mappings provided, use them instead
    if input_mappings:
        _create_edges_from_input_mappings(node, input_mappings)
        return
    version = node.graph_version

    # Find all NodeConnections where this node is the target
    node_connections = NodeConnection.no_workspace_objects.filter(
        graph_version=version, target_node=node
    )

    for nc in node_connections:
        # Get output ports from source node
        output_ports_by_name = {
            p.display_name: p
            for p in Port.no_workspace_objects.filter(
                node=nc.source_node, direction=PortDirection.OUTPUT
            )
        }

        # Get input ports from target node (this node)
        input_ports = list(
            Port.no_workspace_objects.filter(node=node, direction=PortDirection.INPUT)
        )

        for in_port in input_ports:
            # Check if edge already exists for this input port
            existing_edge = Edge.no_workspace_objects.filter(
                target_port=in_port
            ).first()
            if existing_edge:
                continue  # Skip if edge already exists (fan-in prevention)

            # Parse the input port display_name
            parsed = parse_variable(in_port.display_name)

            if parsed.is_dot_notation:
                # Dot-notation: match source node by name, then output port
                if nc.source_node.name == parsed.parent_node_name:
                    out_port = output_ports_by_name.get(parsed.output_port_name)
                    if out_port:
                        try:
                            Edge(
                                graph_version=version,
                                source_port=out_port,
                                target_port=in_port,
                            ).save()
                            logger.info(
                                "auto_create_edge",
                                source_node=nc.source_node.name,
                                source_port=out_port.display_name,
                                target_node=node.name,
                                target_port=in_port.display_name,
                            )
                        except Exception as e:
                            logger.warning(
                                "failed_to_create_edge",
                                source_node=nc.source_node.name,
                                source_port=out_port.display_name,
                                target_node=node.name,
                                target_port=in_port.display_name,
                                error=str(e),
                            )
            else:
                # Simple variable: match by display_name
                out_port = output_ports_by_name.get(in_port.display_name)
                if out_port:
                    try:
                        Edge(
                            graph_version=version,
                            source_port=out_port,
                            target_port=in_port,
                        ).save()
                        logger.info(
                            "auto_create_edge",
                            source_node=nc.source_node.name,
                            source_port=out_port.display_name,
                            target_node=node.name,
                            target_port=in_port.display_name,
                        )
                    except Exception as e:
                        logger.warning(
                            "failed_to_create_edge",
                            source_node=nc.source_node.name,
                            source_port=out_port.display_name,
                            target_node=node.name,
                            target_port=in_port.display_name,
                            error=str(e),
                        )


def _merge_template_ports(
    node: Node,
    ports_data: list[dict[str, Any]],
    direction: str | None = None,
) -> list[dict[str, Any]]:
    """Validate FE ports and merge them into template-defined ports by key."""
    fe_ports = (
        [pd for pd in ports_data if pd.get("direction") == direction]
        if direction is not None
        else list(ports_data)
    )

    for pd in fe_ports:
        Port(
            node=node,
            key=pd["key"],
            display_name=pd["display_name"],
            direction=pd["direction"],
        )._validate_key_against_template()

    fe_by_key: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
    for idx, pd in enumerate(fe_ports):
        if pd["key"] != "custom":
            fe_by_key.setdefault((pd["direction"], pd["key"]), (idx, pd))

    template = node.node_template
    merged: list[dict[str, Any]] = []
    used_indices: set[int] = set()
    direction_specs = (
        (
            (PortDirection.INPUT, template.input_mode, template.input_definition),
            (PortDirection.OUTPUT, template.output_mode, template.output_definition),
        )
        if template is not None
        else ()
    )
    for port_dir, mode, definitions in direction_specs:
        if direction is not None and port_dir != direction:
            continue
        if mode not in (PortMode.STRICT, PortMode.EXTENSIBLE):
            continue
        for defn in definitions:
            key = defn["key"]
            entry = fe_by_key.get((port_dir, key))
            fe: dict[str, Any] = {}
            if entry is not None:
                used_indices.add(entry[0])
                fe = entry[1]
            merged.append(
                {
                    **fe,
                    "key": key,
                    "direction": port_dir,
                    "display_name": fe.get("display_name")
                    or defn.get("display_name", key),
                    "data_schema": defn.get("data_schema", {}),
                }
            )

    for idx, pd in enumerate(fe_ports):
        if idx not in used_indices:
            merged.append(pd)

    msg = Port.duplicate_port_error(merged)
    if msg:
        raise ValidationError(msg)

    return merged


def _get_node_handler(node: Node) -> NodePortHandler:
    from agent_playground.services.handlers import get_handler

    return get_handler(
        template_name=node.node_template.name if node.node_template else None,
        node_type=node.type,
    )


def template_config_errors(
    template: NodeTemplate,
    handler: NodePortHandler,
    config: dict[str, Any],
    organization: Any,
    workspace: Any,
) -> list[str]:
    """Errors of a draft config: partial schema check plus the handler's own.

    Node writes need no call: ``Node.save`` checks the full schema and each
    handler checks its own config in ``handle``/``handle_update``.
    """
    try:
        validate_config_schema(config, template.config_schema, partial=True)
    except ValidationError as e:
        return list(e.messages)
    except jsonschema.SchemaError:
        logger.warning("Invalid stored config_schema", template=template.name)
        return ["This node type has an invalid config schema."]
    try:
        return list(handler.config_errors(config, organization, workspace))
    except ValidationError as e:
        return list(e.messages)


class _RelockNeeded(Exception):
    def __init__(self, ref_graph_version_id: UUID | None) -> None:
        self.ref_graph_version_id = ref_graph_version_id


def lock_owner_for_granular_write(
    version: GraphVersion,
    organization: Any,
    workspace: Any,
    *,
    ref_graph_version_id: UUID | str | None = None,
    existing_ref_graph_version_id: UUID | str | None = None,
    require_draft_version: bool = False,
) -> tuple[Graph, GraphVersion]:
    """Lock the owning graph, any target reference graph, and the owner version
    row in bulk-delete order, then re-verify caller scope and draft status."""
    organization_id = getattr(organization, "id", None)
    workspace_id = getattr(workspace, "id", None)
    owner_graph = Graph.no_workspace_objects.using("default").get(pk=version.graph_id)
    if (
        owner_graph.is_template
        or owner_graph.organization_id != organization_id
        or owner_graph.workspace_id != workspace_id
    ):
        raise Graph.DoesNotExist

    target_version_ids: list[UUID | str] = []
    if ref_graph_version_id is not None:
        accessible = reference_versions(organization_id, workspace_id)
        if not accessible.filter(pk=ref_graph_version_id).exists():
            raise GraphVersion.DoesNotExist
        target_version_ids.append(ref_graph_version_id)
    elif existing_ref_graph_version_id is not None:
        target_version_ids.append(existing_ref_graph_version_id)

    lock_reference_graphs(
        owner_graph,
        target_version_ids,
        owner_version_id=version.pk,
        organization_id=organization_id,
        workspace_id=workspace_id,
        allow_template_owner=False,
    )
    locked_version = (
        GraphVersion.no_workspace_objects.using("default")
        .select_for_update(of=("self",))
        .select_related("graph")
        .get(pk=version.pk, graph_id=owner_graph.pk)
    )
    if require_draft_version and locked_version.status != GraphVersionStatus.DRAFT:
        raise ValidationError(get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE"))
    return locked_version.graph, locked_version


def create_node_with_ports(
    version: GraphVersion,
    data: dict[str, Any],
    user: Any,
    organization: Any,
    workspace: Any,
    skip_validation: bool = True,
) -> Node:
    """
    Create a node with its ports and entities (if applicable).

    This is the shared core for both single-node creation (API) and
    bulk snapshot replace (update_version_content). It does NOT create
    NodeConnections or Edges, and takes no locks: callers handle those.

    Port creation is delegated to a registered NodePortHandler looked up
    by template name or node type. If no handler is found, the DefaultHandler
    creates the template's ports and merges FE ports into them by key.

    Returns:
        The created Node instance.
    """
    node_type = data["type"]
    node_id = data["id"]
    name = data["name"]
    position = data.get("position", {})

    node_template = None
    ref_graph_version = None

    if node_type == NodeType.ATOMIC:
        node_template_id = data.get("node_template_id")
        if node_template_id:
            node_template = _resolve_node_template(node_template_id)
    elif node_type == NodeType.SUBGRAPH:
        ref_gv_id = data.get("ref_graph_version_id")
        if ref_gv_id:
            ref_graph_version = _resolve_ref_graph_version(
                ref_gv_id, version, organization, workspace
            )

    # Create Node
    node = Node(
        id=node_id,
        graph_version=version,
        node_template=node_template,
        ref_graph_version=ref_graph_version,
        type=node_type,
        name=name,
        config=data.get("config", {}),
        position=position,
    )
    node.save(skip_validation=skip_validation)

    # Dispatch to handler for port + side-entity creation
    handler = _get_node_handler(node)
    handler.handle(node, data, user, organization, workspace, skip_validation)
    handler.validate_draft_config(node)
    node._validate_subgraph_node_config()

    return node


def create_node(
    version: GraphVersion,
    data: dict[str, Any],
    user: Any,
    organization: Any,
    workspace: Any,
    *,
    require_draft_version: bool = False,
) -> tuple[Node, NodeConnection | None]:
    """
    Create a node within a draft graph version, including ports, connections,
    and edges.

    This is the API-facing function for single-node creation. It takes the
    owner locks, delegates to create_node_with_ports() for node + port
    creation, then handles NodeConnection and Edge creation.

    Returns (node, node_connection_or_None).
    """
    requested_ref_gv_id = (
        data.get("ref_graph_version_id") or None
        if data["type"] == NodeType.SUBGRAPH
        else None
    )

    with transaction.atomic():
        _, version = lock_owner_for_granular_write(
            version,
            organization,
            workspace,
            ref_graph_version_id=requested_ref_gv_id,
            require_draft_version=require_draft_version,
        )

        node = create_node_with_ports(version, data, user, organization, workspace)

        # Create NodeConnection if source_node_id provided
        nc = None
        source_node_id = data.get("source_node_id")
        if source_node_id:
            source_node = Node.no_workspace_objects.using("default").get(
                id=source_node_id, graph_version=version
            )
            nc = NodeConnection(
                graph_version=version,
                source_node=source_node,
                target_node=node,
            )
            nc.save()  # runs clean() — validates no self-connection, same version

        # Auto-create edges based on input ports and existing NodeConnections
        input_mappings = (
            data.get("input_mappings") if node.type == NodeType.SUBGRAPH else None
        )
        _auto_create_edges_for_node(node, input_mappings)

        return node, nc


@transaction.atomic
@primary_required
def update_node(
    node: Node,
    data: dict[str, Any],
    user: Any,
    organization: Any,
    workspace: Any,
    *,
    require_draft_version: bool = False,
) -> Node:
    """
    Partially update a node (name, position, config, ref_graph_version_id,
    input_mappings, ports, prompt_template).

    While the node links to a graph its graph may not use, its link may not
    be changed or removed: its ports carry that graph's names, and they
    would be shown once the node no longer links there. The refusal answers
    like a missing version. A request repeating the current link goes on as
    before, and the node may still be deleted.
    """
    handler = _get_node_handler(node)
    if data.get("prompt_template") is not None and not handler.accepts_prompt_template:
        raise ValidationError("prompt_template can only be set on llm_prompt nodes")
    if "ports" in data and handler.derives_ports:
        from agent_playground.services.handlers.base import DERIVED_PORTS_MESSAGE

        raise ValidationError(DERIVED_PORTS_MESSAGE)

    changing_ref = "ref_graph_version_id" in data
    if changing_ref:
        requested_ref_gv_id = data["ref_graph_version_id"] or None
        existing_ref_gv_id = None
    else:
        requested_ref_gv_id = None
        existing_ref_gv_id = node.ref_graph_version_id

    for _ in range(3):
        try:
            with transaction.atomic():
                _, locked_version = lock_owner_for_granular_write(
                    node.graph_version,
                    organization,
                    workspace,
                    ref_graph_version_id=requested_ref_gv_id,
                    existing_ref_graph_version_id=existing_ref_gv_id,
                    require_draft_version=require_draft_version,
                )
                locked_node = (
                    Node.no_workspace_objects.using("default")
                    .select_for_update(of=("self",))
                    .select_related("graph_version__graph")
                    .get(pk=node.pk, graph_version_id=locked_version.pk)
                )
                # Keep bulk-delete pk lock order if another writer added or
                # changed this node's reference while we waited for the lock.
                if (
                    not changing_ref
                    and locked_node.ref_graph_version_id != existing_ref_gv_id
                    and locked_node.ref_graph_version_id is not None
                ):
                    raise _RelockNeeded(locked_node.ref_graph_version_id)
                node = locked_node

                if changing_ref:
                    link_changes = requested_ref_gv_id != node.ref_graph_version_id
                    if link_changes and node_reference_unusable(node):
                        raise GraphVersion.DoesNotExist

                ptn = None
                writes_prompt = (
                    "name" in data or data.get("prompt_template") is not None
                )
                if (
                    writes_prompt
                    or "ports" in data
                    or (node.type == NodeType.SUBGRAPH and "input_mappings" in data)
                ):
                    node = Node.no_workspace_objects.select_for_update(no_key=True).get(
                        pk=node.pk
                    )
                    ptn = PromptTemplateNode.no_workspace_objects.filter(
                        node=node
                    ).first()
                    if writes_prompt:
                        template_ids = {ptn.prompt_template_id} if ptn else set()
                        prompt = data.get("prompt_template") or {}
                        if prompt.get("prompt_template_id"):
                            template_ids.add(prompt["prompt_template_id"])
                        lock_prompt_templates(template_ids, organization, workspace)

                prompt_template_for_name_sync = None
                if "name" in data and ptn is not None:
                    # Checked for every rename, also when the prompt keeps its name.
                    linked_prompt = _resolve_prompt_template(
                        ptn.prompt_template_id, organization, workspace
                    )
                    if data["name"] != node.name and _graph_made_prompt(
                        node.graph_version.graph_id, linked_prompt
                    ):
                        prompt_template_for_name_sync = linked_prompt

                update_fields: list[str] = []
                if "name" in data:
                    node.name = data["name"]
                    update_fields.append("name")
                if "position" in data:
                    node.position = data["position"]
                    update_fields.append("position")
                if "config" in data:
                    node.config = data["config"]
                    handler.validate_draft_config(node)
                    node._validate_subgraph_node_config()
                    update_fields.append("config")

                # Handle ref_graph_version_id update (subgraph nodes)
                if changing_ref:
                    if requested_ref_gv_id:
                        node.ref_graph_version = _resolve_ref_graph_version(
                            requested_ref_gv_id,
                            locked_version,
                            organization,
                            workspace,
                        )
                    else:
                        node.ref_graph_version = None
                    update_fields.append("ref_graph_version")

                if update_fields:
                    node.save(
                        skip_validation=True,
                        update_fields=[*update_fields, "updated_at"],
                    )

                # Handle input_mappings update (subgraph nodes only)
                if "input_mappings" in data and node.type == NodeType.SUBGRAPH:
                    _update_subgraph_input_mappings(node, data["input_mappings"])

                handler.handle_update(node, data, user, organization, workspace)

                # The prompt a node made follows the node's name, unless another
                # prompt has it. An imported prompt is fetched by its own name.
                if prompt_template_for_name_sync is not None and _claim_prompt_name(
                    data["name"],
                    organization,
                    workspace,
                    exclude_id=prompt_template_for_name_sync.pk,
                ):
                    prompt_template_for_name_sync.name = data["name"]
                    prompt_template_for_name_sync.save(
                        update_fields=["name", "updated_at"]
                    )

                prompt_data = data.get("prompt_template")
                if prompt_data is not None:
                    _handle_ptv_lifecycle_on_update(
                        node, ptn, prompt_data, user, organization, workspace
                    )

                node.refresh_from_db(using="default")
                return node
        except _RelockNeeded as relock:
            existing_ref_gv_id = relock.ref_graph_version_id

    raise ValidationError(
        "Referenced graph version changed during update. Please retry."
    )


@transaction.atomic
def cascade_soft_delete_node(node: Node) -> None:
    """
    Soft-delete a node and all related objects.

    Acquires the owning GraphVersion row lock before the Node row lock so
    concurrent updates and reciprocal node deletes follow a single lock order.

    Order: edges on ports → node connections → ports → prompt_template_node → node.
    """
    GraphVersion.no_workspace_objects.using("default").select_for_update(
        of=("self",)
    ).filter(pk=node.graph_version_id).first()
    locked_node = (
        Node.no_workspace_objects.using("default")
        .select_for_update(of=("self",))
        .filter(pk=node.pk)
        .first()
    )
    if locked_node is None:
        return
    node = locked_node

    now = timezone.now()
    port_ids = list(
        Port.no_workspace_objects.filter(node=node).values_list("id", flat=True)
    )

    # 1. Edges on this node's ports
    if port_ids:
        Edge.no_workspace_objects.filter(source_port_id__in=port_ids).update(
            deleted=True, deleted_at=now
        )
        Edge.no_workspace_objects.filter(target_port_id__in=port_ids).update(
            deleted=True, deleted_at=now
        )

    # 2. NodeConnections where this node is source or target
    NodeConnection.no_workspace_objects.filter(source_node=node).update(
        deleted=True, deleted_at=now
    )
    NodeConnection.no_workspace_objects.filter(target_node=node).update(
        deleted=True, deleted_at=now
    )

    # 3. Ports
    Port.no_workspace_objects.filter(node=node).update(deleted=True, deleted_at=now)

    # 4. PromptTemplateNode (if exists)
    PromptTemplateNode.no_workspace_objects.filter(node=node).update(
        deleted=True, deleted_at=now
    )

    # 5. Node itself
    node.deleted = True
    node.deleted_at = now
    node.save(
        skip_validation=True,
        update_fields=["deleted", "deleted_at", "updated_at"],
    )


def connect_nodes(
    version: GraphVersion,
    nc_id: UUID,
    source_node_id: UUID,
    target_node_id: UUID,
) -> NodeConnection:
    """Save a connection, then link the target inputs saved before it existed."""
    nc = NodeConnection(
        id=nc_id,
        graph_version=version,
        source_node_id=source_node_id,
        target_node_id=target_node_id,
    )
    nc.save()  # runs clean()
    _auto_create_edges_for_node(
        Node.no_workspace_objects.using("default").get(
            id=target_node_id, graph_version=version
        )
    )
    return nc


def cascade_soft_delete_node_connection(nc: NodeConnection) -> None:
    """
    Soft-delete a node connection and all edges between the two nodes' ports.
    """
    now = timezone.now()

    source_port_ids = set(
        Port.no_workspace_objects.filter(node=nc.source_node).values_list(
            "id", flat=True
        )
    )
    target_port_ids = set(
        Port.no_workspace_objects.filter(node=nc.target_node).values_list(
            "id", flat=True
        )
    )

    # Delete edges going source→target
    Edge.no_workspace_objects.filter(
        source_port_id__in=source_port_ids,
        target_port_id__in=target_port_ids,
    ).update(deleted=True, deleted_at=now)

    # Delete edges going target→source (reverse direction)
    Edge.no_workspace_objects.filter(
        source_port_id__in=target_port_ids,
        target_port_id__in=source_port_ids,
    ).update(deleted=True, deleted_at=now)

    nc.deleted = True
    nc.deleted_at = now
    nc.save()


def _resolve_node_template(node_template_id: UUID) -> NodeTemplate:
    try:
        return NodeTemplate.no_workspace_objects.get(id=node_template_id)
    except NodeTemplate.DoesNotExist as exc:
        raise ValidationError("Node template not found.") from exc


def _resolve_ref_graph_version(
    ref_graph_version_id: UUID,
    owner_version: GraphVersion,
    organization: Any,
    workspace: Any,
) -> GraphVersion:
    organization_id = getattr(organization, "id", None)
    workspace_id = getattr(workspace, "id", None)
    accessible = reference_versions(organization_id, workspace_id)
    if not accessible.filter(pk=owner_version.pk, graph__is_template=False).exists():
        raise GraphVersion.DoesNotExist
    try:
        ref_version = accessible.select_related("graph").get(pk=ref_graph_version_id)
    except GraphVersion.DoesNotExist as exc:
        raise ValidationError("Referenced graph version not found.") from exc
    ref_graph = ref_version.graph

    if ref_version.status not in (
        GraphVersionStatus.ACTIVE,
        GraphVersionStatus.INACTIVE,
    ):
        raise ValidationError(
            "Subgraph nodes can only reference active or inactive versions. "
            "Draft versions cannot be referenced."
        )
    if ref_graph.id == owner_version.graph_id:
        raise ValidationError(
            "Subgraph nodes cannot reference versions of the same graph"
        )
    if would_create_graph_reference_cycle(
        source_graph_id=owner_version.graph_id,
        target_graph_id=ref_graph.id,
    ):
        raise ValidationError(
            "This reference would create a circular dependency between graphs"
        )

    return ref_version


def _scoped_prompt_template_queryset(
    organization: Any, workspace: Any, *, deleted: bool = False
):
    if organization is None:
        return PromptTemplate.no_workspace_objects.none()
    # The base manager does not hide soft-deleted rows.
    qs = PromptTemplate._base_manager.filter(organization=organization, deleted=deleted)
    if workspace is not None:
        if getattr(workspace, "is_default", False):
            qs = qs.filter(
                Q(workspace=workspace)
                | Q(
                    workspace__is_default=True,
                    workspace__organization_id=workspace.organization_id,
                )
                | Q(
                    workspace__isnull=True,
                    organization_id=workspace.organization_id,
                )
            )
        else:
            qs = qs.filter(workspace=workspace)
    return qs


def deleted_prompt_template_ids(
    template_ids: Iterable[UUID | str], organization: Any, workspace: Any
) -> set[UUID]:
    """Those of ``template_ids`` the caller could use before they were deleted."""
    if not template_ids:
        return set()
    return set(
        _scoped_prompt_template_queryset(organization, workspace, deleted=True)
        .filter(pk__in=template_ids)
        .values_list("pk", flat=True)
    )


def _claim_prompt_name(
    name: str, organization: Any, workspace: Any, *, exclude_id: Any = None
) -> bool:
    """Whether a node's prompt may take ``name``, which is then held for it.

    A node write already holds row locks, so it does not wait for a request that
    is just giving out the same name: that name counts as taken.
    """
    if not lock_prompt_name(organization, name, wait=False):
        return False
    prompts = _scoped_prompt_template_queryset(organization, workspace)
    prompts = prompts.using("default").filter(name=name)
    if exclude_id is not None:
        prompts = prompts.exclude(pk=exclude_id)
    return not prompts.exists()


def _node_prompt_name(node_name: str, organization: Any, workspace: Any) -> str:
    """The name for the prompt a new node gets: the node's own name when free.

    Prompts are fetched by name, so a second prompt with the name of a workbench
    prompt would make that one unreachable. Node names may repeat; the node keeps
    its own.
    """
    if _claim_prompt_name(node_name, organization, workspace):
        return node_name
    suffix = f" (agent node {uuid4().hex[:8]})"
    return node_name[: PROMPT_NAME_MAX_LENGTH - len(suffix)] + suffix


def _graph_made_prompt(graph_id: UUID, prompt_template: PromptTemplate) -> bool:
    """Whether a node of this graph created the prompt, rather than linked to it.

    No column records this, but the rows do: a node, its own prompt and the link
    between them are inserted in that order by one request, while an imported
    prompt is older than the node. New versions of a graph link new nodes to the
    same prompt, so the graph's earlier, also deleted, links count.
    """
    return PromptTemplateNode._base_manager.filter(
        prompt_template=prompt_template,
        node__graph_version__graph_id=graph_id,
        node__created_at__lte=F("prompt_template__created_at"),
        created_at__gte=F("prompt_template__created_at"),
    ).exists()


def lock_prompt_templates(
    template_ids: Iterable[UUID | str], organization: Any, workspace: Any
) -> None:
    """Lock all existing parents of a write, in PK order, inside its transaction."""
    ids = {PromptTemplate._meta.pk.to_python(pk) for pk in template_ids}
    if not ids:
        return
    rows = (
        _scoped_prompt_template_queryset(organization, workspace)
        .filter(pk__in=ids)
        .only("pk")
        .order_by("pk")
        .select_for_update(of=("self",), no_key=True)
    )
    if {row.pk for row in rows} != ids:
        raise ValidationError("Prompt template not found in the active workspace.")


def _resolve_prompt_template(
    prompt_template_id: Any, organization: Any, workspace: Any
) -> PromptTemplate:
    try:
        return _scoped_prompt_template_queryset(organization, workspace).get(
            id=prompt_template_id
        )
    except PromptTemplate.DoesNotExist as exc:
        raise ValidationError(
            "Prompt template not found in the active workspace."
        ) from exc


def _resolve_prompt_version_for_template(
    prompt_version_id: Any, prompt_template: PromptTemplate
) -> PromptVersion:
    try:
        # The caller holds the template lock. Read the draft flag under the
        # version lock so a commit cannot slip between this lookup and save.
        return PromptVersion.no_workspace_objects.select_for_update().get(
            id=prompt_version_id, original_template=prompt_template
        )
    except PromptVersion.DoesNotExist as exc:
        raise ValidationError(
            "Prompt version not found for the specified prompt template."
        ) from exc


def _sync_template_variables_before_version_write(
    pt: PromptTemplate, variable_names: dict[str, Any]
) -> None:
    # This UPDATE takes the template row lock for the surrounding transaction.
    # Do it before writing a version, in the same lock order as set-default.
    saved = pt.variable_names
    if isinstance(saved, dict):
        # The workbench keeps each variable's sample values here, for all versions.
        pt.variable_names = saved | {
            name: values or saved.get(name, [])
            for name, values in variable_names.items()
        }
    else:
        pt.variable_names = list(variable_names)
    pt.save(update_fields=["variable_names", "updated_at"])


@transaction.atomic
def _resolve_or_create_pt_ptv(
    prompt_data: dict[str, Any],
    node_name: str,
    user: Any,
    organization: Any,
    workspace: Any,
) -> tuple[PromptTemplate, PromptVersion]:
    """
    Resolve or create PromptTemplate + PromptVersion based on provided IDs.

    Lifecycle table:
    - No PT, No PV → create new PT + draft PTV
    - PT, No PV → create new draft PTV under PT
    - PT + PV (draft) → update draft PTV in-place
    - PT + PV (committed) → create new draft PTV under PT
    """
    pt_id = prompt_data.get("prompt_template_id")
    pv_id = prompt_data.get("prompt_version_id")
    snapshot = _build_prompt_config_snapshot(prompt_data)

    # Build variable_names dict from messages (model_hub convention)
    messages = prompt_data.get("messages", [])
    _tf = prompt_data.get("template_format") or prompt_data.get(
        "configuration", {}
    ).get("template_format")
    var_names = _extract_variables(messages, template_format=_tf)
    var_names_dict = prompt_data.get("variable_names") or {v: [] for v in var_names}
    pv_metadata = prompt_data.get("metadata") or {}

    if not pt_id:
        if pv_id:
            raise ValidationError(
                "prompt_template_id is required when prompt_version_id is provided."
            )

        # Create new PT + new draft PTV
        pt = PromptTemplate.no_workspace_objects.create(
            name=_node_prompt_name(node_name, organization, workspace),
            organization=organization,
            workspace=workspace,
            created_by=user,
            variable_names=list(var_names_dict.keys()),
        )
        if user is not None:
            pt.collaborators.add(user)
        version_str = _get_next_template_version(pt)
        pv = PromptVersion.no_workspace_objects.create(
            original_template=pt,
            template_version=version_str,
            prompt_config_snapshot=snapshot,
            variable_names=var_names_dict,
            metadata=pv_metadata,
            is_draft=True,
        )
        return pt, pv

    pt = _resolve_prompt_template(pt_id, organization, workspace)
    _sync_template_variables_before_version_write(pt, var_names_dict)
    resolved = _resolve_prompt_version_for_template(pv_id, pt) if pv_id else None

    if resolved is None:
        # Create new draft PTV under existing PT
        if user is not None:
            pt.collaborators.add(user)
        version_str = _get_next_template_version(pt)
        pv = PromptVersion.no_workspace_objects.create(
            original_template=pt,
            template_version=version_str,
            prompt_config_snapshot=snapshot,
            variable_names=var_names_dict,
            metadata=pv_metadata,
            is_draft=True,
        )
        return pt, pv

    pv = resolved
    if pv.is_draft:
        # Update draft PTV in-place
        pv.prompt_config_snapshot = snapshot
        pv.variable_names = var_names_dict
        pv.metadata = pv_metadata
        pv.save(update_fields=_DRAFT_INPUT_FIELDS)
        return pt, pv

    # PV is committed — create new draft PTV
    version_str = _get_next_template_version(pt)
    pv = PromptVersion.no_workspace_objects.create(
        original_template=pt,
        template_version=version_str,
        prompt_config_snapshot=snapshot,
        variable_names=var_names_dict,
        metadata=pv_metadata,
        is_draft=True,
    )
    return pt, pv


@transaction.atomic
def _handle_ptv_lifecycle_on_update(
    node: Node,
    ptn: PromptTemplateNode | None,
    prompt_data: dict[str, Any],
    user: Any,
    organization: Any,
    workspace: Any,
) -> None:
    """
    Handle PTV lifecycle during node PATCH.

    save_prompt_version behavior:
    - false + draft PTV → update in-place
    - false + committed PTV → create new draft PTV
    - true + draft PTV → commit (is_draft=False)
    - true + committed PTV → create new committed PTV
    """
    save_version = prompt_data.get("save_prompt_version", False)
    snapshot = _build_prompt_config_snapshot(prompt_data)

    # Build variable_names and metadata from prompt_data
    messages = prompt_data.get("messages", [])
    _tf = snapshot.get("configuration", {}).get("template_format")
    var_names = _extract_variables(messages, template_format=_tf)
    var_names_dict = prompt_data.get("variable_names") or {v: [] for v in var_names}
    pv_metadata = prompt_data.get("metadata") or {}
    commit_message = prompt_data.get("commit_message") or ""

    pt_id = prompt_data.get("prompt_template_id")
    pv_id = prompt_data.get("prompt_version_id")

    if ptn is None:
        # Node didn't have a PTN before — create from scratch
        pt, pv = _resolve_or_create_pt_ptv(
            prompt_data, node.name, user, organization, workspace
        )
        PromptTemplateNode.no_workspace_objects.create(
            node=node, prompt_template=pt, prompt_version=pv
        )
    else:
        current_pt = _resolve_prompt_template(
            ptn.prompt_template_id, organization, workspace
        )
        pt = (
            _resolve_prompt_template(pt_id, organization, workspace)
            if pt_id
            else current_pt
        )
        _sync_template_variables_before_version_write(pt, var_names_dict)
        if pv_id:
            pv = _resolve_prompt_version_for_template(pv_id, pt)
        elif pt.id == current_pt.id:
            pv = _resolve_prompt_version_for_template(ptn.prompt_version_id, pt)
        else:
            pv = None

        if not save_version:
            if pv is not None and pv.is_draft:
                # Update draft PTV in-place
                pv.prompt_config_snapshot = snapshot
                pv.variable_names = var_names_dict
                pv.metadata = pv_metadata
                pv.save(update_fields=_DRAFT_INPUT_FIELDS)
            else:
                # Create new draft PTV
                version_str = _get_next_template_version(pt)
                pv = PromptVersion.no_workspace_objects.create(
                    original_template=pt,
                    template_version=version_str,
                    prompt_config_snapshot=snapshot,
                    variable_names=var_names_dict,
                    metadata=pv_metadata,
                    is_draft=True,
                )
        else:
            if pv is not None and pv.is_draft:
                # Commit the draft
                pv.prompt_config_snapshot = snapshot
                pv.variable_names = var_names_dict
                pv.metadata = pv_metadata
                pv.commit_message = commit_message
                pv.is_draft = False
                pv.save(
                    update_fields=(*_DRAFT_INPUT_FIELDS, "commit_message", "is_draft")
                )
            else:
                # Create new committed PTV
                version_str = _get_next_template_version(pt)
                pv = PromptVersion.no_workspace_objects.create(
                    original_template=pt,
                    template_version=version_str,
                    prompt_config_snapshot=snapshot,
                    variable_names=var_names_dict,
                    metadata=pv_metadata,
                    commit_message=commit_message,
                    is_draft=False,
                )

        # Update PTN link if PT/PV changed
        if ptn.prompt_template_id != pt.id or ptn.prompt_version_id != pv.id:
            ptn.prompt_template = pt
            ptn.prompt_version = pv
            ptn.save()

    # Reconcile ports based on new messages
    messages = prompt_data.get("messages")
    if messages is not None:
        _reconcile_prompt_ports(node, prompt_data)
        # Auto-create edges for new input ports
        _auto_create_edges_for_node(node)


def _soft_delete_ports(ports: list[Port]) -> None:
    """Soft-delete ports and every edge that starts or ends on them."""
    now = timezone.now()
    for port in ports:
        Edge.no_workspace_objects.filter(source_port=port).update(
            deleted=True, deleted_at=now
        )
        Edge.no_workspace_objects.filter(target_port=port).update(
            deleted=True, deleted_at=now
        )
        port.deleted = True
        port.deleted_at = now
        port.save(skip_validation=True)


def _reconcile_prompt_ports(node: Node, prompt_data: dict[str, Any]) -> None:
    """
    Reconcile input ports against {{variables}} in messages,
    and update output port data_schema if response_format changed.

    Uses set operations for efficient diff computation (O(n) instead of O(n²)).
    """
    messages = prompt_data.get("messages", [])
    _tf = prompt_data.get("template_format") or prompt_data.get(
        "configuration", {}
    ).get("template_format")
    new_vars = _extract_variables(messages, template_format=_tf)

    existing_input_ports = list(
        Port.no_workspace_objects.filter(node=node, direction=PortDirection.INPUT)
    )
    existing_names = {p.display_name: p for p in existing_input_ports}

    # Use set operations to find differences efficiently
    new_vars_set = set(new_vars)
    existing_vars_set = set(existing_names.keys())

    to_add = new_vars_set - existing_vars_set
    to_remove = existing_vars_set - new_vars_set

    # Create ports for new variables
    # We are not adding edges here since there is no concept of referencing data from other nodes in Prompt Playground
    for var in to_add:
        Port(
            node=node,
            key="custom",  # Always use "custom" for dynamic prompt variables
            display_name=var,
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
        ).save(skip_validation=True)

    # Soft-delete ports for removed variables + cascade edges
    _soft_delete_ports([existing_names[name] for name in to_remove])

    # Update output port data_schema if response_format provided
    response_format = prompt_data.get("response_format")
    if response_format is not None:
        # Match on the key: display_name is user-facing (e.g. "response_1").
        output_port = Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.OUTPUT, key="response"
        ).first()
        if output_port:
            output_port.data_schema = _output_data_schema(
                response_format, prompt_data.get("response_schema"), node
            )
            output_port.save(skip_validation=True)


def _create_input_ports_from_prompt(
    node: Node, prompt_data: dict[str, Any], skip_validation: bool = True
) -> None:
    """Create input ports for an LLM prompt node from variables in messages."""
    messages = prompt_data.get("messages", [])
    _tf = prompt_data.get("template_format") or prompt_data.get(
        "configuration", {}
    ).get("template_format")
    variables = _extract_variables(messages, template_format=_tf)

    for var in variables:
        Port(
            node=node,
            key="custom",  # Always use "custom" for dynamic prompt variables
            display_name=var,
            direction=PortDirection.INPUT,
            data_schema={
                "type": "string"
            },  # TODO: check this we should support nested data types
        ).save(skip_validation=skip_validation)


def _create_default_output_port_from_prompt(
    node: Node, prompt_data: dict[str, Any], skip_validation: bool = True
) -> None:
    """Fallback: create the default 'response' output port for an LLM node."""
    response_format = prompt_data.get("response_format", "text")
    response_schema = prompt_data.get("response_schema")
    Port(
        node=node,
        key=_get_port_key_for_template(node, PortDirection.OUTPUT, "response"),
        display_name="response",
        direction=PortDirection.OUTPUT,
        data_schema=_output_data_schema(response_format, response_schema, node),
    ).save(skip_validation=skip_validation)


def _resolve_ref_port(
    node: Node,
    ref_port_id: UUID | str | None,
    direction: str,
    versions: QuerySet[GraphVersion] | None = None,
) -> Port | None:
    """Fetch a Port by ID for ref_port, raising ValidationError if not found.

    The port must sit on a live node of the subgraph's referenced version and
    face the same way. ``versions``, when given, further limits that version
    (for example to the caller's reference scope). Any other port answers
    like a missing one.
    """
    if not ref_port_id:
        return None
    not_found = f"Referenced port '{ref_port_id}' not found"
    if node.type != NodeType.SUBGRAPH or not node.ref_graph_version_id:
        raise ValidationError(not_found)
    ports = Port.no_workspace_objects.using("default").filter(
        node__graph_version_id=node.ref_graph_version_id,
        node__deleted=False,
        direction=direction,
    )
    if versions is not None:
        ports = ports.filter(node__graph_version__in=versions)
    try:
        return ports.get(pk=ref_port_id)
    except Port.DoesNotExist:
        raise ValidationError(not_found) from None


def _create_ports_from_fe_array(
    node: Node,
    ports_data: list[dict],
    organization: Any = None,
    workspace: Any = None,
    skip_validation: bool = True,
) -> None:
    """Create ports from FE data, preserving port metadata. A ``ref_port_id``
    resolves only in a version the caller's organization and workspace may
    reference."""
    versions = reference_versions(
        getattr(organization, "id", None), getattr(workspace, "id", None)
    )
    for pd in ports_data:
        if pd.get("ref_port_id"):
            Port(node=node, ref_port_id=pd["ref_port_id"])._validate_ref_port_allowed()
        port_kwargs: dict[str, Any] = {
            "node": node,
            "key": pd["key"],
            "display_name": pd["display_name"],
            "direction": pd["direction"],
            "data_schema": pd.get("data_schema", {}),
            "required": pd.get("required", True),
            "default_value": pd.get("default_value"),
            "metadata": pd.get("metadata", {}),
            "ref_port": _resolve_ref_port(
                node, pd.get("ref_port_id"), pd["direction"], versions
            ),
        }
        if pd.get("id"):
            port_kwargs["id"] = pd["id"]
        Port(**port_kwargs).save(skip_validation=skip_validation)


def _create_subgraph_ports(node: Node, ref_graph_version: GraphVersion) -> None:
    """Auto-create ports for a subgraph node from exposed ports."""
    exposed_map = get_exposed_ports_for_versions([ref_graph_version.id])
    exposed_ports = exposed_map.get(ref_graph_version.id, [])

    seen_names: set[str] = set()
    for ep in exposed_ports:
        display_name = ep["display_name"]
        # Handle duplicates
        base_name = display_name
        counter = 1
        while display_name in seen_names:
            display_name = f"{base_name}_{counter}"
            counter += 1
        seen_names.add(display_name)

        Port(
            node=node,
            key="custom",
            display_name=display_name,
            direction=ep["direction"],
            data_schema=ep.get("data_schema", {}),
            ref_port_id=ep.get("id"),
        ).save(skip_validation=True)


def _dedupe_name(name: str, seen: set[str]) -> str:
    """Return a unique display name, appending _1, _2, etc. if needed."""
    base, counter, result = name, 1, name
    while result in seen:
        result = f"{base}_{counter}"
        counter += 1
    seen.add(result)
    return result


def _create_subgraph_input_ports(
    node: Node, ref_graph_version: GraphVersion, skip_validation: bool = True
) -> None:
    """Auto-create input ports for a subgraph node from exposed input ports."""
    # Ports the linked version mirrors from a graph it may not use are skipped.
    exposed_map = get_exposed_ports_for_versions(
        [ref_graph_version.id], usable_only=True
    )
    exposed_ports = exposed_map.get(ref_graph_version.id, [])

    seen_names: set[str] = set()
    for ep in exposed_ports:
        if ep["direction"] != PortDirection.INPUT:
            continue
        display_name = _dedupe_name(ep["display_name"], seen_names)
        Port(
            node=node,
            key="custom",
            display_name=display_name,
            direction=PortDirection.INPUT,
            data_schema=ep.get("data_schema", {}),
            ref_port_id=ep.get("id"),
        ).save(skip_validation=skip_validation)


def _create_subgraph_output_ports(
    node: Node, ref_graph_version: GraphVersion, skip_validation: bool = True
) -> None:
    """Fallback: auto-create output ports for a subgraph node from exposed output ports."""
    # Ports the linked version mirrors from a graph it may not use are skipped.
    exposed_map = get_exposed_ports_for_versions(
        [ref_graph_version.id], usable_only=True
    )
    exposed_ports = exposed_map.get(ref_graph_version.id, [])

    seen_names: set[str] = set()
    for ep in exposed_ports:
        if ep["direction"] != PortDirection.OUTPUT:
            continue
        display_name = _dedupe_name(ep["display_name"], seen_names)
        Port(
            node=node,
            key="custom",
            display_name=display_name,
            direction=PortDirection.OUTPUT,
            data_schema=ep.get("data_schema", {}),
            ref_port_id=ep.get("id"),
        ).save(skip_validation=skip_validation)


def _validate_subgraph_fe_ports(
    ports_data: list[dict], ref_graph_version: GraphVersion
) -> None:
    """Validate that FE-sent ports have valid ref_port_ids matching exposed ports."""
    # A port the linked version mirrors from a graph it may not use does not
    # count as exposed.
    exposed_map = get_exposed_ports_for_versions(
        [ref_graph_version.id], usable_only=True
    )
    exposed_ports = exposed_map.get(ref_graph_version.id, [])
    exposed_port_ids = {ep["id"] for ep in exposed_ports}

    for pd in ports_data:
        ref_port_id = pd.get("ref_port_id")
        if ref_port_id and ref_port_id not in exposed_port_ids:
            raise ValidationError(f"Referenced port '{ref_port_id}' not found")


def _create_subgraph_input_ports_from_mappings(
    node: Node,
    input_mappings: list[dict[str, str | None]],
    ref_graph_version: GraphVersion | None = None,
    skip_validation: bool = True,
) -> None:
    """Create input ports for subgraph node from input_mappings list.

    Args:
        node: The subgraph node to create ports for.
        input_mappings: List of mappings with 'key' (port name) and 'value' (source ref or null).
        ref_graph_version: Optional referenced graph version to resolve ref_port_ids.
        skip_validation: If True, skip model-level validation.
    """
    # Build exposed input port lookup if ref_graph_version is available
    exposed_by_name: dict[str, Any] = {}
    if ref_graph_version:
        exposed_map = get_exposed_ports_for_versions(
            [ref_graph_version.id], usable_only=True
        )
        exposed_ports = exposed_map.get(ref_graph_version.id, [])
        exposed_by_name = {
            ep["display_name"]: ep["id"]
            for ep in exposed_ports
            if ep["direction"] == PortDirection.INPUT
        }

    for mapping in input_mappings:
        display_name = mapping["key"]
        Port(
            node=node,
            key="custom",
            display_name=display_name,
            direction=PortDirection.INPUT,
            data_schema={"type": "string"},
            ref_port_id=exposed_by_name.get(display_name) if display_name else None,
        ).save(skip_validation=skip_validation)


def _create_edges_from_input_mappings(
    node: Node, input_mappings: list[dict[str, str | None]]
) -> None:
    """Create edges based on explicit input_mappings.

    For each mapping:
    - Parse "NodeName.port_display_name" format
    - Find source node and port by name
    - Create edge from source port to target input port
    - Log warnings for invalid/missing references (don't fail)

    Args:
        node: The target node for which to create edges.
        input_mappings: List of mappings with 'key' (port name) and 'value' (source ref or null).
    """
    version = node.graph_version

    # Get all nodes in this version for lookup by name
    nodes_by_name = {
        n.name: n for n in Node.no_workspace_objects.filter(graph_version=version)
    }

    # Get target input ports by display_name
    target_input_ports = {
        p.display_name: p
        for p in Port.no_workspace_objects.filter(
            node=node, direction=PortDirection.INPUT
        )
    }

    for mapping in input_mappings:
        input_display_name = mapping["key"]
        source_ref = mapping["value"]

        if source_ref is None:
            # Globally exposed input, no edge
            logger.debug(
                "input_mapping_null_value",
                node=node.name,
                input_port=input_display_name,
                message="Globally exposed input, no edge created",
            )
            continue

        # Parse "NodeName.port_display_name"
        parts = source_ref.split(".", 1)
        if len(parts) != 2:
            logger.warning(
                "input_mapping_invalid_format",
                node=node.name,
                input_port=input_display_name,
                source_ref=source_ref,
                message="Expected format 'NodeName.port_display_name'",
            )
            continue

        source_node_name, source_port_name = parts

        # Find source node by name
        source_node = nodes_by_name.get(source_node_name)
        if not source_node:
            logger.warning(
                "input_mapping_source_node_not_found",
                node=node.name,
                input_port=input_display_name,
                source_node_name=source_node_name,
            )
            continue

        # Find source port by display_name
        source_port = Port.no_workspace_objects.filter(
            node=source_node,
            direction=PortDirection.OUTPUT,
            display_name=source_port_name,
        ).first()

        if not source_port:
            logger.warning(
                "input_mapping_source_port_not_found",
                node=node.name,
                input_port=input_display_name,
                source_node=source_node_name,
                source_port=source_port_name,
            )
            continue

        # Find target port
        target_port = target_input_ports.get(input_display_name)
        if not target_port:
            logger.warning(
                "input_mapping_target_port_not_found",
                node=node.name,
                input_port=input_display_name,
            )
            continue

        # Verify a NodeConnection exists (edges require an existing NC)
        nc_exists = NodeConnection.no_workspace_objects.filter(
            graph_version=version,
            source_node=source_node,
            target_node=node,
        ).exists()
        if not nc_exists:
            logger.warning(
                "input_mapping_no_node_connection",
                source_node=source_node_name,
                target_node=node.name,
                message="No NodeConnection exists; skipping edge creation",
            )
            continue

        # Create edge
        try:
            Edge(
                graph_version=version,
                source_port=source_port,
                target_port=target_port,
            ).save()
            logger.info(
                "input_mapping_edge_created",
                source_node=source_node_name,
                source_port=source_port_name,
                target_node=node.name,
                target_port=input_display_name,
            )
        except Exception as e:
            logger.warning(
                "input_mapping_edge_creation_failed",
                source_node=source_node_name,
                source_port=source_port_name,
                target_node=node.name,
                target_port=input_display_name,
                error=str(e),
            )


def _update_subgraph_input_mappings(
    node: Node, input_mappings: list[dict[str, str | None]]
) -> None:
    """Update subgraph input ports/edges using REPLACE strategy.

    Steps:
    1. Soft-delete all existing input ports (cascades to edges)
    2. Create new input ports from mapping keys
    3. Create new edges from mapping values

    Args:
        node: The subgraph node to update.
        input_mappings: New input mappings list of {key, value} dicts.
    """
    from django.db.models import Q

    now = timezone.now()

    # Get existing input ports
    existing_input_ports = Port.no_workspace_objects.filter(
        node=node, direction=PortDirection.INPUT
    )

    # Cascade-delete edges connected to input ports
    for port in existing_input_ports:
        Edge.no_workspace_objects.filter(
            Q(source_port=port) | Q(target_port=port)
        ).update(deleted=True, deleted_at=now)

    # Soft-delete input ports
    existing_input_ports.update(deleted=True, deleted_at=now)

    # Create new ports and edges from mappings
    _create_subgraph_input_ports_from_mappings(
        node, input_mappings, ref_graph_version=node.ref_graph_version
    )
    _create_edges_from_input_mappings(node, input_mappings)


def _replace_output_ports(
    node: Node,
    ports_data: list[dict],
    organization: Any = None,
    workspace: Any = None,
) -> None:
    """
    Replace ONLY output ports on a node, preserving input ports.

    This operation:
    1. Soft-deletes existing OUTPUT ports only
    2. Cascade soft-deletes edges connected to those output ports
    3. Creates new output ports from ports_data
    4. Leaves INPUT ports completely untouched

    Input ports are managed separately:
    - For subgraph nodes: via input_mappings
    - For LLM/atomic nodes: auto-generated from prompt template variables

    Output ports are configured explicitly:
    - User selects which outputs to expose from subgraph
    - User configures response format for LLM nodes

    Args:
        node: The node whose output ports should be replaced
        ports_data: List of new OUTPUT port definitions (validated by PortCreateSerializer)
                   Expected to contain only direction="output" ports
    """
    now = timezone.now()

    # Step 1: Get existing OUTPUT ports only (preserve input ports)
    existing_output_ports = Port.no_workspace_objects.filter(
        node=node, direction=PortDirection.OUTPUT
    )
    existing_output_port_ids = list(existing_output_ports.values_list("id", flat=True))

    # Step 2: Cascade soft-delete edges connected to output ports
    # Only delete edges where the OUTPUT port is involved (source or target)
    Edge.no_workspace_objects.filter(
        source_port_id__in=existing_output_port_ids
    ).update(deleted=True, deleted_at=now)
    Edge.no_workspace_objects.filter(
        target_port_id__in=existing_output_port_ids
    ).update(deleted=True, deleted_at=now)

    # Step 3: Soft-delete existing OUTPUT ports (input ports preserved)
    existing_output_ports.update(deleted=True, deleted_at=now)

    # Step 4: Create new output ports from FE-provided data
    # Note: Frontend should only send output ports in this array
    _create_ports_from_fe_array(node, ports_data, organization, workspace)


def _extract_variables(
    messages: list[dict], template_format: str | None = None
) -> list[str]:
    """Extract unique variable names from message contents, preserving order.

    When template_format is "jinja" or "jinja2", uses Jinja2 AST analysis to
    correctly identify input variables (excluding loop/set scoped vars).
    Otherwise falls back to {{variable}} placeholders.

    Handles new message format where content is an array of content items:
    [{
        "id": "msg-0",
        "role": "user",
        "content": [
            {"type": "text", "text": "What is {{city}}?"}
        ]
    }]
    """
    use_jinja = template_format in ("jinja", "jinja2")

    if use_jinja:
        from model_hub.utils.jinja_variables import extract_jinja_variables

        # Collect all text from messages, then do a single AST parse
        all_text = []
        for msg in messages:
            content = msg.get("content", [])
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        all_text.append(item.get("text", ""))
            elif isinstance(content, str):
                all_text.append(content)
        return extract_jinja_variables("\n".join(all_text))

    # Default: mustache {{ }} placeholders
    seen: set[str] = set()
    result: list[str] = []
    for msg in messages:
        content = msg.get("content", [])

        # Handle content array (new format)
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text", "")
                    for placeholder in iter_placeholders(text, require_name=True):
                        var = placeholder.name
                        if var not in seen:
                            seen.add(var)
                            result.append(var)
        # Legacy: Handle string content (should not happen with new serializer)
        elif isinstance(content, str):
            for placeholder in iter_placeholders(content, require_name=True):
                var = placeholder.name
                if var not in seen:
                    seen.add(var)
                    result.append(var)

    return result


def _get_port_key_for_template(
    node: Node, direction: str, fallback_key: str = "custom"
) -> str:
    """
    Get the appropriate port key based on the node's template port mode.

    Returns:
    - DYNAMIC mode: fallback_key (usually "custom")
    - STRICT mode: First key from template definition
    - EXTENSIBLE mode: First key from template definition or fallback_key
    """
    if node.type != NodeType.ATOMIC or not node.node_template:
        return fallback_key

    template = node.node_template
    if direction == PortDirection.INPUT:
        mode = template.input_mode
        definition = template.input_definition
    else:
        mode = template.output_mode
        definition = template.output_definition

    if mode == PortMode.DYNAMIC:
        return fallback_key

    # STRICT or EXTENSIBLE: use template-defined key
    if definition and len(definition) > 0:
        return definition[0]["key"]

    return fallback_key


def _build_prompt_config_snapshot(prompt_data: dict[str, Any]) -> dict[str, Any]:
    """Build the prompt_config_snapshot dict stored in PromptVersion.

    Matches the structure used by model_hub prompt template APIs:
    model config fields are nested under a ``configuration`` key.
    """
    configuration: dict[str, Any] = {}

    _CONFIG_KEYS = (
        "model",
        "temperature",
        "max_tokens",
        "top_p",
        "frequency_penalty",
        "presence_penalty",
        "response_format",
        "response_schema",
        "output_format",
        "tools",
        "tool_choice",
        "model_detail",
        "template_format",
    )
    for key in _CONFIG_KEYS:
        value = prompt_data.get(key)
        if value is not None:
            configuration[key] = value

    # Ensure response_format always has a default inside configuration
    configuration.setdefault("response_format", "text")

    # Build variable_names dict for the snapshot (model_hub convention)
    messages = prompt_data.get("messages", [])
    _tf = configuration.get("template_format")
    var_names = _extract_variables(messages, template_format=_tf)
    var_names_dict = prompt_data.get("variable_names") or {v: [] for v in var_names}

    return {
        "messages": messages,
        "configuration": configuration,
        "response_format": configuration.get("response_format", "text"),
        "response_schema": configuration.get("response_schema"),
        "variable_names": var_names_dict,
    }


def _saved_response_schema(schema_id: Any, node: Node) -> dict | None:
    """Return a saved schema that belongs to the node's agent, or None.

    The organization and workspace come from the graph that owns the node, so
    a node PATCH and a prompt version sync resolve an id in the same way. A
    graph without a workspace reads only schemas that have no workspace.
    """
    try:
        schema_uuid = UUID(str(schema_id))
    except ValueError:
        return None
    graph = node.graph_version.graph
    if graph.organization_id is None:
        return None
    saved = UserResponseSchema.no_workspace_objects.filter(
        workspace_scope_q(UserResponseSchema, graph.workspace),
        id=schema_uuid,
        organization_id=graph.organization_id,
    )
    schema = saved.values_list("schema", flat=True).first()
    return schema if isinstance(schema, dict) else None


def _output_data_schema(
    response_format: str | dict[str, Any] | None,
    response_schema: dict | None = None,
    node: Node | None = None,
) -> dict:
    """Return the output port data_schema based on response_format.

    Args:
        response_format: LLM output format. Options:
            - "text": Plain text (default) → {"type": "string"}
            - "json": Free-form JSON → {"type": "object"}
            - "json_schema": Structured JSON with schema → returns response_schema
            - dict with "schema" key: Custom schema → returns that schema
            - UUID string, or dict with "id" and no "schema" or "type": Saved
              schema reference → returns the saved schema
            Anything else → {"type": "string"}
        response_schema: JSON Schema (Draft 7) for structured outputs.
            Required when response_format="json_schema".
        node: Node that owns the port. A saved schema is read from the
            organization and workspace of its graph, so it needs a node.

    Returns:
        JSON schema describing the output port's data type.
    """
    if response_format == "json_schema" and response_schema:
        return response_schema
    if response_format == "json":
        return {"type": "object"}
    custom_schema: dict | None = None
    schema_id: Any = response_format
    if isinstance(response_format, dict):
        custom_schema = response_format.get("schema")
        # An explicit type decides the output format, so the id is not used.
        schema_id = None if "type" in response_format else response_format.get("id")
    if not custom_schema and schema_id is not None and node is not None:
        custom_schema = _saved_response_schema(schema_id, node)
    return custom_schema or {"type": "string"}


def _get_next_template_version(pt: PromptTemplate) -> str:
    """Return the next version string like 'v1', 'v2', etc."""
    count = PromptVersion.no_workspace_objects.filter(original_template=pt).count()
    return f"v{count + 1}"
