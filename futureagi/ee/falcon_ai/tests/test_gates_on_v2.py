"""The rules of the gate tests that run on the old loop only, for a v2 run.

``ee/agent_runtime/tests/python_only.py`` says which gate test each of these stands
for, and why that one cannot run on v2: it pins a sentence, a list of tools or a limit
of the old loop. Here is the same rule in the form v2 has for it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from ai_tools.base import ToolContext, ToolResult
from ai_tools.registry import registry
from ee.agent_runtime.contracts import EngineChoice
from ee.agent_runtime.tests.engine_under_test import V2_ENGINE
from ee.evals.llm.agent_evaluator.tests.v2_judge import PASS, judge, sent_text
from ee.evals.llm.agent_evaluator.tests.v2_judge import tool_call as judge_calls
from ee.falcon_ai.tests.test_flag_off_golden import (
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    text,
)
from ee.falcon_ai.tests.test_v2_turn import tool_messages
from ee.falcon_ai.tests.test_v2_write_holds import (  # noqa: F401 -- ran is a fixture
    ask,
    held,
    names,
    ran,
)
from mcp_server.usage_helpers import REDACTED

V2 = EngineChoice(name=V2_ENGINE, reason="setting")
WIDGETS = {
    "action": "replace_all",
    "widgets": [{"type": "metric_card", "title": "Runs", "config": {"value": 5}}],
}
AGENT_ID = "9a1f6f0e-2b7c-4d53-8f0b-6f6d0c1b7e21"
KEY_CHANGE = {"agent_id": AGENT_ID, "api_key": "vk-typed-4f1c9a"}
CONNECTOR = "00000000-0000-4000-8000-000000000099"

chat = pytest.mark.django_db(transaction=True)


# ── Chat: tools of a page ─────────────────────────────────────────────────────


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("page", ["general", "tracing", "datasets"])
async def test_a_widget_is_drawn_on_no_other_page(
    falcon_context,
    conversation,
    ran,  # noqa: F811
    page,
):
    turn = await ask(
        falcon_context,
        conversation,
        "Hello there",
        calls(("render_widget", WIDGETS)),
        text("Done."),
        page=page,
        engine=V2,
    )
    assert names(ran) == []
    assert not [e for e in turn.events if e["type"] == "widget_render"]
    [call] = turn.tool_calls
    assert (call["tool_name"], call["status"]) == ("render_widget", "error")
    assert "There is no tool 'render_widget'" in tool_messages(turn.requests[1])[0]


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("focus", "added"),
    [
        ("datasets", "add_dataset_rows"),
        ("evaluations", "get_eval_template"),
        ("experiments", "get_experiment"),
        ("prompts", "list_prompt_versions"),
    ],
)
async def test_an_imagine_pick_adds_its_tools_and_keeps_the_canvas(
    falcon_context, conversation, focus, added
):
    turn = await ask(
        falcon_context,
        conversation,
        "Compare this trace with what we have",
        calls(("render_widget", WIDGETS)),
        text("Done."),
        page="imagine",
        engine=V2,
        context_info={
            "page": "imagine",
            "focus": focus,
            "entity_type": "trace",
            "entity_id": AGENT_ID,
            "extra": {"projectId": "p-1", "instruction": "You are in IMAGINE mode"},
        },
    )
    assert turn.loop.mode == "imagine"
    # Reached without a search, and the page's own changes need no further yes.
    assert added in turn.loop.toolkit.page_tool_names
    offered = {tool["function"]["name"] for tool in turn.requests[0]["tools"]}
    assert {"render_widget", "get_trace", "get_span"} <= offered
    prompt = turn.requests[0]["messages"][0]["content"]
    assert f"also chose the area: {focus}" in prompt and "IMAGINE" in prompt
    [call] = turn.tool_calls
    assert (call["tool_name"], call["status"]) == ("render_widget", "completed")
    assert len([e for e in turn.events if e["type"] == "widget_render"]) == 1


@chat
@pytest.mark.asyncio
async def test_a_run_with_no_tools_runs_none(
    falcon_context,
    conversation,
    ran,  # noqa: F811
):
    turn = await ask(
        falcon_context,
        conversation,
        "Hello there",
        calls(("whoami", {})),
        text("Done."),
        tools_override=[],
        system_prompt_override="Answer in one word.",
        engine=V2,
    )
    assert names(ran) == []
    assert not turn.requests[0].get("tools")


# ── Chat: a yes after a word in between ───────────────────────────────────────


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["Is that a lot of work?", "call it B instead"])
async def test_a_yes_after_a_word_in_between_finds_the_tool_and_asks(
    falcon_context,
    conversation,
    ran,  # noqa: F811
    message,
):
    """A trace page offers no dataset changes, so the yes to Falcon's own words leads
    to one more question, and the yes to that one runs exactly the call it shows."""
    page = {"page": "tracing", "engine": V2}
    made = ("create_dataset", {"new_dataset_name": "B"})
    first = await ask(
        falcon_context,
        conversation,
        "Turn the refund traces into a dataset",
        calls(("list_datasets", {})),
        calls(("create_dataset", {"new_dataset_name": "Refunds"})),
        **page,
    )
    assert held(first) and names(ran) == ["list_datasets"]
    await ask(falcon_context, conversation, message, text("Shall I?"), **page)
    asked = await ask(falcon_context, conversation, "yes", calls(made), **page)
    assert held(asked) and names(ran) == ["list_datasets"]
    assert "`create_dataset`" in asked.result["content"]
    assert "Refunds" not in asked.result["content"]

    await ask(falcon_context, conversation, "yes", calls(made), text("Done."), **page)
    assert ran[1:] == [made]


# ── Chat: a hidden value ──────────────────────────────────────────────────────


@chat
@pytest.mark.asyncio
async def test_a_yes_saves_the_typed_key_and_never_its_hidden_copy(
    falcon_context, conversation
):
    ran = []  # noqa: F811

    def update(params, context):
        ran.append(params)
        return ToolResult(content="{}")

    with (
        patch.object(
            registry.get("list_agents"), "run", return_value=ToolResult(content="{}")
        ),
        patch.object(registry.get("update_agent"), "run", update),
    ):
        first = await ask(
            falcon_context,
            conversation,
            "Set the key of my support agent to vk-typed-4f1c9a",
            calls(("list_agents", {})),
            calls(("update_agent", KEY_CHANGE)),
            page="agents",
            engine=V2,
        )
        assert held(first) and ran == []
        assert "vk-typed" not in first.result["content"]

        turn = await ask(
            falcon_context,
            conversation,
            "yes",
            calls(("update_agent", {**KEY_CHANGE, "api_key": REDACTED})),
            calls(("update_agent", KEY_CHANGE)),
            text("The key is saved."),
            page="agents",
            engine=V2,
        )
    assert ran == [KEY_CHANGE]
    assert [call["status"] for call in turn.tool_calls] == ["error", "completed"]
    assert "Use the value the user typed" in tool_messages(turn.requests[1])[0]


# ── Judge: its tools ──────────────────────────────────────────────────────────


SEARCH = SimpleNamespace(
    name="web_search",
    description="Search the web",
    input_schema={"type": "object"},
    annotations={"readOnlyHint": True},
)


def _search_run(**config):
    """A judge that searches the web once, whether it may or not."""
    searched = []

    async def run(loop, tool, args):
        searched.append((tool.name, args))
        return ToolResult(content="The answer is four.")

    with (
        patch.object(registry, "get", {"web_search": SEARCH}.get),
        patch("ee.falcon_ai.agent.AgentLoop._execute_tool", run),
    ):
        result = judge(
            [judge_calls("web_search", query="two plus two"), PASS],
            engine=V2,
            agent_mode="auto",
            **config,
        )
    assert (result.error, result.verdict) == (None, "Pass")
    return result, searched


def test_a_judge_with_web_search_has_it_and_its_own_reader():
    result, searched = _search_run(check_internet=True)

    assert result.calls[0].tools == ["web_search", "read_result"]
    assert searched == [("web_search", {"query": "two plus two"})]
    assert "The answer is four." in sent_text(result.calls[1])


def test_a_judge_without_web_search_cannot_search():
    result, searched = _search_run(check_internet=False)

    assert searched == []
    assert not any("web_search" in call.tools for call in result.calls)


def test_a_judge_gets_only_the_connector_tools_that_read():
    def tool(name, **marks):
        return SimpleNamespace(
            name=name,
            description=name,
            input_schema={"type": "object"},
            category="mcp_external",
            annotations=marks,
            _connector=SimpleNamespace(id=CONNECTOR),
        )

    connected = [
        tool("mcp_jira_get_issue", readOnlyHint=True),
        tool("mcp_jira_create_issue", readOnlyHint=False),
        tool("mcp_jira_update_issue"),
        tool("mcp_jira_delete_issue", readOnlyHint=True, destructiveHint=True),
    ]
    someone = SimpleNamespace(id="00000000-0000-4000-8000-000000000030")
    with (
        patch("ee.falcon_ai.mcp_tools.load_mcp_tools", return_value=connected),
        patch("ee.falcon_ai.mcp_tools.load_gateway_mcp_tools", return_value=[]),
    ):
        result = judge(
            [PASS],
            engine=V2,
            agent_mode="auto",
            tools={"connectors": [CONNECTOR]},
            tool_context=ToolContext(
                user=someone, organization=someone, workspace=someone
            ),
        )
    assert (result.error, result.verdict) == (None, "Pass")
    assert result.calls[0].tools == ["mcp_jira_get_issue", "read_result"]
    assert "mcp_jira_create_issue" not in json.dumps(result.calls[0].messages)


# ── Judge: a model that says nothing, and one that reads a lot ────────────────


def test_a_silent_model_is_asked_three_times_and_gives_no_verdict():
    """Once, the one retry of the run, and the final answer."""
    result = judge([""], engine=V2, agent_mode="quick")

    assert result.error.code == "empty_output"
    assert len(result.calls) == 3


@pytest.mark.parametrize(
    ("replies", "calls_made", "verdict"),
    [
        (["503", "no verdict", PASS], 3, "Pass"),
        (["no verdict", "503", PASS], 3, "Pass"),
        # The retry is used up, so the repair is lost with its first failure.
        (["503", "no verdict", "503", PASS], 3, None),
        (["503", "503", PASS], 2, None),
        (["no verdict", "no verdict", PASS], 2, None),
    ],
)
def test_a_judge_has_one_retry_and_one_repair(replies, calls_made, verdict):
    lost = httpx.HTTPStatusError(
        "busy",
        request=httpx.Request("POST", "https://judge.example.invalid"),
        response=httpx.Response(503, headers={"Retry-After": "0"}),
    )
    result = judge(
        [lost if reply == "503" else reply for reply in replies],
        engine=V2,
        agent_mode="quick",
    )
    assert (len(result.calls), result.verdict) == (calls_made, verdict)
    assert (result.error is None) is (verdict is not None)


def test_a_judge_over_the_budget_of_a_chat_goes_on():
    from ee.falcon_ai.agent import AgentLoop

    spent = (AgentLoop.MAX_TURN_TOKENS, 100)
    with (
        patch.object(registry, "get", {"web_search": SEARCH}.get),
        patch(
            "ee.falcon_ai.agent.AgentLoop._execute_tool",
            return_value=ToolResult(content="The answer is four."),
        ),
    ):
        result = judge(
            [judge_calls("web_search", query="two plus two"), PASS],
            engine=V2,
            agent_mode="auto",
            check_internet=True,
            usage=spent,
        )
    assert (result.error, result.verdict) == (None, "Pass")
    assert len(result.calls) == 2 and result.calls[1].tools
    assert "approaching the token budget" not in sent_text(result.calls[1])
