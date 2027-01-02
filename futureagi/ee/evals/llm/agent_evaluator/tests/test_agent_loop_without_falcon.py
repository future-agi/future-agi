"""Evaluations share AgentLoop with Falcon chats when ee.falcon_ai is not installed."""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from django.apps import apps

from ai_tools.base import ToolContext, ToolResult
from ee.agent_runtime.contracts import EngineChoice
from ee.evals.llm.agent_evaluator.evaluator import _EvalConversation
from ee.evals.llm.agent_evaluator.tests.v2_judge import LEGACY, judge, tool_call
from ee.falcon_ai.agent import AgentLoop

# .ci/engine-gates.sh runs this file on the real engine.
ENGINES = [LEGACY, EngineChoice(name=os.environ.get("V2_TEST_ENGINE") or "python_v2")]
ANSWER = '{"result": "Pass", "explanation": "The answer is correct."}'


@pytest.fixture
def without_falcon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate an install without ee.falcon_ai: its models cannot be imported."""
    is_installed = apps.is_installed
    monkeypatch.setattr(
        apps,
        "is_installed",
        lambda name: name != "ee.falcon_ai" and is_installed(name),
    )
    monkeypatch.setitem(sys.modules, "ee.falcon_ai.models", None)


def _search_once(requests: list[Any]):
    async def stream(messages, tools=None):
        requests.append(messages)
        if len(requests) == 1:
            call = {
                "index": 0,
                "id": "call_1",
                "function": {
                    "name": "search_knowledge_base",
                    "arguments": json.dumps({"query": "refund"}),
                },
            }
            yield {
                "choices": [
                    {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
                ]
            }
            return
        yield {"choices": [{"delta": {"content": ANSWER}, "finish_reason": "stop"}]}

    return stream


@pytest.mark.asyncio
async def test_agent_evaluation_uses_tool_and_answers_without_falcon(
    without_falcon: None,
) -> None:
    context = ToolContext(user=None, organization=None, workspace=None)
    agent = AgentLoop(context, _EvalConversation())
    requests: list[Any] = []
    agent.llm_client.stream_completion = _search_once(requests)
    search = SimpleNamespace(
        name="search_knowledge_base",
        description="Search the knowledge base",
        input_schema={"type": "object"},
    )
    found = AsyncMock(return_value=ToolResult(content="Refunds take 91 days."))

    with patch.object(AgentLoop, "_execute_tool", found):
        result = await agent.run(
            "Is the answer right?",
            [],
            AsyncMock(),
            context_page="evaluations",
            system_prompt_override="Judge the answer.",
            tools_override=[search],
            raise_on_stream_error=True,
        )

    found.assert_awaited_once()
    assert len(requests) == 2
    assert any("91 days" in str(m.get("content")) for m in requests[1])
    assert "Pass" in result["content"]


@pytest.mark.parametrize("engine", ENGINES, ids=lambda engine: engine.name)
def test_every_judge_uses_a_tool_and_answers_without_falcon(
    without_falcon: None, engine: Any
) -> None:
    search = tool_call("search_knowledge_base", query="refund")

    run = judge([search, ANSWER], engine=engine)

    assert run.error is None
    assert len(run.calls) == 2
    assert run.verdict == "Pass", run.reason
    assert run.record.get("engine", "python") == engine.name


@pytest.mark.asyncio
async def test_conversation_deleted_returns_false_without_falcon(
    without_falcon: None,
) -> None:
    context = ToolContext(user=None, organization=None, workspace=None)
    agent = AgentLoop(context, _EvalConversation())

    assert await agent._conversation_deleted() is False


@pytest.mark.asyncio
async def test_conversation_deleted_short_circuits_when_already_marked(
    without_falcon: None,
) -> None:
    context = ToolContext(user=None, organization=None, workspace=None)
    agent = AgentLoop(context, _EvalConversation())
    agent.conversation_deleted = True

    assert await agent._conversation_deleted() is True


@pytest.mark.asyncio
async def test_other_falcon_model_helpers_return_safely_without_falcon(
    without_falcon: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "channels.db.close_old_connections", lambda: None, raising=False
    )
    context = ToolContext(user=None, organization=None, workspace=None)
    conversation = _EvalConversation()
    agent = AgentLoop(context, conversation)

    await agent._write_pending_refused_access_changes([{"effect": "role_change"}])

    assert agent._read_pending_refused_access_changes() == [{"effect": "role_change"}]
    assert await agent._load_memories() == []
    assert await agent._save_conversation_title("Generated title") is False
