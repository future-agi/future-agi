"""The toolkit of an agent eval: a fixed list and nothing to discover."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ee.falcon_ai.toolkit.base import RunToolkit


def build_judge_toolkit(tools: Iterable[Any]) -> RunToolkit:
    toolkit = RunToolkit(tools)
    toolkit.page_tool_names = frozenset(tool.name for tool in toolkit.all_tools)
    for tool in toolkit.all_tools:
        toolkit.offer(tool)
    return toolkit
