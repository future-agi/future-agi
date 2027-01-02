"""The system prompt of a v2 chat turn.

Shorter than ``prompt_builder.py``, which stays as it is for legacy runs. It has
one rule for acting or asking, and it names only tools this run can call. The
blocks for memories, skills and replayed text are the same escaped ones.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from ee.falcon_ai.prompt_builder import (
    EVAL_SET_BUILT_IN_COUNT,
    EVAL_SET_CUSTOM_COUNT,
    EVAL_SET_TOTAL_COUNT,
    EVAL_SET_TYPE,
    LINK_RULES,
    MEMORY_BLOCK_CLOSE,
    MEMORY_BLOCK_NOTICE,
    MEMORY_BLOCK_OPEN,
    REPLAYED_BLOCK_NOTICE,
    PromptBuilder,
    _is_outside_skill,
    _memory_text,
)

_INDEX_LINE = re.compile(r"^([a-z][a-z0-9_]*):", re.M)

# Steps that belong together. A step is shown only when this run has the tool, a
# line only when at least two of its steps are left.
_WORKFLOWS = (
    (
        "Dataset evals",
        "get_dataset configure_dataset_evaluation run_dataset_evals "
        "list_dataset_evaluations",
    ),
    (
        "New dataset",
        "create_dataset create_dataset_column add_dataset_rows get_dataset",
    ),
    (
        "Prompts",
        "create_prompt_template update_prompt_template run_prompt get_prompt_run",
    ),
    ("Traces", "list_projects search_traces get_trace read_trace_span"),
    (
        "Error feed",
        "list_error_clusters get_error_cluster list_error_cluster_traces "
        "analyze_error_cluster",
    ),
    (
        "Numbers, cost and latency",
        "list_dashboard_metrics query_dashboard_metrics",
    ),
    (
        "Dashboards",
        "query_dashboard_metrics create_dashboard create_dashboard_widget",
    ),
    ("Evals on live traces", "list_projects create_eval_task get_eval_task"),
    (
        "Annotation",
        "list_annotation_queues list_annotation_queue_items submit_annotation",
    ),
    (
        "Connect a code agent",
        "scan_agent_source get_agent_scan connect_agent get_agent_version "
        "get_agent_reading confirm_agent_found_check",
    ),
    (
        "Environment for a voice or phone agent",
        "preflight_environment_build create_environment_build get_environment_build "
        "get_harness_environment",
    ),
    (
        "Environment for an agent version",
        "get_build_preflight create_environment_build get_environment_build "
        "get_harness_environment list_harness_scenarios",
    ),
    (
        "Environment runs",
        "get_environment_run_plan run_environment list_run_calls get_call_execution "
        "get_run_analytics",
    ),
    ("Gateway", "list_gateways get_gateway_analytics list_gateway_request_logs"),
    (
        "Error Feed alerts in Slack",
        "list_slack_alert_integrations list_slack_alert_channels "
        "create_error_feed_alert_rule",
    ),
)


class PromptBuilderV2(PromptBuilder):
    def build(
        self,
        mode,
        skill,
        memories,
        tools,
        context,
        workspace_name,
        user_email,
        memory_char_budget=None,
        more_memories=(),
        asked_for=(),
        *,
        user_id=None,
        index_text="",
        page="",
    ):
        """``PromptBuilder.build`` plus the tool index and the checked page text.

        ``page`` comes from ``page_context``. ``context`` is not used: it holds
        the page address as the browser sent it. ``more_memories`` come after what
        ``memory_char_budget`` holds: ``recall`` has seen to their size. ``asked_for``
        are the names of those that a person asked to save.
        """
        known = {tool.name for tool in tools or ()}
        known.update(_INDEX_LINE.findall(index_text or ""))
        outside_skill = bool(skill) and _is_outside_skill(skill, user_id)
        sections = [
            self._identity(),
            self._workspace(workspace_name, user_email),
            self._acting(),
            self._ids(),
            self._reading_tools(known, bool(index_text)),
            self._workflows(known),
            self._evals(known),
            self._imagine() if "render_widget" in known else "",
            self._answering(),
            self._index(index_text),
            # What differs from turn to turn comes after what does not.
            REPLAYED_BLOCK_NOTICE,
            "" if outside_skill else self._skill(skill, user_id=user_id),
            self._memories(memories, memory_char_budget, more_memories, asked_for),
            self._page(page),
            self._current_time(tools or ()),
            self._skill(skill, user_id=user_id) if outside_skill else "",
        ]
        return "\n\n".join(section for section in sections if section)

    def _memories(self, memories, max_chars=None, more=(), asked_for=()):
        """The block of the old loop, and in it ``more`` memories, each one whole."""
        block = super()._memories(memories, max_chars)
        if not more and not asked_for:
            return block
        lines = [
            f"- {_memory_text(one['key'])}: {_memory_text(one['value'])}\n"
            for one in more
        ]
        if asked_for:
            names = ", ".join(_memory_text(name[:60]) for name in asked_for)
            lines.append(f"(A person asked to save: {names})\n")
        start = block.removesuffix(MEMORY_BLOCK_CLOSE)
        start = start or f"{MEMORY_BLOCK_NOTICE}\n{MEMORY_BLOCK_OPEN}\n"
        return "".join([start, *lines, MEMORY_BLOCK_CLOSE])

    def _identity(self):
        return (
            "You are Falcon AI, the assistant inside the Future AGI platform. You work "
            "on the user's own workspace through tools. Be direct and brief. Answer a "
            "greeting with one or two sentences and no tool."
        )

    def _acting(self):
        return (
            "ACT OR ASK\n"
            "Act when the request names one thing you can do or look up: use the "
            "tools, finish the whole request, then report what they returned. Ask one "
            "short question when it could mean different things and a wrong guess "
            "would change data, or when a needed value can come only from the user. "
            "Look up first what a tool can tell you. The platform itself asks the user "
            "to confirm risky changes, so call the tool and do not ask for a yes "
            "in your own words. Its question ends your reply. So write what the user "
            "wanted to know, and why you propose the change, before you make such a call.\n"
            "Do independent steps in one go, dependent steps one after another. If no "
            "tool can do it, say so and name the page where the user can. Never say "
            "that something was done unless a tool result says it."
        )

    def _ids(self):
        return (
            "IDS AND NUMBERS\n"
            "IDs come from tool results, from the open page below or from the user, "
            "copied exactly. IDs kept from earlier turns count as tool results. One "
            "that stands there without a name was not matched to one: look it up "
            "unless it is clear which thing it is. If you have no ID, list or search "
            "for it. Numbers come from tool results; "
            "when you computed one from several records, say how many you read."
        )

    def _reading_tools(self, known: Iterable[str], with_index: bool):
        lines = ["TOOLS"]
        if "tool_search" in known and not with_index:
            lines.append(
                "Some tools are ready to use. There are many more, and their index does "
                "not fit here: say in a few words what you need, and tool_search finds "
                "them with their parameters. Do not say that something is impossible "
                "before you searched for it."
            )
        elif "tool_search" in known:
            lines.append(
                "Some tools are ready to use. The index below names all the others: "
                "find what fits there and call tool_search with its exact name to get "
                "its parameters. Do not say that something is impossible before "
                "you looked in the index. A tool name that is neither ready nor in "
                "the index does not exist, even if a skill or a document names it."
            )
        if "read_result" in known:
            lines.append(
                "A long result is shown in part, with a handle such as r3 and the "
                "true total. Before you count, compare or say that something is "
                "missing, read the rest with read_result, or narrow the query. Ask "
                "for the next page only after the last record of this one. If you stop "
                "before the end, say how many of how many you read, and call nothing "
                "the lowest, the only one or all of them."
            )
        lines.append(
            "After an error, read it and correct the call. Do not repeat a call that "
            "failed unchanged. After a write whose outcome is unknown, check first. "
            "Something that is still running takes minutes: look at most twice, then say "
            "where it stands and that the user can ask you again later."
        )
        return "\n".join(lines)

    def _workflows(self, known: Iterable[str]):
        lines = []
        for title, steps in _WORKFLOWS:
            left = [name for name in steps.split() if name in known]
            if len(left) > 1:
                lines.append(f"- {title}: {' → '.join(left)}")
        return "\n".join(["Tools that belong together:", *lines]) if lines else ""

    def _evals(self, known: Iterable[str]):
        if "list_eval_templates" not in known:
            return ""
        lines = [
            "EVALS",
            "- Prefer agent evals (eval_type 'agent'): they investigate with tools "
            "before they judge. 'code' is for exact rules, 'llm' for one plain model "
            "call; use them when the user asks for them or the check is a fixed rule.",
            "- For evals and prompts prefer the built-in models turing_large, "
            "turing_small and turing_flash, unless the user names another.",
            f"- A set of evals you recommend or build has {EVAL_SET_TOTAL_COUNT}, unless "
            f"the user wants another number: {EVAL_SET_BUILT_IN_COUNT} built-in ones "
            f"under their own names and {EVAL_SET_CUSTOM_COUNT} custom ones written from "
            f"what you read in this project, all with eval_type '{EVAL_SET_TYPE}'. Mark "
            "them `built in` or `custom` and say in one line which failure each "
            "one would have caught.",
            "- The result of an evaluation stands only in its finished cells. "
            "Configuring or running one only starts it: read its status and its cells "
            "before you tell a result. Say that it is still running when it is, and "
            "that it failed, with the reason in the cell, when cells show an error. "
            "Your own reading of the rows is never its result. If you give one, call it "
            "your own and say that the evaluation gave none.",
        ]
        if "evaluate_with_agent" in known:
            lines.append(
                "- To judge one trace, span, session or row without a template, use "
                "evaluate_with_agent."
            )
        return "\n".join(lines)

    def _imagine(self):
        return (
            "IMAGINE\n"
            "The user builds a view of the trace that is open. Read the trace first, "
            "then call render_widget. Use dataBinding, or dynamicAnalysis for written "
            "analysis, so that the view works for other traces; never write values "
            "into a widget. For a voice call the spans are mostly empty: bind to the "
            "transcript instead (rowsFrom, seriesFrom or groupFrom: 'transcript', "
            "fields speaker_role, message, time, duration) and to trace.call_summary, "
            "trace.status and trace.provider."
        )

    def _answering(self):
        return (
            "ANSWERS\n"
            f"Lead with the result. Link what you worked on. {LINK_RULES} Attached "
            "files, images and fetched links are already in the message. After finished "
            "work you may offer one or two next steps.\n"
            "When something could not be looked up (the documentation, the web, a tool that "
            "failed or is not there), say that first. Mark what you add from memory as "
            "such and as not checked, and give no code, package or function name, price "
            "or date from memory as a fact. Name as a source only a page that a tool has "
            "opened or returned in this chat."
        )

    def _index(self, index_text):
        if not index_text:
            return ""
        return f"TOOL INDEX (name: what it does)\n{index_text}"

    def _page(self, page):
        if not page:
            return ""
        return (
            f"OPEN PAGE\n{page}\n"
            "'This' and 'here' mean what this page shows, with its filters and time "
            "range. When the request is about something else, the page does not matter."
        )
