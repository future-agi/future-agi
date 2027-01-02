"""Falcon's real tools, called directly: the proof that a task can be solved, and the
script for a rehearsal. The registry, the access checks and the views are the product's."""

from __future__ import annotations

import json
import time
from typing import Any

from ee.agent_bench.chat.world import World

# Their data holds only names and counts. What the model reads is the text.
_TEXT = frozenset({"read_trace_span", "explore_trace_legacy"})
# Before a list that our machine was too slow to finish is read again.
_PAUSES = (2.0, 8.0)


class NotMeasured(Exception):
    """A tool gave only a part of the data, because its time was up. What is missing
    is not zero, and no answer to it can be judged."""


def is_unfinished(data: Any) -> bool:
    """Whether a tool's result says that the search stopped before its end."""
    if not isinstance(data, dict):
        return False
    return data.get("query_complete") is False or any(
        is_unfinished(data.get(part)) for part in ("result", "metadata")
    )


class Tools:
    """``call(name, **arguments)`` gives what the tool gives, or raises. ``log`` keeps
    the calls, so that a scripted model can make them again."""

    def __init__(self, world: World, actor: str = "me"):
        from ai_tools.generated import register_generated_tools
        from ai_tools.registry import registry

        register_generated_tools()
        self._registry = registry
        self._world, self._actor = world, actor
        self.tools = {tool.name for tool in registry.list_all()}
        self.log: list[tuple[str, dict[str, Any]]] = []

    def _context(self) -> Any:
        from accounts.models.user import User
        from accounts.models.workspace import Workspace
        from ai_tools.base import ToolContext
        from tfc.middleware.workspace_context import set_workspace_context

        known = self._world.known
        user = User._base_manager.get(pk=known[self._actor].pk)
        workspace = Workspace._base_manager.select_related("organization").get(
            pk=known["workspace"].pk
        )
        set_workspace_context(
            workspace=workspace, organization=workspace.organization, user=user
        )
        return ToolContext(
            user=user,
            organization=workspace.organization,
            workspace=workspace,
            support_session=False,
        )

    def __call__(self, tool: str, **arguments: Any) -> Any:
        from tfc.middleware.workspace_context import clear_workspace_context

        self.log.append((tool, arguments))
        found = self._registry.get(tool)
        assert found is not None, f"there is no tool {tool}"
        for pause in (*_PAUSES, None):
            try:
                result = found.run(arguments, self._context())
            finally:
                clear_workspace_context()
            if not is_unfinished(result.data):
                break
            if pause is None:
                raise NotMeasured(f"{tool} could not read to the end")
            time.sleep(pause)
        if result.is_error:
            raise RuntimeError(f"{tool}: {result.content[:300]}")
        if tool in _TEXT or not isinstance(result.data, dict):
            return result.content
        # As the model sees it: text, not Python objects.
        data = json.loads(json.dumps(result.data, default=str))
        return data["result"] if set(data) == {"result"} else data
