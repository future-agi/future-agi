from __future__ import annotations

from typing import Any

from agent_playground.models.node import Node
from agent_playground.services.handlers.base import NodePortHandler
from agent_playground.services.node_crud import (
    _create_ports_from_fe_array,
    _create_ports_from_template,
)


class DefaultHandler(NodePortHandler):
    """Fallback handler for nodes without a specific registered handler.

    Uses FE-provided ports if available, otherwise falls back to
    template-based auto-creation for STRICT/EXTENSIBLE templates.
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
        ports_data = data.get("ports", [])
        if ports_data:
            _create_ports_from_fe_array(
                node,
                ports_data,
                organization=organization,
                workspace=workspace,
                skip_validation=skip_validation,
            )
        elif node.node_template:
            _create_ports_from_template(node, skip_validation)
