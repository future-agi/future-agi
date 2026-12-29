from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any, ClassVar

from agent_playground.models.choices import PortDirection
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.services.node_crud import (
    _auto_create_edges_for_node,
    _replace_output_ports,
    _soft_delete_ports,
)

DERIVED_PORTS_MESSAGE = (
    "Ports of this node are derived from its config and cannot be edited"
)


@dataclass(frozen=True)
class DerivedPort:
    name: str
    # The template port key it fills; "custom" for a user-named port.
    key: str = "custom"
    metadata: dict[str, Any] = field(default_factory=dict)
    data_schema: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DerivedPorts:
    inputs: list[DerivedPort] = field(default_factory=list)
    outputs: list[DerivedPort] = field(default_factory=list)


class NodePortHandler(abc.ABC):
    """Base class for node port creation handlers.

    Each handler knows how to create ports (and optional side entities)
    for a specific node template or node type.
    """

    # Only the llm_prompt handler owns a PromptTemplateNode.
    accepts_prompt_template: ClassVar[bool] = False
    # Ports are derived from config; clients cannot set or rename them.
    derives_ports: ClassVar[bool] = False

    @abc.abstractmethod
    def handle(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
        skip_validation: bool = True,
    ) -> None:
        """Create everything needed for this node template (ports, side entities, etc)."""
        ...

    def handle_update(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
    ) -> None:
        """Apply handler-owned PATCH fields; the default replaces output ports.

        user/organization/workspace are passed for handlers needing request scope.
        """
        if "ports" in data:
            _replace_output_ports(node, data["ports"], organization, workspace)

    def derive_ports(self, config: Any) -> DerivedPorts:
        """Ports implied by ``config``; pure, called only once config is valid."""
        return DerivedPorts()

    def validate_draft_config(self, node: Node) -> None:
        """Check a written node's config; a draft may still be incomplete."""
        node._validate_config_schema(partial=True)

    def config_errors(
        self, config: Any, organization: Any, workspace: Any
    ) -> list[str]:
        """Config errors that need request scope; empty when valid."""
        return []


def sync_derived_ports(node: Node, ports: DerivedPorts, skip_validation: bool) -> None:
    """Make the node's live ports match ``ports`` by (direction, name).

    Kept ports keep their ids and edges; the rest are soft-deleted with
    their edges, missing ones are created and changed metadata is saved.
    """
    live = {
        (port.direction, port.display_name): port
        for port in Port.no_workspace_objects.filter(node=node)
    }
    desired = [(PortDirection.OUTPUT, port) for port in ports.outputs] + [
        (PortDirection.INPUT, port) for port in ports.inputs
    ]
    desired_keys = {(direction, port.name) for direction, port in desired}
    _soft_delete_ports([port for key, port in live.items() if key not in desired_keys])
    for direction, port in desired:
        existing = live.get((direction, port.name))
        if existing is None:
            Port(
                node=node,
                key=port.key,
                display_name=port.name,
                direction=direction,
                data_schema=dict(port.data_schema),
                metadata=dict(port.metadata),
            ).save(skip_validation=skip_validation)
        elif existing.metadata != port.metadata:
            existing.metadata = dict(port.metadata)
            existing.save(update_fields=["metadata"], skip_validation=True)


def refresh_connected_edges(node: Node) -> None:
    """Re-match edges into the node and into every node it connects to."""
    _auto_create_edges_for_node(node)
    for nc in NodeConnection.no_workspace_objects.filter(
        source_node=node
    ).select_related("target_node"):
        _auto_create_edges_for_node(nc.target_node)
