"""Port handler for eval nodes: every port derives from config["evaluators"]."""

from __future__ import annotations

from typing import Any, ClassVar

from django.core.exceptions import ValidationError

from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.services.engine.utils.eval_node_config import (
    OUTPUT_PORT_SCHEMA,
    input_refs,
    output_ports,
    resolve_evaluators,
)
from agent_playground.services.handlers._registry import register_handler
from agent_playground.services.handlers.base import (
    DerivedPort,
    DerivedPorts,
    NodePortHandler,
    refresh_connected_edges,
    sync_derived_ports,
)
from agent_playground.templates.eval_node import EVAL_TEMPLATE_NAME, is_eval_node


class EvalHandler(NodePortHandler):
    """One output per evaluator plus 'passthrough'; inputs from mappings."""

    derives_ports: ClassVar[bool] = True

    def derive_ports(self, config: Any) -> DerivedPorts:
        return DerivedPorts(
            inputs=[DerivedPort(name=ref) for ref in input_refs(config)],
            outputs=[
                DerivedPort(name=name, data_schema=dict(OUTPUT_PORT_SCHEMA))
                for name in output_ports(config)
            ],
        )

    def config_errors(
        self, config: Any, organization: Any, workspace: Any
    ) -> list[str]:
        _, errors = resolve_evaluators(
            config,
            getattr(organization, "id", None),
            getattr(workspace, "id", None),
            strict=False,
        )
        return errors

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
        sync_derived_ports(node, self.derive_ports(node.config), skip_validation)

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
        sync_derived_ports(node, self.derive_ports(node.config), skip_validation=True)
        refresh_connected_edges(node)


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
