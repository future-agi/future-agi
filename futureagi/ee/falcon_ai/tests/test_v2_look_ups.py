"""A v2 chat says when something could not be looked up, and invents no source."""

from __future__ import annotations

import pytest

from ai_tools.base import ToolResult
from ee.falcon_ai.agent import LOOK_UP_FAILED, ONE_LOOK_UP_FAILED
from ee.falcon_ai.tests.test_flag_off_golden import (
    Tool,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    text,
)
from ee.falcon_ai.tests.test_v2_turn import bare_catalogue, run_turn, tool_messages

chat = pytest.mark.django_db(transaction=True)


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["search_docs", "web_search"])
async def test_a_failed_look_up_tells_the_model_to_say_so(
    falcon_context, conversation, name
):
    def no_service(_params):
        return ToolResult(content="It is currently unavailable.", is_error=True)

    registry = bare_catalogue()
    if registry.get(name) is None:
        registry.register(Tool(name, "", "docs"))
    registry.get(name).answer = no_service
    turn = await run_turn(
        falcon_context,
        conversation,
        "Search the web: how do I add tracing to a LangChain app? Give me the source",
        calls((name, {"query": "x"})),
        text("I could not look it up."),
        registry=registry,
    )
    [read] = tool_messages(turn.requests[1])
    # Our own words stand outside the frame of what the tool said.
    assert read.endswith(LOOK_UP_FAILED)
    assert "currently unavailable" in read.partition(LOOK_UP_FAILED)[0]
    prompt = turn.requests[0]["messages"][0]["content"]
    assert "could not be looked up" in prompt and "Name as a source only" in prompt


@chat
@pytest.mark.asyncio
async def test_an_answer_that_was_found_carries_no_such_words(
    falcon_context, conversation
):
    turn = await run_turn(
        falcon_context,
        conversation,
        "How do I add tracing? Look it up in the docs",
        calls(("search_docs", {"query": "x"})),
        text("Like this."),
        registry=bare_catalogue(Tool("search_docs", "1. Tracing", "docs")),
    )
    assert LOOK_UP_FAILED not in tool_messages(turn.requests[1])[0]


@chat
@pytest.mark.asyncio
@pytest.mark.parametrize("in_one_step", [True, False])
async def test_one_that_failed_beside_one_that_answered(
    falcon_context, conversation, in_one_step
):
    """Then something was looked up, and its source may be named."""
    registry = bare_catalogue(
        Tool("search_docs", "1. Tracing: https://docs.futureagi.com/docs/t", "docs"),
        Tool("get_docs_page", "", "docs"),
    )
    registry.get("get_docs_page").answer = lambda _: ToolResult(
        content="No page with this address.", is_error=True
    )
    found = ("search_docs", {"query": "tracing"})
    failed = ("get_docs_page", {"path": "/docs/x"})
    steps = [calls(failed, found)] if in_one_step else [calls(found), calls(failed)]
    turn = await run_turn(
        falcon_context,
        conversation,
        "How do I add tracing? Look it up in the docs",
        *steps,
        text("Like this."),
        registry=registry,
    )
    read = "".join(tool_messages(turn.requests[-1]))
    assert LOOK_UP_FAILED not in read
    assert read.count(ONE_LOOK_UP_FAILED) == 1
