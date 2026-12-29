"""Per-turn token budget and repetition guard of the Falcon agent loop."""

import math
import uuid
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from ai_tools.base import ToolResult
from ee.falcon_ai.agent import TURN_BUDGET_NOTICE, AgentLoop

CALL_USAGE = {"prompt_tokens": 60000, "completion_tokens": 100}
CALL_TOKENS = 60100
STOP_TURN = [
    {
        "choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}],
        "model": "test-model",
    }
]


class _EmptyInput(BaseModel):
    pass


class _CountingTool:
    """Async tool outside the registry, so the loop uses this instance."""

    description = "Return a fixed result."
    input_model = _EmptyInput
    input_schema = {"type": "object", "properties": {}}

    def __init__(self, name):
        self.name = name
        self.calls = 0

    async def async_execute(self, params, context):
        self.calls += 1
        return ToolResult(content="ok")


def _tool_turn(*names, usage=None):
    calls = [
        {
            "index": i,
            "id": f"call_{uuid.uuid4().hex[:12]}",
            "function": {"name": name, "arguments": "{}"},
        }
        for i, name in enumerate(names)
    ]
    chunks = [
        {
            "choices": [
                {"delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}
            ],
            "model": "test-model",
        }
    ]
    if usage:
        # Trailing usage chunk, drained after finish_reason.
        chunks.append({"choices": [], "usage": usage})
    return chunks


def _run(agent, tool_list, send_callback):
    return agent.run(
        "Go through every trace one at a time and summarise each",
        [],
        send_callback,
        system_prompt_override="Use the tools.",
        tools_override=tool_list,
    )


@pytest.mark.django_db
class TestTurnTokenBudget:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "limit",
        [None, 2 * CALL_TOKENS, 2 * CALL_TOKENS - 1],
        ids=["default", "lands-exactly", "crosses"],
    )
    async def test_loop_stops_at_budget_without_dispatching_crossing_tools(
        self, falcon_context, conversation, limit
    ):
        conversation.title = "New conversation"
        agent = AgentLoop(falcon_context, conversation)
        if limit:
            agent.MAX_TURN_TOKENS = limit
        limit = agent.MAX_TURN_TOKENS
        agent._save_conversation_title = AsyncMock()
        tool = _CountingTool("tally_rows")
        requests = []

        async def stream(messages, tools=None):
            requests.append(tools)
            for chunk in _tool_turn(tool.name, usage=CALL_USAGE):
                yield chunk

        agent.llm_client.stream_completion = stream
        send_callback = AsyncMock()

        result = await _run(agent, [tool], send_callback)

        expected_calls = math.ceil(limit / CALL_TOKENS)
        # No further model call (tool-enabled or title) after the crossing one.
        assert len(requests) == expected_calls
        assert all(tools for tools in requests)
        # The crossing call's tool batch is not dispatched.
        assert tool.calls == expected_calls - 1
        assert len(result["tool_calls"]) == expected_calls - 1
        # The crossing call's usage is kept for billing.
        assert result["input_tokens"] == expected_calls * 60000
        assert result["output_tokens"] == expected_calls * 100
        assert result["title"] is None
        assert result["content"].endswith(TURN_BUDGET_NOTICE)
        deltas = [
            c[0][0]["data"]["delta"]
            for c in send_callback.call_args_list
            if c[0][0]["type"] == "text_delta"
        ]
        assert any(TURN_BUDGET_NOTICE in d for d in deltas)

    @pytest.mark.asyncio
    async def test_no_model_call_once_budget_is_spent(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        agent.total_input_tokens = agent.MAX_TURN_TOKENS
        tool = _CountingTool("tally_rows")
        requests = []

        async def stream(messages, tools=None):
            requests.append(tools)
            for chunk in _tool_turn(tool.name, usage=CALL_USAGE):
                yield chunk

        agent.llm_client.stream_completion = stream

        result = await _run(agent, [tool], AsyncMock())

        assert requests == []
        assert tool.calls == 0
        assert result["content"] == TURN_BUDGET_NOTICE


@pytest.mark.django_db
class TestRepetitionGuard:
    @pytest.mark.asyncio
    async def test_note_once_per_tool_at_or_above_threshold(
        self, falcon_context, conversation
    ):
        agent = AgentLoop(falcon_context, conversation)
        a, b, c = (_CountingTool(n) for n in ("tally_a", "tally_b", "tally_c"))
        # c: a parallel batch jumps its count from 2 to 5.
        # a: reaches 3 and stays there while b runs for seven iterations.
        script = iter(
            [(c.name, c.name), (c.name,) * 3] + [(a.name,)] * 3 + [(b.name,)] * 7
        )
        seen = []

        async def stream(messages, tools=None):
            seen.append(list(messages))
            names = next(script, None)
            for chunk in _tool_turn(*names) if names else STOP_TURN:
                yield chunk

        agent.llm_client.stream_completion = stream

        result = await _run(agent, [a, b, c], AsyncMock())

        assert (a.calls, b.calls, c.calls) == (3, 7, 5)
        assert result["content"] == "Done"
        notes = [
            m["content"]
            for m in seen[-1]
            if m.get("role") == "system" and "You have called" in m["content"]
        ]
        for tool in (a, b, c):
            assert sum(f"'{tool.name}'" in note for note in notes) == 1, tool.name
