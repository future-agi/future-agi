"""Shared EE agent runtime exports for Falcon AI and agentic evaluators.

Provides a neutral import surface (``ee.agent_runtime``) for ``AgentLoop`` and
``ToolContext`` so evaluation runners do not couple directly to ``ee.falcon_ai``
internals, while delegating ``AgentLoop`` resolution through
``ee.falcon_ai.agent`` so backwards-compatible imports and existing patches keep
working.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ai_tools.base import ToolContext

if TYPE_CHECKING:
    from ee.falcon_ai.agent import AgentLoop

__all__ = ["AgentLoop", "ToolContext", "unauthenticated_tool_context"]


def unauthenticated_tool_context() -> ToolContext:
    """Return a ``ToolContext`` sentinel with no user, organization, or workspace."""
    return ToolContext.unauthenticated()


def __getattr__(name: str) -> Any:
    if name == "AgentLoop":
        import ee.falcon_ai.agent as _agent_mod

        return _agent_mod.AgentLoop
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
