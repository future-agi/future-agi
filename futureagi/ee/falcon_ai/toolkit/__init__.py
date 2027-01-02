"""What a v2 agent run may call, what it is shown, and where its results stay.

Interfaces: ``ResultStore``, ``StoredResult`` and ``Toolkit`` in
``ee.agent_runtime.contracts``. Importing this package loads neither Django
models nor the Falcon chat modules, so evals can use ``judge_toolkit`` on an
install without the Falcon app.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ee.agent_runtime.contracts import Toolkit

__all__ = ["chat_toolkit", "judge_toolkit"]


def chat_toolkit(
    *,
    tool_context: Any,
    catalogue_tools: Iterable[Any],
    page_tools: Iterable[Any],
    mcp_tools: Iterable[Any],
    recent_names: Iterable[str],
    search_memory: Any = None,
    page: str = "",
) -> Toolkit:
    """The toolkit of one chat turn.

    Reads plan features from the database: call it off the event loop.

    catalogue_tools: every registered platform tool (``registry.list_all()``).
    page_tools: what today's mode would have loaded, held modes included. They
        only decide ``page_tool_names`` and whether this is an Imagine chat.
    page: the page name of the chat context. The tools of that page are offered
        from the start. Left out, or a page without tools of its own: only the core.
    recent_names: tools of a confirmed or held request first, then those of the
        last messages. They are offered with their schema.
    search_memory: the read-only tool of ``ee.falcon_ai.memory``, if any.
    """
    from ee.falcon_ai.toolkit.chat import build_chat_toolkit

    return build_chat_toolkit(
        tool_context=tool_context,
        catalogue_tools=catalogue_tools,
        page_tools=page_tools,
        mcp_tools=mcp_tools,
        recent_names=recent_names,
        search_memory=search_memory,
        page=page,
    )


def judge_toolkit(*, tools: Iterable[Any]) -> Toolkit:
    """The caller's tools plus ``read_result``. Nothing else can be reached."""
    from ee.falcon_ai.toolkit.judge import build_judge_toolkit

    return build_judge_toolkit(tools)
