from __future__ import annotations

from typing import Any

from agent_playground.models.choices import PortDirection
from agent_playground.models.node import Node
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.services.node_crud import (
    _create_ports_from_fe_array,
    _merge_template_ports,
    _replace_output_ports,
)


class DefaultHandler(NodePortHandler):
    """Fallback handler for nodes without a specific registered handler.

    Creates template-defined ports merged with FE ports by key.
    """

    def handle(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
        skip_validation: bool = True,
    ) -> None:
        _create_ports_from_fe_array(
            node,
            _merge_template_ports(node, data.get("ports", [])),
            organization=organization,
            workspace=workspace,
            skip_validation=skip_validation,
        )

    def handle_update(
        self,
        node: Node,
        data: dict[str, Any],
        user: Any,
        organization: Any,
        workspace: Any,
    ) -> None:
        if "ports" in data:
            _replace_output_ports(
                node,
                _merge_template_ports(node, data["ports"], PortDirection.OUTPUT),
                organization,
                workspace,
            )
