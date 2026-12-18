"""Port handler for eval nodes: every port derives from config["evaluators"]."""

from __future__ import annotations

from typing import Any, ClassVar

from django.core.exceptions import ValidationError

from agent_playground.models.choices import PortDirection
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.services.engine.utils.eval_node_config import (
    OUTPUT_PORT_SCHEMA,
    input_refs,
    output_ports,
    resolve_evaluators,
)
from agent_playground.services.handlers._registry import register_handler
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.services.node_crud import (
    _auto_create_edges_for_node,
    _soft_delete_ports,
)
from agent_playground.templates.eval_node import EVAL_TEMPLATE_NAME, is_eval_node


class EvalHandler(NodePortHandler):
    """One output per evaluator plus 'passthrough'; inputs from mappings."""

    derives_ports: ClassVar[bool] = True

    def handle(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
        skip_validation: bool = True,
    ) -> None:
        _apply_config(node)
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
        _apply_config(node)
        _sync_ports(node, skip_validation=True)
        _auto_create_edges_for_node(node)
        for nc in NodeConnection.no_workspace_objects.filter(
            source_node=node
        ).select_related("target_node"):
            _auto_create_edges_for_node(nc.target_node)


def _apply_config(node: Node) -> None:
    """Check config against the graph's organisation; pin unpinned versions."""
    graph = node.graph_version.graph
    resolved, errors = resolve_evaluators(
        node.config, graph.organization_id, graph.workspace_id, strict=False
    )
    if errors:
        raise ValidationError(errors)
    pinned = False
    for item in resolved:
        if item.spec.get("version_number") is None and item.version is not None:
            item.spec["version_number"] = item.version.version_number
            pinned = True
    if pinned:
        node.save(update_fields=["config"], skip_validation=True)


def _sync_ports(node: Node, skip_validation: bool) -> None:
    """Diff live ports against config by (direction, name); kept ports keep ids and edges."""
    outputs = output_ports(node.config)
    inputs = input_refs(node.config)
    desired = {(PortDirection.OUTPUT, name) for name in outputs} | {
        (PortDirection.INPUT, ref) for ref in inputs
    }
    live = list(Port.no_workspace_objects.filter(node=node))
    _soft_delete_ports(
        [port for port in live if (port.direction, port.display_name) not in desired]
    )
    existing = {(port.direction, port.display_name) for port in live}
    for name in outputs:
        if (PortDirection.OUTPUT, name) not in existing:
            Port(
                node=node,
                key="custom",
                display_name=name,
                direction=PortDirection.OUTPUT,
                data_schema=dict(OUTPUT_PORT_SCHEMA),
            ).save(skip_validation=skip_validation)
    for ref in inputs:
        if (PortDirection.INPUT, ref) not in existing:
            Port(
                node=node,
                key="custom",
                display_name=ref,
                direction=PortDirection.INPUT,
                data_schema={},
            ).save(skip_validation=skip_validation)


def eval_activation_errors(nodes: list[Node], version: GraphVersion) -> list[str]:
    """Strict config errors for every eval node in the version."""
    eval_nodes = [node for node in nodes if is_eval_node(node)]
    if not eval_nodes:
        return []
    graph = version.graph
    errors: list[str] = []
    for node in eval_nodes:
        _, node_errors = resolve_evaluators(
            node.config, graph.organization_id, graph.workspace_id, strict=True
        )
        errors.extend(f"Node '{node.name}': {error}" for error in node_errors)
    return errors


register_handler(EvalHandler(), template_name=EVAL_TEMPLATE_NAME)
