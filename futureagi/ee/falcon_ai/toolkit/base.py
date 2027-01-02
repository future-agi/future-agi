"""The tools of one run: which may be called and which are sent with a schema."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from difflib import get_close_matches
from typing import Any

from ee.falcon_ai.tool_schema import tools_form
from ee.falcon_ai.toolkit.connectors import is_connector_tool, offered_form
from ee.falcon_ai.toolkit.results import RunResults

# The same estimate as ContextManager.estimate_tools_tokens.
_CHARS_PER_TOKEN = 3.5
_MAX_SENTENCE_CHARS = 1_000
_MAX_TOOL_NAME_CHARS = 64
_SENTENCE_END = re.compile(r"(?<=[a-z0-9)`'\"])(?<!e\.g)(?<!i\.e)\. |\n")


def schema_of(tool: Any) -> dict[str, Any]:
    """The tool as the model reads it, in the form both providers' clients take."""
    schema = tool.input_schema
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": (
                schema
                if schema.get("properties")
                else {"type": "object", "properties": {}}
            ),
        },
    }


def schema_tokens(tool: Any) -> int:
    """Of the schema as it is sent, which writes out what it only refers to."""
    [sent] = tools_form([schema_of(tool)])
    return int(len(json.dumps(sent, default=str)) / _CHARS_PER_TOKEN) + 1


def first_sentence(text: Any, limit: int = 120) -> str:
    start = str(text or "")[:_MAX_SENTENCE_CHARS].strip()
    sentence = _SENTENCE_END.split(start, maxsplit=1)[0]
    return " ".join(sentence.split())[:limit].rstrip(" .")


class RunToolkit:
    """``Toolkit`` of ``ee.agent_runtime.contracts``.

    ``offered`` only grows and keeps its order: the start of every request of a
    turn stays the same. Look tools up in ``all_tools`` or with ``find``.
    """

    def __init__(
        self,
        tools: Iterable[Any],
        *,
        page_tool_names: Iterable[str] = (),
        max_schema_tokens: int | None = None,
    ):
        self.results = RunResults()
        self.all_tools: list[Any] = []
        self.offered: list[Any] = []
        self.page_tool_names = frozenset(page_tool_names)
        self._by_name: dict[str, Any] = {}
        self._offered_names: set[str] = set()
        self._max_schema_tokens = max_schema_tokens
        self._schema_tokens = 0
        self._index = ""
        for tool in tools:
            self._include(tool)
        self._include(self.results.read_tool)

    def _include(self, tool: Any) -> None:
        if tool.name not in self._by_name:
            self._by_name[tool.name] = tool
            self.all_tools.append(tool)

    def find(self, name: str) -> Any | None:
        return self._by_name.get(name)

    def near_names(self, name: str, limit: int = 3) -> list[str]:
        """Names like ``name``, for the answer to a call that names no tool."""
        name = name[:_MAX_TOOL_NAME_CHARS]
        words = set(name.lower().split("_"))
        close = get_close_matches(name, self._by_name, n=limit, cutoff=0.6)
        shared = sorted(
            (known for known in self._by_name if known not in close),
            key=lambda known: -len(words & set(known.lower().split("_"))),
        )
        shared = [n for n in shared if len(words & set(n.lower().split("_"))) > 1]
        return [*close, *shared][:limit]

    @property
    def schema_tokens(self) -> int:
        """Tokens of the schemas that are offered so far."""
        return self._schema_tokens

    def index_text(self) -> str:
        return self._index

    def offer(self, tool: Any) -> None:
        self.try_offer(tool)

    def is_offered(self, name: str) -> bool:
        return name in self._offered_names

    def try_offer(self, tool: Any) -> bool:
        """Send this tool's schema from the next model call on, if it fits."""
        own = self._by_name.get(tool.name)
        if own is None:
            return False
        if tool.name in self._offered_names:
            return True
        shown = offered_form(own) if is_connector_tool(own) else own
        tokens = schema_tokens(shown)
        limit = self._max_schema_tokens
        if limit is not None and self._schema_tokens + tokens > limit:
            return False
        self._schema_tokens += tokens
        self._offered_names.add(tool.name)
        self.offered.append(shown)
        return True
