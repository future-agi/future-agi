from __future__ import annotations

import functools
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_playground.services.handlers.base import NodePortHandler

# template name -> handler instance
_TEMPLATE_HANDLERS: dict[str, NodePortHandler] = {}
# NodeType value -> handler instance
_TYPE_HANDLERS: dict[str, NodePortHandler] = {}


def register_handler(
    handler: NodePortHandler,
    *,
    template_name: str | None = None,
    node_type: str | None = None,
) -> None:
    """Register a handler by template name and/or node type."""
    if template_name:
        _TEMPLATE_HANDLERS[template_name] = handler
    if node_type:
        _TYPE_HANDLERS[node_type] = handler


@functools.cache
def _load_handlers() -> NodePortHandler:
    """Import the handler modules once so they register; return the default."""
    import agent_playground.services.handlers.code_execution  # noqa: F401
    import agent_playground.services.handlers.conditional  # noqa: F401
    import agent_playground.services.handlers.eval_node  # noqa: F401
    import agent_playground.services.handlers.http_request  # noqa: F401
    import agent_playground.services.handlers.llm_prompt  # noqa: F401
    import agent_playground.services.handlers.subgraph  # noqa: F401
    from agent_playground.services.handlers.default import DefaultHandler

    return DefaultHandler()


def get_handler(
    template_name: str | None = None,
    node_type: str | None = None,
) -> NodePortHandler:
    """Look up a handler.

    Priority: template name > node type > default.
    Always returns a handler — falls back to the cached DefaultHandler.
    """
    default_handler = _load_handlers()
    if template_name and template_name in _TEMPLATE_HANDLERS:
        return _TEMPLATE_HANDLERS[template_name]
    if node_type and node_type in _TYPE_HANDLERS:
        return _TYPE_HANDLERS[node_type]
    return default_handler
