"""Port handler and activation validation for the conditional (If/Else) node."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError

from agent_playground.models.choices import PortDirection
from agent_playground.models.edge import Edge
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.services.engine.utils.conditions import (
    branch_ports,
    config_errors,
    config_references,
    default_config,
)
from agent_playground.services.handlers._registry import register_handler
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.services.node_crud import (
    _auto_create_edges_for_node,
    _soft_delete_ports,
)
from agent_playground.templates.conditional import (
    CONDITIONAL_TEMPLATE_NAME,
    is_conditional_node,
)


def _raise_if_invalid(config: Any) -> None:
    errors = config_errors(config, strict=False)
    if errors:
        raise ValidationError(errors)


def _sync_ports(node: Node, skip_validation: bool) -> None:
    desired_outputs = branch_ports(node.config)
    desired_inputs = config_references(node.config)

    existing_ports = {
        (p.direction, p.display_name): p
        for p in Port.no_workspace_objects.filter(node=node)
    }

    desired_keys = {(PortDirection.OUTPUT, name) for name, _ in desired_outputs} | {
        (PortDirection.INPUT, ref) for ref in desired_inputs
    }

    to_delete = [
        port for key, port in existing_ports.items() if key not in desired_keys
    ]
    if to_delete:
        _soft_delete_ports(to_delete)

    for branch_id, meta in desired_outputs:
        existing = existing_ports.get((PortDirection.OUTPUT, branch_id))
        if existing is None:
            Port(
                node=node,
                key="custom",
                display_name=branch_id,
                direction=PortDirection.OUTPUT,
                data_schema={"type": "object"},
                metadata=meta,
            ).save(skip_validation=skip_validation)
        elif existing.metadata != meta:
            existing.metadata = meta
            existing.save(update_fields=["metadata"], skip_validation=True)

    for ref in desired_inputs:
        if (PortDirection.INPUT, ref) not in existing_ports:
            Port(
                node=node,
                key="custom",
                display_name=ref,
                direction=PortDirection.INPUT,
                data_schema={},
            ).save(skip_validation=skip_validation)


class ConditionalHandler(NodePortHandler):
    """Derive input and output ports of a conditional node from its config."""

    derives_ports = True

    def handle(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
        skip_validation: bool = True,
    ) -> None:
        if isinstance(node.config, dict) and "branches" not in node.config:
            node.config = {**node.config, **default_config()}
            node.save(update_fields=["config"], skip_validation=True)

        _raise_if_invalid(node.config)
        _sync_ports(node, skip_validation)

    def handle_update(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
    ) -> None:
        if "config" not in data:
            return

        _raise_if_invalid(node.config)
        _sync_ports(node, skip_validation=True)
        _auto_create_edges_for_node(node)

        for nc in NodeConnection.no_workspace_objects.filter(
            source_node=node
        ).select_related("target_node"):
            _auto_create_edges_for_node(nc.target_node)


def conditional_activation_errors(
    nodes: list[Node], version: GraphVersion
) -> list[str]:
    """Validate conditional nodes and their outgoing connections for activation."""
    conditionals = [n for n in nodes if is_conditional_node(n)]
    if not conditionals:
        return []

    errors: list[str] = []
    for node in conditionals:
        for err in config_errors(node.config, strict=True):
            errors.append(f"Node '{node.name}': {err}")

    cond_ids = [n.id for n in conditionals]
    connections = NodeConnection.no_workspace_objects.filter(
        graph_version=version, source_node_id__in=cond_ids
    ).select_related("source_node", "target_node")
    for nc in connections:
        has_edge = Edge.no_workspace_objects.filter(
            graph_version=version,
            source_port__node_id=nc.source_node_id,
            target_port__node_id=nc.target_node_id,
        ).exists()
        if not has_edge:
            errors.append(
                f"Node '{nc.target_node.name}' is connected to conditional "
                f"'{nc.source_node.name}' but uses none of its branches; "
                f"reference {{{{{nc.source_node.name}.<branch>}}}} in its inputs"
            )

    return errors


register_handler(ConditionalHandler(), template_name=CONDITIONAL_TEMPLATE_NAME)
