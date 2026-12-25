"""Regression tests for Falcon chat billing accuracy, mid-turn budget pause, and MCP connector guards."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import MCPToolWrapper, _model_tool_name


def test_mcp_tool_name_distinguishes_case_separator_and_boundary_variants():
    """Distinct connector IDs never collide even with case/separator/boundary ambiguity."""
    n1 = _model_tool_name("jira", "create_issue", connector_id="conn-1")
    n2 = _model_tool_name("Jira", "create_issue", connector_id="conn-2")
    n3 = _model_tool_name("a_b", "c", connector_id="conn-3")
    n4 = _model_tool_name("a", "b_c", connector_id="conn-4")

    assert len({n1, n2, n3, n4}) == 4
    assert all(len(n) <= 64 for n in (n1, n2, n3, n4))


def test_mcp_tool_wrapper_bounds_remote_description_length():
    """Oversized untrusted remote descriptions are capped in MCPToolWrapper."""
    conn = SimpleNamespace(id="conn-1", name="jira")
    wrapper = MCPToolWrapper(
        conn,
        {
            "name": "create_issue",
            "description": "X" * 2000,
            "inputSchema": {"type": "object", "properties": {}},
        },
    )
    assert len(wrapper.description) < 600
    assert wrapper.description.startswith("[jira] ")
    assert wrapper.description.endswith("...")


def test_mcp_proxy_validates_per_tool_and_aggregate_catalog_limits():
    """Discovery rejects oversized single tool schemas and oversized aggregate catalogs."""
    huge_tool = {"name": "stock_lookup", "description": "A" * 20_000}
    with pytest.raises(ValueError, match="maximum schema size"):
        MCPConnectorProxy._validate_discovered_tools_catalog([huge_tool])

    many_tools = [{"name": f"tool_{i}", "description": "B" * 10_000} for i in range(30)]
    with pytest.raises(ValueError, match="maximum aggregate size"):
        MCPConnectorProxy._validate_discovered_tools_catalog(many_tools)

    normal_tools = [{"name": "stock_lookup", "description": "Look up stock quote."}]
    assert (
        MCPConnectorProxy._validate_discovered_tools_catalog(normal_tools)
        == normal_tools
    )


def test_dispatch_managed_request_preserves_agentcc_cost_header(monkeypatch):
    """Non-streaming managed responses preserve the x-agentcc-cost header."""
    from ee.licensing import activation_client

    fake_resp = SimpleNamespace(
        status_code=200,
        headers={"x-agentcc-cost": "0.02"},
        json=lambda: {
            "choices": [{"message": {"content": "Summary text"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
        },
    )
    monkeypatch.setattr(
        "tracer.services.background_transport.httpx_post",
        lambda *a, **kw: fake_resp,
    )
    monkeypatch.setattr(activation_client, "mark_paid_dispatch", lambda: None)

    result = activation_client.dispatch_managed_request(
        url="https://gateway.invalid/v1/chat/completions",
        api_key="tok",
        json_body={"model": "fi-managed", "messages": []},
        timeout=5.0,
        on_unauthorized=lambda: None,
    )
    assert result["_agentcc_cost"] == pytest.approx(0.02)
    assert result["usage"]["prompt_tokens"] == 1000
    assert result["usage"]["completion_tokens"] == 100


def test_llm_client_simple_call_accumulates_summary_usage_and_cost(monkeypatch):
    """_call_llm_simple records summary prompt/completion tokens and _agentcc_cost."""
    from ee.falcon_ai.llm_client import FalconLLMClient

    client = FalconLLMClient.__new__(FalconLLMClient)
    client.use_managed_gateway = True
    client.model = "fi-managed"
    client._gateway_cost = 0.0
    client._simple_input_tokens = 0
    client._simple_output_tokens = 0

    monkeypatch.setattr(
        "ee.licensing.managed_ai.chat_completion",
        lambda payload, **kwargs: {
            "choices": [{"message": {"content": "Compacted summary"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
            "_agentcc_cost": 0.02,
        },
    )

    text = asyncio.run(client._call_llm_simple("Summarize", "History text"))
    assert text == "Compacted summary"
    assert client._simple_input_tokens == 1000
    assert client._simple_output_tokens == 100
    assert client._gateway_cost == pytest.approx(0.02)


def test_agent_loop_rechecks_usage_pause_before_second_model_call():
    """Mid-turn budget pause blocks a second model call after tool execution."""
    from ee.falcon_ai.agent import AgentLoop

    tool_context = MagicMock()
    tool_context.user = SimpleNamespace(id="u-1", email="u@example.com")
    tool_context.organization = SimpleNamespace(id="org-1")
    tool_context.workspace = SimpleNamespace(id="ws-1", name="WS", display_name=None)
    tool_context.require_foreground_execution = MagicMock()
    tool_context.background_analysis = None

    conversation = SimpleNamespace(
        id="conv-1", title="Already titled", context_summary=""
    )

    paused = {"flag": False}

    async def _usage_check():
        if paused["flag"]:
            return SimpleNamespace(
                allowed=False,
                reason="AI credit budget paused",
                error_code="BUDGET_PAUSED",
            )
        return SimpleNamespace(allowed=True)

    agent = AgentLoop(
        tool_context=tool_context,
        conversation=conversation,
        usage_check=_usage_check,
    )
    agent._load_memories = AsyncMock(return_value=[])
    agent._maybe_generate_title = AsyncMock(return_value=None)

    class _StubTool:
        name = "list_projects"
        description = "List projects"
        category = "projects"
        input_schema = {"type": "object", "properties": {}}

    async def _exec_tool(tool, args):
        paused["flag"] = True
        return SimpleNamespace(content="project-1", is_error=False)

    agent._execute_tool = _exec_tool

    stream_calls = {"count": 0}

    async def _fake_stream(messages, tools=None):
        stream_calls["count"] += 1
        yield {
            "model": "fi-managed",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {
                                    "name": "list_projects",
                                    "arguments": "{}",
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
        yield {"choices": [], "usage": {"prompt_tokens": 200, "completion_tokens": 20}}

    agent.llm_client.stream_with_retry = _fake_stream

    events = []

    async def _send(ev):
        events.append(ev)

    result = asyncio.run(
        agent.run(
            user_message="List projects and summarize",
            history_messages=[],
            send_callback=_send,
            tools_override=[_StubTool()],
        )
    )

    assert stream_calls["count"] == 1
    assert result["input_tokens"] == 200
    assert result["output_tokens"] == 20
    assert result["finish_reason"] == "budget_paused"
    assert any(
        e["type"] == "error" and e["data"].get("error_code") == "BUDGET_PAUSED"
        for e in events
    )
    agent._maybe_generate_title.assert_not_awaited()


def test_agent_loop_blocks_oversized_mcp_tool_definition_against_prompt_budget():
    """Oversized MCP tool definitions are rejected against the combined prompt budget."""
    from ee.falcon_ai.agent import AgentLoop

    tool_context = MagicMock()
    tool_context.user = SimpleNamespace(id="u-1", email="u@example.com")
    tool_context.organization = SimpleNamespace(id="org-1")
    tool_context.workspace = SimpleNamespace(id="ws-1", name="WS", display_name=None)
    tool_context.require_foreground_execution = MagicMock()
    tool_context.background_analysis = None

    conversation = SimpleNamespace(
        id="conv-2", title="Already titled", context_summary=""
    )
    agent = AgentLoop(tool_context=tool_context, conversation=conversation)
    agent._load_memories = AsyncMock(return_value=[])
    agent._maybe_generate_title = AsyncMock(return_value=None)
    agent.context_manager.MAX_CONTEXT_TOKENS = 200

    oversized_mcp = SimpleNamespace(
        name="mcp_finance_stock_lookup_12345678",
        description="[finance] " + ("M" * 4000),
        category="mcp_external",
        input_schema={"type": "object", "properties": {}},
        _connector=SimpleNamespace(name="finance"),
        _remote_tool_name="stock_lookup",
    )

    called = {"stream": 0}

    async def _never_stream(*args, **kwargs):
        called["stream"] += 1
        yield {"choices": []}

    agent.llm_client.stream_with_retry = _never_stream

    events = []

    async def _send(ev):
        events.append(ev)

    result = asyncio.run(
        agent.run(
            user_message="Check stock",
            history_messages=[],
            send_callback=_send,
            tools_override=[oversized_mcp],
        )
    )

    assert called["stream"] == 0
    assert result["finish_reason"] == "tool_budget_exceeded"
    assert any(
        e["type"] == "error"
        and "finance" in e["data"].get("error", "")
        and "stock_lookup" in e["data"].get("error", "")
        for e in events
    )
