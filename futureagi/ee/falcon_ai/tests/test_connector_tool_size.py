"""The tools of a connector in a request, and whether the loop knows their size."""

from __future__ import annotations

import json

import pytest

from ee.agent_runtime.contracts import EngineChoice
from ee.falcon_ai.context_manager import ContextManager
from ee.falcon_ai.tests.test_flag_off_golden import (
    ConnectorTool,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    text,
)
from ee.falcon_ai.tests.test_inline_refs import KINDS, _query_language
from ee.falcon_ai.tests.test_v2_turn import run_turn

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]


class SearchTool(ConnectorTool):
    input_schema = _query_language(KINDS[:6])


def connector(name="desk_search"):
    return SearchTool(name, "nothing", annotations={"readOnlyHint": True})


async def say(context, conversation, tools, engine="python", **kwargs):
    return await run_turn(
        context,
        conversation,
        "Hello",
        text("Hi."),
        connectors=tools,
        engine=EngineChoice(name=engine, reason="setting"),
        **kwargs,
    )


@pytest.mark.parametrize("engine", ["python", "python_v2"])
async def test_a_small_tool_stays_small_and_is_counted(
    falcon_context, conversation, engine
):
    without = await say(falcon_context, conversation, [], engine)
    turn = await say(falcon_context, conversation, [connector()], engine)
    sent, before = (
        len(json.dumps(one.requests[0]["tools"])) for one in (turn, without)
    )
    assert sent - before < 8_000
    counted = ContextManager().estimate_tools_tokens(turn.loop._sent_tools())
    assert counted == ContextManager()._estimate_tokens(
        json.dumps(turn.requests[0]["tools"])
    )


async def test_too_many_tools_are_shortened_before_the_chat_is_refused(
    falcon_context, conversation
):
    tools = [connector(f"desk_search_{n}") for n in range(20)]

    def room_for(tokens):
        def setup(loop):
            loop.context_manager.MAX_CONTEXT_TOKENS = tokens

        return setup

    turn = await say(falcon_context, conversation, tools, setup=room_for(13_000))
    assert turn.result["content"] == "Hi."
    offered = {tool["function"]["name"] for tool in turn.requests[0]["tools"]}
    assert offered >= {tool.name for tool in tools}
    assert "$ref" not in json.dumps(turn.requests[0]["tools"])

    turn = await say(falcon_context, conversation, tools, setup=room_for(1_000))
    assert turn.result["finish_reason"] == "tool_budget_exceeded"
    assert turn.requests == []
