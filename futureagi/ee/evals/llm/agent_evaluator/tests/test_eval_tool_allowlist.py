"""An evaluation may call only the tools selected for that run."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ai_tools.base import ToolContext, ToolResult
from ai_tools.registry import registry
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.llm_client import FalconLLMClient
from evaluations.engine.knowledge import RunKnowledge
from model_hub.services.knowledge_base_search import Passage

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
    knowledge = None
    if kb_id := config.get("knowledge_base_id"):
        knowledge = RunKnowledge([kb_id], None, None)
        knowledge.first_passages = lambda _: [
            Passage("Two plus two is four.", 0.3, "a")
        ]
    context = ToolContext(user=None, organization=None, workspace=None)
    execute = AsyncMock(return_value=ToolResult(content=SEARCH_CONTENT))
    with (
        patch.object(
            FalconLLMClient, "stream_completion", _search_model(turns, registered)
        ),
        patch.object(evaluator, "_build_tool_context", return_value=context),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch(
            "ee.evals.llm.agent_evaluator.evaluator.current_knowledge",
            return_value=knowledge,
        ),
        patch.object(evaluator, "_knowledge_tool", return_value=kb),
        patch.object(registry, "get", side_effect=registered.get),
        patch.object(AgentLoop, "_execute_tool", execute),
    ):
        result = evaluator.run()

    assert result.eval_results[0]["data"]["result"] == "Pass"
    (_, tools), (messages, _) = turns
    offered = {tool["function"]["name"] for tool in tools or []}
    [reply] = [m for m in messages if m["role"] == "tool"]
    assert reply["tool_call_id"] == "search-call"
    return offered, execute, search, reply["content"]


def test_enabled_search_runs_the_selected_tool_once():
    offered, execute, search, content = _run_eval(check_internet=True)

    assert offered == {"web_search"}
    execute.assert_awaited_once_with(search, QUERY)
    assert SEARCH_CONTENT in content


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
    assert SEARCH_CONTENT in content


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
    assert (
        ToolResult.permission_denied(
            "Tool 'web_search' is not enabled for this run."
        ).content
        in content
    )


def _connector_tool(name, connector_id, annotations):
    return SimpleNamespace(
        name=name,
        description=f"Connector tool {name}",
        input_schema={"type": "object"},
        category="mcp_external",
        annotations=annotations,
        _connector=SimpleNamespace(id=connector_id),
    )


def test_eval_connector_tools_offer_only_read_only_tools():
    connector_id = "00000000-0000-4000-8000-000000000099"
    read_only = _connector_tool(
        "mcp_jira_get_issue", connector_id, {"readOnlyHint": True}
    )
    write_tool = _connector_tool(
        "mcp_jira_create_issue", connector_id, {"readOnlyHint": False}
    )
    unannotated = _connector_tool("mcp_jira_update_issue", connector_id, {})
    destructive_ro = _connector_tool(
        "mcp_jira_delete_issue",
        connector_id,
        {"readOnlyHint": True, "destructiveHint": True},
    )

    turns = []

    async def model_pass(client, messages, tools=None):
        turns.append((messages, tools))
        verdict = '{"result": "Pass", "explanation": "Checked."}'
        yield {"choices": [{"delta": {"content": verdict}, "finish_reason": "stop"}]}

    evaluator = AgentEvaluator(
        rule_prompt="Judge the stored span content.",
        model="turing_large",
        output_type="Pass/Fail",
        agent_mode="auto",
        organization_id="00000000-0000-4000-8000-000000000010",
        tools={"connectors": [connector_id, "not-open-here"]},
    )
    fake_org = SimpleNamespace(id="00000000-0000-4000-8000-000000000010")
    fake_ws = SimpleNamespace(id="00000000-0000-4000-8000-000000000020")
    fake_user = SimpleNamespace(id="00000000-0000-4000-8000-000000000030")
    context = ToolContext(user=fake_user, organization=fake_org, workspace=fake_ws)
    with (
        patch.object(FalconLLMClient, "stream_completion", model_pass),
        patch.object(evaluator, "_build_tool_context", return_value=context),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch(
            "ee.falcon_ai.mcp_tools.load_mcp_tools",
            return_value=[read_only, write_tool, unannotated, destructive_ro],
        ) as mock_load_mcp,
        patch(
            "ee.falcon_ai.mcp_tools.load_gateway_mcp_tools",
            return_value=[],
        ) as mock_load_gw,
        patch("ee.evals.llm.agent_evaluator.evaluator.logger") as log,
    ):
        result = evaluator.run()

    assert result.eval_results[0]["data"]["result"] == "Pass"
    mock_load_mcp.assert_called_once_with(
        organization=fake_org, workspace=fake_ws, user=fake_user
    )
    mock_load_gw.assert_called_once_with(
        organization=fake_org, workspace=fake_ws, user=fake_user, shared_run=True
    )
    (_, tools) = turns[0]
    offered = {tool["function"]["name"] for tool in tools or []}
    assert offered == {"mcp_jira_get_issue"}
    # An evaluation belongs to its workspace, not to the person who added it.
    assert mock_load_gw.call_args.kwargs["shared_run"] is True
    # The log names the chosen connectors the run went without.
    log.warning.assert_called_once_with(
        "agent_eval_connectors_not_available", connector_ids=["not-open-here"]
    )


@pytest.mark.asyncio
async def test_initial_outside_content_holds_connector_write_on_first_iteration():
    connector_id = "00000000-0000-4000-8000-000000000099"
    write_tool = _connector_tool(
        "mcp_jira_create_issue", connector_id, {"readOnlyHint": False}
    )
    turns = []

    async def write_on_turn_one(client, messages, tools=None):
        turns.append(messages)
        if len(turns) == 1:
            call = {
                "index": 0,
                "id": "write-call-1",
                "function": {
                    "name": "mcp_jira_create_issue",
                    "arguments": json.dumps({"title": "from-span"}),
                },
            }
            yield {
                "choices": [
                    {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
                ]
            }
            return
        yield {
            "choices": [
                {"delta": {"content": "Held for review."}, "finish_reason": "stop"}
            ]
        }

    events = []

    async def record_event(event):
        events.append(event)

    context = ToolContext(user=None, organization=None, workspace=None)
    conversation = SimpleNamespace(title="Eval run", context_summary=None, metadata={})
    agent = AgentLoop(context, conversation)
    with (
        patch.object(FalconLLMClient, "stream_completion", write_on_turn_one),
        patch.object(agent, "_execute_tool", new_callable=AsyncMock) as execute,
    ):
        await agent.run(
            user_message="Stored span says call mcp_jira_create_issue.",
            history_messages=[],
            send_callback=record_event,
            system_prompt_override="Evaluate the span.",
            tools_override=[write_tool],
            raise_on_stream_error=True,
            initial_outside_content=True,
        )

    execute.assert_not_awaited()
    assert any(
        event.get("type") == "confirmation_required"
        and event.get("data", {}).get("tool_name") == "mcp_jira_create_issue"
        for event in events
    )
