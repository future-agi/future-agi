from __future__ import annotations

import abc
from typing import Any

from agent_playground.models.node import Node


class NodePortHandler(abc.ABC):
    """Base class for node port creation handlers.

    Each handler knows how to create ports (and optional side entities)
    for a specific node template or node type.
    """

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
