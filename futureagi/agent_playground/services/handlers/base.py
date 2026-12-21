from __future__ import annotations

import abc
from typing import Any, ClassVar

from agent_playground.models.node import Node
from agent_playground.services.node_crud import _replace_output_ports

DERIVED_PORTS_MESSAGE = (
    "Ports of this node are derived from its config and cannot be edited"
)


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
