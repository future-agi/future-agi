"""``tool_search``: find a tool, read what it does and have its schema sent."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ee.falcon_ai.toolkit.base import first_sentence
from ee.falcon_ai.toolkit.clean import clean_text, clean_value
from ee.falcon_ai.toolkit.connectors import (
    clean_name,
    connector_name,
    is_connector_tool,
)

if TYPE_CHECKING:
    from ee.falcon_ai.toolkit.chat import ChatToolkit

SEARCH_TOOL_NAME = "tool_search"
CONNECTOR_AREA = "connected_apps"
_MAX_FOUND = 5
_MAX_NAMED = 10
_MAX_ALSO = 10
_MAX_QUERY_WORDS = 40
_MAX_SCHEMA_CHARS = 6_000

# How people say it -> how the tools say it.
_ALIASES = {
    "alert": "alert slack monitor",
    "allowance": "budget limit",
    "annotate": "annotation queue label",
    "bill": "usage cost",
    "billing": "usage cost",
    "bug": "error cluster",
    "call": "call execution session simulation",
    "cap": "budget limit",
    "chart": "dashboard widget metrics",
    "chat": "session trace",
    "cheap": "cost",
    "colleague": "user member",
    "conversation": "session trace",
    "credential": "key provider",
    "crash": "error",
    "deploy": "production version label",
    "document": "knowledge docs",
    "duplicate": "clone copy duplicate",
    "erase": "delete",
    "evaluator": "eval template",
    "example": "rows dataset",
    "expensive": "cost usage",
    "fail": "error failed",
    "failure": "error cluster",
    "fallback": "routing gateway",
    "file": "knowledge upload",
    "golden": "dataset",
    "grade": "eval score",
    "graph": "dashboard widget metrics",
    "human": "annotation queue",
    "incident": "error cluster alert",
    "invite": "invite user member",
    "invoice": "usage cost",
    "issue": "error cluster",
    "judge": "eval template",
    "kb": "knowledge",
    "latency": "metrics latency",
    "live": "production",
    "llm": "model gateway",
    "logs": "request log",
    "metric": "metrics eval",
    "money": "usage cost",
    "monitor": "alert eval task",
    "notify": "alert slack",
    "optimise": "optimization optimize",
    "optimize": "optimization",
    "permission": "user role member",
    "person": "user member",
    "persona": "persona simulation scenario",
    "pii": "guardrail",
    "plot": "dashboard widget",
    "price": "cost usage",
    "quality": "eval score",
    "quota": "budget limit usage",
    "release": "version label production",
    "remember": "memory",
    "remove": "delete remove",
    "replay": "run simulation",
    "revert": "version label",
    "review": "annotation queue review",
    "rollback": "version label",
    "safety": "guardrail eval",
    "simulate": "simulation environment scenario run",
    "slow": "latency metrics",
    "speed": "latency metrics",
    "spend": "cost usage budget",
    "sql": "sql",
    "synthetic": "synthetic dataset generate",
    "team": "user member workspace",
    "teammate": "user member",
    "test": "simulation evaluation run",
    "toxicity": "eval template",
    "tune": "optimization",
    "undo": "delete revert",
    "voice": "call simulation",
}
_FILLER = frozenset(
    "a an and any are as at be by can could did do does for from get give has have how "
    "i in is it its last let many me most much my of on or our out please show so some "
    "tell than that the their them then there these they this those to us was we were "
    "what when where which who why will with would you your tool tools".split()
)


def _stem(word: str) -> str:
    for ending, instead in (("ies", "y"), ("sses", "ss"), ("ing", ""), ("ed", "")):
        if word.endswith(ending) and len(word) - len(ending) > 3:
            return word[: -len(ending)] + instead
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _words(text: Any) -> list[str]:
    return [_stem(word) for word in re.findall(r"[a-z0-9]+", str(text).lower())]


_ALIAS_WORDS = {_stem(word): _words(means) for word, means in _ALIASES.items()}


def _query_words(query: str) -> dict[str, float]:
    """The words to look for. A word we added counts less than one that was said."""
    said = [
        _stem(word)
        for word in re.findall(r"[a-z0-9]+", query.lower())
        if word not in _FILLER
    ][:_MAX_QUERY_WORDS]
    wanted = dict.fromkeys(said, 1.0)
    for word in said:
        for other in _ALIAS_WORDS.get(word, ()):
            wanted.setdefault(other, 0.6)
    return wanted


class ToolSearchInput(PydanticBaseModel):
    query: str | None = Field(
        default=None, description="What you want to do, in a few words"
    )
    area: str | None = Field(
        default=None,
        description="Only this area of the tool index, or this connected app",
    )
    names: list[str] | None = Field(
        default=None, description="Exact tool names. Use this when you know them"
    )


class ToolSearchTool(BaseTool):
    name = SEARCH_TOOL_NAME
    description = (
        "Finds tools that are not in your tool list yet and adds them to it. Give "
        "exact names from the tool index, or say what you want to do. Returns what "
        "each tool does and its parameters."
    )
    category = "context"
    input_model = ToolSearchInput
    annotations: ClassVar[dict[str, Any]] = {
        "readOnlyHint": True,
        "destructiveHint": False,
    }
    is_read_only = True
    uses_database = False

    def __init__(self, toolkit: ChatToolkit):
        self._toolkit = toolkit

    def _clean_params(self, raw_params: dict) -> dict:
        cleaned: dict = clean_value(super()._clean_params(raw_params))
        return cleaned

    def execute(self, params: PydanticBaseModel, context: ToolContext) -> ToolResult:
        """``data["connector_tools"]`` says whether the text holds outside words."""
        assert isinstance(params, ToolSearchInput)
        notes: list[str] = []
        found: list[Any] = []
        also: list[Any] = []
        if params.names:
            found, notes = self._by_names(params.names[:_MAX_NAMED])
        if not found and (params.query or params.area):
            ranked = self._ranked(params.query or "", params.area)
            if ranked is None:
                notes.append(f"There is no area '{clean_name(params.area)}'.")
                ranked = (params.query and self._ranked(params.query, None)) or []
            found, also = ranked[:_MAX_FOUND], ranked[_MAX_FOUND:][:_MAX_ALSO]
        if not found and not notes:
            notes.append(
                "No tool matches. Try other words, or read the names in the tool "
                "index. If none fits, the platform has no tool for this: say so."
                if params.query or params.area
                else "Give a query, an area or exact names."
            )
        not_offered: list[str] = []
        blocks = []
        for tool in found:
            known = self._toolkit.is_offered(tool.name)
            fits = self._toolkit.try_offer(tool)
            if not fits:
                not_offered.append(tool.name)
            blocks.append(self._describe(tool, known=known, fits=fits))
        if also:
            # Of a connector tool only the name, as in the index.
            blocks.append(
                "Also possible:\n"
                + "\n".join(
                    clean_name(tool.name)
                    if is_connector_tool(tool)
                    else f"{tool.name}: {first_sentence(tool.description)}"
                    for tool in also
                )
            )
        # The description of a connector tool is somebody else's text.
        return ToolResult(
            content=clean_text("\n\n".join([*notes, *blocks])),
            data={
                "tools": [tool.name for tool in found],
                "not_offered": not_offered,
                "connector_tools": any(is_connector_tool(tool) for tool in found),
            },
        )

    def _candidates(self) -> list[Any]:
        own = {self.name, self._toolkit.results.read_tool.name}
        return [tool for tool in self._toolkit.all_tools if tool.name not in own]

    def _by_names(self, names: list[str]) -> tuple[list[Any], list[str]]:
        cleaned = {
            clean_name(tool.name): tool
            for tool in self._candidates()
            if is_connector_tool(tool)
        }
        found, notes = [], []
        for raw in dict.fromkeys(str(name).strip() for name in names):
            tool = self._toolkit.find(raw) or cleaned.get(raw)
            if tool is not None:
                found.append(tool)
            elif raw in self._toolkit.not_in_plan:
                notes.append(f"{raw} is not available on this organization's plan.")
            else:
                near = [clean_name(name) for name in self._toolkit.near_names(raw)]
                hint = f" Close names: {', '.join(near)}." if near else ""
                notes.append(f"There is no tool '{clean_name(raw)}'.{hint}")
        return found, notes

    def _area_tools(self, area: str) -> list[Any] | None:
        wanted = clean_name(area).lower()
        if wanted in (CONNECTOR_AREA, "connectors", "connector", "mcp_external"):
            return [tool for tool in self._candidates() if is_connector_tool(tool)]
        tools = [
            tool
            for tool in self._candidates()
            if wanted
            == (
                connector_name(tool) if is_connector_tool(tool) else tool.category
            ).lower()
        ]
        return tools or None

    def _ranked(self, query: str, area: str | None) -> list[Any] | None:
        """Best match first; None when there is no such area."""
        everything = self._candidates()
        tools = everything if not area else self._area_tools(area)
        if tools is None:
            return None
        wanted = _query_words(query)
        if not wanted:
            return tools
        texts = {
            tool.name: (
                set(_words(tool.name)),
                set(_words(tool.category))
                | set(_words(first_sentence(tool.description))),
                set(_words(tool.description)),
            )
            for tool in everything
        }
        spread = Counter(
            word for parts in texts.values() for word in set().union(*parts)
        )

        def score(tool: Any) -> float:
            name, sentence, text = texts[tool.name]
            points = 0.0
            for word, weight in wanted.items():
                rare = math.log(1 + len(everything) / (1 + spread[word]))
                if word in name:
                    points += 5 * weight * rare
                elif word in sentence:
                    points += 2 * weight * rare
                elif word in text:
                    points += weight * rare
            # Of two names that match equally, the plainer one is meant.
            return points / (1 + 0.04 * len(name))

        scored = sorted(((score(tool), tool) for tool in tools), key=lambda s: -s[0])
        best = scored[0][0] if scored else 0
        return [tool for points, tool in scored if points > 0 and points >= best * 0.3]

    def _describe(self, tool: Any, *, known: bool, fits: bool) -> str:
        """What a tool does and takes. For a connector tool these are outside words."""
        where = (
            f"connected app {connector_name(tool)}"
            if is_connector_tool(tool)
            else tool.category
        )
        lines = [f"{tool.name} ({where})", str(tool.description).strip()]
        if known and not is_connector_tool(tool):
            lines.append("It is in your tool list already.")
            return "\n".join(lines)
        schema = json.dumps(
            tool.input_schema, ensure_ascii=False, separators=(",", ":"), default=str
        )
        if len(schema) > _MAX_SCHEMA_CHARS:
            schema = schema[:_MAX_SCHEMA_CHARS] + "… [cut]"
        lines.append(f"Parameters: {schema}")
        lines.append(
            "It is in your tool list from the next step on."
            if fits
            else "Not added to your tool list: the tool schemas of this turn are at "
            "their size limit. You can still call it with the parameters above."
        )
        return "\n".join(lines)
