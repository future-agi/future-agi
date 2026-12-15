"""An evaluation may call only the tools selected for that run."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ai_tools.base import ToolContext, ToolResult
from ai_tools.registry import registry
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.context_manager import frame_tool_result
from ee.falcon_ai.llm_client import FalconLLMClient

QUERY = {"query": "two plus two"}
SEARCH_CONTENT = "The answer is four."


def _tool(name, description):
    return SimpleNamespace(
        name=name, description=description, input_schema={"type": "object"}
    )


def _search_model(turns, registered=None):
    async def upstream(client, messages, tools=None):
        turns.append((messages, tools))
        if len(turns) == 1:
            # The run must keep the object it was given, even if another tool
            # has that name in the registry by the time the model replies.
            if registered is not None:
                registered["web_search"] = _tool("web_search", "Catalog search")
            call = {
                "index": 0,
                "id": "search-call",
                "function": {"name": "web_search", "arguments": json.dumps(QUERY)},
            }
            yield {
                "choices": [
                    {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
                ]
            }
            return
        verdict = '{"result": "Pass", "explanation": "The answer is correct."}'
        yield {"choices": [{"delta": {"content": verdict}, "finish_reason": "stop"}]}

    return upstream


def _run_eval(**config):
    search = _tool("web_search", "Evaluation search")
    kb = _tool("search_knowledge_base", "Search the knowledge base")
    registered = {tool.name: tool for tool in (search, kb)}
    turns = []
    evaluator = AgentEvaluator(
        rule_prompt="Check that the answer to two plus two is four.",
        model="turing_large",
        output_type="Pass/Fail",
        agent_mode="auto",
        **config,
    )
    context = ToolContext(user=None, organization=None, workspace=None)
    execute = AsyncMock(return_value=ToolResult(content=SEARCH_CONTENT))
    # A knowledge base is offered only through a trusted binding re-checked
    # against the caller (#11033); these tests cover which tools are offered.
    kb_id = config.get("knowledge_base_id")
    bound_kb = (kb, [str(kb_id)]) if kb_id else (None, [])
    with (
        patch.object(evaluator, "_build_bound_kb_tool", return_value=bound_kb),
        patch.object(
            FalconLLMClient, "stream_completion", _search_model(turns, registered)
        ),
        patch.object(evaluator, "_build_tool_context", return_value=context),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch.object(registry, "get", side_effect=registered.get),
        patch.object(AgentLoop, "_execute_tool", execute),
    ):
        result = evaluator.run()

    assert result.eval_results[0]["data"]["result"] == "Pass"
    (_, tools), (messages, _) = turns
    offered = {tool["function"]["name"] for tool in tools or []}
    [reply] = [m for m in messages if m["role"] == "tool"]
    assert reply["tool_call_id"] == "search-call"
    # The model reads each tool result inside its recorded-data frame (#10995).
    return offered, execute, search, reply["content"]


def test_enabled_search_runs_the_selected_tool_once():
    offered, execute, search, content = _run_eval(check_internet=True)

    assert offered == {"web_search"}
    execute.assert_awaited_once_with(search, QUERY)
    assert content == frame_tool_result(SEARCH_CONTENT)


def test_deferred_search_runs_the_selected_tool_once():
    def defer_search(tools, *args, **kwargs):
        return [tool for tool in tools if tool.name != "web_search"]

    with patch("ee.falcon_ai.agent.filter_tools_for_message", defer_search):
        offered, execute, search, content = _run_eval(
            check_internet=True,
            knowledge_base_id="00000000-0000-4000-8000-000000000001",
        )

    assert offered == {"search_knowledge_base"}
    execute.assert_awaited_once()
    selected, args = execute.await_args.args
    assert selected is search
    assert args == QUERY
    assert content == frame_tool_result(SEARCH_CONTENT)


@pytest.mark.asyncio
async def test_first_cluster_turn_with_empty_override_refuses_search():
    context = ToolContext(user=None, organization=None, workspace=None)
    conversation = SimpleNamespace(title="Sample cluster", context_summary=None)
    agent = AgentLoop(context, conversation)
    bridge = AsyncMock()
    with (
        patch("ee.agenthub.cluster_rca.falcon_bridge.run_cluster_rca", bridge),
        patch.object(FalconLLMClient, "stream_completion", _search_model([])),
        patch.object(agent, "_execute_tool", new_callable=AsyncMock) as execute,
    ):
        result = await agent.run(
            user_message="/cluster-rca",
            history_messages=[],
            send_callback=AsyncMock(),
            context_info={"entity_type": "error_cluster", "entity_id": "E-1"},
            skill=SimpleNamespace(slug="cluster-rca"),
            system_prompt_override="Review the sample cluster.",
            tools_override=[],
            raise_on_stream_error=True,
        )

    bridge.assert_not_called()
    execute.assert_not_awaited()
    [call] = result["tool_calls"]
    assert (call["tool_name"], call["status"]) == ("web_search", "error")
    assert (
        call["result_full"]
        == ToolResult.permission_denied(
            "Tool 'web_search' is not enabled for this run."
        ).content
    )


@pytest.mark.parametrize(
    ("knowledge_base_id", "offered_names"),
    [
        ("00000000-0000-4000-8000-000000000001", {"search_knowledge_base"}),
        (None, set()),
    ],
    ids=["knowledge-base-only", "no-tools"],
)
def test_disabled_search_returns_a_tool_refusal(knowledge_base_id, offered_names):
    offered, execute, _, content = _run_eval(
        check_internet=False, knowledge_base_id=knowledge_base_id
    )

    assert offered == offered_names
    execute.assert_not_awaited()
    assert content == frame_tool_result(
        ToolResult.permission_denied(
            "Tool 'web_search' is not enabled for this run."
        ).content
    )
