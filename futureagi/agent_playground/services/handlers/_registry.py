from __future__ import annotations

import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_playground.services.handlers.base import NodePortHandler

# template name -> handler instance
_TEMPLATE_HANDLERS: dict[str, NodePortHandler] = {}
# NodeType value -> handler instance
_TYPE_HANDLERS: dict[str, NodePortHandler] = {}
# fallback handler (cached)
_default_handler: NodePortHandler | None = None

_lock = threading.Lock()
_loaded = False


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


def _ensure_handlers_loaded() -> None:
    """Lazy-import all handler modules to trigger registration."""
    global _loaded, _default_handler
    if _loaded:
        return
    with _lock:
        if _loaded:
            return  # type: ignore[unreachable]
        import agent_playground.services.handlers.llm_prompt  # noqa: F401
        import agent_playground.services.handlers.subgraph  # noqa: F401
        from agent_playground.services.handlers.default import DefaultHandler

        _default_handler = DefaultHandler()
        _loaded = True


def get_handler(
    template_name: str | None = None,
    node_type: str | None = None,
) -> NodePortHandler:
    """Look up a handler.

    Priority: template name > node type > default.
    Always returns a handler — falls back to cached DefaultHandler.
    """
    _ensure_handlers_loaded()
    if template_name and template_name in _TEMPLATE_HANDLERS:
        return _TEMPLATE_HANDLERS[template_name]
    if node_type and node_type in _TYPE_HANDLERS:
        return _TYPE_HANDLERS[node_type]
    return _default_handler  # type: ignore[return-value]
