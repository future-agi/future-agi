"""The toolkit of a Falcon chat: every entitled tool can be called, few are sent."""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Any

from ai_tools.generated import GeneratedAPITool
from ee.agent_runtime.tool_effects import effect_of
from ee.falcon_ai.toolkit.base import RunToolkit, first_sentence, schema_tokens
from ee.falcon_ai.toolkit.connectors import clean_name, connector_name
from ee.falcon_ai.toolkit.datasets import DATASET_TOOL, DatasetReader
from ee.falcon_ai.toolkit.search import ToolSearchTool

logger = logging.getLogger(__name__)

MAX_SCHEMA_TOKENS = 40_000
# The part of it that every turn of a page may start with. Offered tools are never
# taken back, so what is left is the room for tools that are found or confirmed
# later: enough for the two largest ones, which are the first to give way.
MAX_START_SCHEMA_TOKENS = 32_000
MAX_INDEX_CONNECTOR_NAMES = 300
WIDGET_TOOL = "render_widget"
_CLAUSE = re.compile(r"(?<=[;,:.])\s+|\s+(?=[(-])")
_NAME = re.compile(r"[a-z][a-z0-9_]+")

# Sent with every request, always in this order: what most questions need, so
# that a turn starts without a search. Measured on 111 synthetic questions.
CORE_TOOLS = (
    "whoami",
    "search",
    "list_projects",
    "search_traces",
    "get_trace",
    "get_span",
    "read_trace_span",
    "list_trace_properties",
    "list_dashboard_metrics",
    "query_dashboard_metrics",
    "list_dashboards",
    "list_error_clusters",
    "get_error_cluster",
    "list_datasets",
    "get_dataset",
    "create_dataset",
    "list_eval_templates",
    "get_eval_template",
    "list_experiments",
    "get_experiment",
    "list_prompt_templates",
    "get_prompt_template",
    "list_agents",
    "list_harness_environments",
    "list_test_executions",
    "list_annotation_queues",
    "search_docs",
    "web_search",
    "save_memory",
    "list_memories",
    "evaluate_with_agent",
)


# Which tools of a page stay when they do not all fit. A page is read far more
# often than it is changed, and hardly ever to delete something.
_NEEDED = {"read": 0, "write": 1, "spend": 1, "delete": 2, "access": 2}


class ChatToolkit(RunToolkit):
    """Adds the index, the search and the reasons why a tool is missing."""

    def __init__(self, tools: Iterable[Any], *, not_in_plan: Iterable[str], **kwargs):
        super().__init__(tools, **kwargs)
        self.not_in_plan = frozenset(not_in_plan)
        self.search_tool = ToolSearchTool(self)
        self._include(self.search_tool)

    def set_index(
        self, platform: list[Any], connectors: list[Any], missing: frozenset[str]
    ) -> None:
        self._index = index_text(platform, connectors, missing)


def _index_line(tool: Any, missing: frozenset[str]) -> str:
    """Name and first sentence, up to where it names a tool this run lacks."""
    kept = []
    for clause in _CLAUSE.split(first_sentence(tool.description)):
        if missing & set(_NAME.findall(clause)):
            break
        kept.append(clause)
    text = " ".join(kept).rstrip(" ,;:-")
    return f"{tool.name}: {text}" if text else f"{tool.name}:"


def index_text(
    platform: list[Any], connectors: list[Any], missing: frozenset[str] = frozenset()
) -> str:
    """One line per platform tool, by area; connector tools by cleaned name only.

    Sorted, so that the text is the same on every turn of a page and in every
    process.
    """
    areas: dict[str, list[Any]] = defaultdict(list)
    for tool in platform:
        areas[tool.category].append(tool)
    lines: list[str] = []
    for area in sorted(areas):
        lines.append(f"## {area}")
        lines += [
            _index_line(tool, missing)
            for tool in sorted(areas[area], key=lambda tool: tool.name)
        ]
    apps: dict[str, list[str]] = defaultdict(list)
    for tool in connectors:
        apps[connector_name(tool)].append(clean_name(tool.name))
    if apps:
        lines.append("## connected apps (names only; tool_search shows the rest)")
        left = MAX_INDEX_CONNECTOR_NAMES
        for app in sorted(apps):
            names = sorted(apps[app])
            shown = names[:left]
            left -= len(shown)
            more = len(names) - len(shown)
            text = ", ".join(shown)
            if more:
                text += (
                    f"{', ' if shown else ''}{more} more: tool_search with area {app}"
                )
            lines.append(f"{app}: {text}")
    return "\n".join(lines)


def _tools_of_page(page: Any) -> list[str]:
    """Names of the tools that belong to a page, whatever the message is about.

    Not ``page_tool_names``: today's mode also follows words of the message, and
    a request may not start differently from one turn to the next on one page.
    Full-page Falcon and pages without a mode of their own have none.
    """
    from ee.falcon_ai.modes import PAGE_TO_MODE, load_tools_for_mode

    mode = PAGE_TO_MODE.get(page) if isinstance(page, str) else None
    return [tool.name for tool in load_tools_for_mode(mode)] if mode else []


def _needed_most(tools: Iterable[Any], room: int) -> list[Any]:
    """The tools that fit, by name: reading before changing before deleting.

    Of two tools that are needed alike, the one with the smaller schema stays.
    """
    ranked = sorted(
        ((_NEEDED[effect_of(tool)], schema_tokens(tool), tool.name, tool))
        for tool in tools
    )
    kept = []
    for _, tokens, name, tool in ranked:
        room -= tokens
        if room < 0:
            break
        kept.append((name, tool))
    return [tool for _, tool in sorted(kept)]


def _callable_connector_tools(mcp_tools: Iterable[Any], taken: set[str]) -> list[Any]:
    """Drop every connector tool whose name is not its own: nobody wins a tie."""
    tools = list(mcp_tools)
    counts = Counter(tool.name for tool in tools)
    kept = []
    for tool in tools:
        if counts[tool.name] > 1 or tool.name in taken:
            logger.warning(
                "falcon_ai_mcp_tool_name_collision: %s", clean_name(tool.name)
            )
            continue
        kept.append(tool)
    return kept


def build_chat_toolkit(
    *,
    tool_context: Any,
    catalogue_tools: Iterable[Any],
    page_tools: Iterable[Any],
    mcp_tools: Iterable[Any],
    recent_names: Iterable[str],
    search_memory: Any = None,
    page: str = "",
) -> ChatToolkit:
    from ee.falcon_ai.modes import drop_unentitled_tools

    page_names = {tool.name for tool in page_tools}
    catalogue = list(catalogue_tools)
    platform = drop_unentitled_tools(catalogue, tool_context.organization)
    not_in_plan = {tool.name for tool in catalogue} - {tool.name for tool in platform}
    # The widget canvas exists on the Imagine page only.
    platform = [
        tool
        for tool in platform
        if tool.name != WIDGET_TOOL or WIDGET_TOOL in page_names
    ]
    platform = [
        DatasetReader(tool)
        if tool.name == DATASET_TOOL and isinstance(tool, GeneratedAPITool)
        else tool
        for tool in platform
    ]
    own = [*platform, search_memory] if search_memory is not None else platform
    reserved = {tool.name for tool in catalogue}
    reserved |= {"tool_search", "read_result", "search_memory"}
    connectors = _callable_connector_tools(mcp_tools, reserved)
    toolkit = ChatToolkit(
        [*own, *connectors],
        not_in_plan=not_in_plan,
        page_tool_names=page_names,
        max_schema_tokens=MAX_SCHEMA_TOKENS,
    )
    always = [
        *CORE_TOOLS,
        toolkit.search_tool.name,
        toolkit.results.read_tool.name,
        "search_memory",
        WIDGET_TOOL,
    ]
    for name in always:
        if (tool := toolkit.find(name)) is not None:
            toolkit.offer(tool)
    of_page = [
        tool
        for name in _tools_of_page(page)
        if (tool := toolkit.find(name)) is not None and not toolkit.is_offered(name)
    ]
    for tool in _needed_most(of_page, MAX_START_SCHEMA_TOKENS - toolkit.schema_tokens):
        toolkit.offer(tool)
    # The index leaves out what every turn of this page starts with. Tools that are
    # offered later stay in it: leaving them out would change it between turns.
    toolkit.set_index(
        [tool for tool in own if not toolkit.is_offered(tool.name)],
        connectors,
        # The widget tool is named nowhere and depends on the page, so it is left
        # out here: the index may not change from one turn to the next.
        frozenset(not_in_plan - {WIDGET_TOOL}),
    )
    # A set has no order of its own, and the request must not change by itself.
    recent = (
        sorted(recent_names)
        if isinstance(recent_names, (set, frozenset))
        else list(recent_names)
    )
    for name in recent:
        if (tool := toolkit.find(name)) is not None:
            toolkit.offer(tool)
    return toolkit
