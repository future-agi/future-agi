from __future__ import annotations

from typing import Any, Final

from django.core.exceptions import ValidationError

from agent_playground.models.choices import PortDirection
from agent_playground.models.node import Node
from agent_playground.services.engine.utils.code_execution import code_config_errors
from agent_playground.services.handlers._registry import register_handler
from agent_playground.services.handlers.default import DefaultHandler
from agent_playground.templates.code_execution import (
    CODE_EXECUTION_TEMPLATE_NAME,
    CODE_NODE_DISABLED_MESSAGE,
    CODE_OUTPUT_KEY,
    code_node_enabled,
)

ONLY_RESULT_OUTPUT_MESSAGE: Final = (
    f"Code nodes have one output port, '{CODE_OUTPUT_KEY}'; "
    "other output ports are not supported."
)


def _check_code_node(node: Node, data: dict[str, Any]) -> None:
    """Refuse the write while code nodes are off or it breaks a code-node rule."""
    if not code_node_enabled(node.graph_version.graph.organization_id):
        raise ValidationError(CODE_NODE_DISABLED_MESSAGE)
    errors = code_config_errors(node.config, partial=True)
    if errors:
        raise ValidationError("Invalid code node config: " + "; ".join(errors))
    if any(
        port.get("direction") == PortDirection.OUTPUT
        and port.get("key") != CODE_OUTPUT_KEY
        for port in data.get("ports") or []
    ):
        raise ValidationError(ONLY_RESULT_OUTPUT_MESSAGE)


class CodeExecutionHandler(DefaultHandler):
    """DefaultHandler ports for code nodes, behind the code-node flag."""

    def handle(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
        skip_validation: bool = True,
    ) -> None:
        _check_code_node(node, data)
        super().handle(node, data, user, organization, workspace, skip_validation)

    def handle_update(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
    ) -> None:
        _check_code_node(node, data)
        super().handle_update(node, data, user, organization, workspace)


register_handler(CodeExecutionHandler(), template_name=CODE_EXECUTION_TEMPLATE_NAME)
