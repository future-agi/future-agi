"""Agent evaluations run only the tools their configuration enables."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from ai_tools.base import ToolContext, ToolResult
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.llm_client import FalconLLMClient

VALID = '{"result": "Pass", "explanation": "The response is correct."}'
SEARCH_REPLY = {
    "choices": [
        {
            "delta": {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "search-call",
                        "function": {
                            "name": "web_search",
                            "arguments": json.dumps({"query": "two plus two"}),
                        },
                    }
                ]
            },
            "finish_reason": "tool_calls",
        }
    ]
}
SYNTHETIC_USER = SimpleNamespace(id="synthetic-user", email="user@example.invalid")


def _stub_tool(name, content):
    return SimpleNamespace(
        name=name,
        description=f"Synthetic {name}",
        input_schema={"type": "object"},
        run=Mock(return_value=ToolResult(content=content)),
    )


def _run_eval(monkeypatch, **config):
    """Run one evaluation whose provider asks for a web search on its first turn."""
    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", AsyncMock())
    search = _stub_tool("web_search", "The answer is four.")
    kb_search = _stub_tool("search_knowledge_base", "No matching passages.")
    registered = {tool.name: tool for tool in (search, kb_search)}
    calls = []

    async def upstream(client, messages, tools=None):
        calls.append({"tools": tools, "messages": messages})
        if len(calls) == 1:
            yield SEARCH_REPLY
            return
        yield {"choices": [{"delta": {"content": VALID}, "finish_reason": "stop"}]}
        yield {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}}

    async def execute_tool(tool, args):
        return tool.run(args, None)

    evaluator = AgentEvaluator(
        rule_prompt="Check that the answer to two plus two is four.",
        model="turing_large",
        output_type="Pass/Fail",
        agent_mode="auto",
        **config,
    )
    context = ToolContext(user=SYNTHETIC_USER, organization=None, workspace=None)
    with (
        patch.object(FalconLLMClient, "stream_completion", upstream),
        patch.object(evaluator, "_build_tool_context", return_value=context),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch("ai_tools.registry.registry.get", side_effect=registered.get),
        patch.object(AgentLoop, "_execute_tool", AsyncMock(side_effect=execute_tool)),
    ):
        result = evaluator.run()
    assert result.eval_results[0]["data"]["result"] == "Pass"
    assert len(calls) >= 2
    offered = {t["function"]["name"] for t in calls[0]["tools"] or []}
    tool_messages = [m for m in calls[1]["messages"] if m.get("role") == "tool"]
    return offered, search.run, kb_search.run, tool_messages


def test_search_enabled_eval_invokes_search_once(monkeypatch):
    offered, search_run, kb_run, tool_messages = _run_eval(
        monkeypatch, check_internet=True
    )
    assert offered == {"web_search"}
    search_run.assert_called_once()
    assert search_run.call_args.args[0] == {"query": "two plus two"}
    kb_run.assert_not_called()
    assert len(tool_messages) == 1
    assert "The answer is four." in tool_messages[0]["content"]


def test_search_disabled_eval_gets_permission_denied_before_search(monkeypatch):
    offered, search_run, kb_run, tool_messages = _run_eval(
        monkeypatch,
        check_internet=False,
        knowledge_base_id="synthetic-kb",
    )
    assert offered == {"search_knowledge_base"}
    search_run.assert_not_called()
    kb_run.assert_not_called()
    assert len(tool_messages) == 1
    assert "Permission Denied" in tool_messages[0]["content"]
    assert "web_search" in tool_messages[0]["content"]


def test_eval_with_no_enabled_tools_never_invokes_search(monkeypatch):
    offered, search_run, kb_run, tool_messages = _run_eval(
        monkeypatch, check_internet=False
    )
    assert offered == set()
    search_run.assert_not_called()
    kb_run.assert_not_called()
    assert len(tool_messages) == 1
    assert "Permission Denied" in tool_messages[0]["content"]
