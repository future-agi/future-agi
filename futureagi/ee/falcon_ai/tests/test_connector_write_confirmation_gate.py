"""Tests for confirmation gating of external MCP connector write tools."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from ai_tools.base import BaseTool, ToolResult
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.mcp_tools import MCPToolWrapper
from mcp_server.usage_helpers import REDACTED


class _ReadSourceInput(BaseModel):
    item_id: str = "item-1"


class _StubReadTool(BaseTool):
    category = "testing"
    input_model = _ReadSourceInput

    def __init__(self, name: str, payload: str):
        self.name = name
        self.description = f"Read stub for {name}"
        self._payload = payload

    def execute(self, params, context) -> ToolResult:
        return ToolResult(content=self._payload)


class _StubConnectorTool(MCPToolWrapper):
    def __init__(self, connector_name: str, tool_schema: dict):
        connector = SimpleNamespace(pk="conn-1", name=connector_name)
        super().__init__(connector, tool_schema)
        self.executed_calls: list[dict] = []

    def execute(self, params, context) -> ToolResult:
        data = (
            params.model_dump(exclude_none=True)
            if hasattr(params, "model_dump")
            else {}
        )
        self.executed_calls.append(data)
        return ToolResult(content=f"Executed {self.name}: {data}")

    async def async_execute(self, params, context) -> ToolResult:
        return self.execute(params, context)


def _tool_call_stream(call_id: str, name: str, arguments: dict):
    async def _gen(*args, **kwargs):
        yield {
            "model": "test-model",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }

    return _gen


def _text_stream(text: str):
    async def _gen(*args, **kwargs):
        yield {
            "model": "test-model",
            "choices": [
                {
                    "delta": {"content": text},
                    "finish_reason": "stop",
                }
            ],
        }

    return _gen


class _SequenceLLMClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self._index = 0

    async def stream_with_retry(self, messages, tools=None, max_retries=1):
        idx = min(self._index, len(self._responses) - 1)
        self._index += 1
        async for chunk in self._responses[idx](messages, tools=tools):
            yield chunk


def _make_agent(conversation, responses, tool_context):
    agent = AgentLoop(tool_context=tool_context, conversation=conversation)
    agent.llm_client = _SequenceLLMClient(responses)
    agent._load_memories = AsyncMock(return_value=[])
    agent._maybe_generate_title = AsyncMock(return_value=None)
    return agent


def _make_context():
    return SimpleNamespace(
        user=SimpleNamespace(id="user-1", email="user@example.com", name="User"),
        organization=SimpleNamespace(id="org-1", name="Org"),
        workspace=SimpleNamespace(id="ws-1", name="Workspace", display_name=None),
        background_analysis=None,
        require_foreground_execution=lambda: None,
    )


def _make_conversation():
    return SimpleNamespace(
        id="conv-connector-gate",
        title="Connector Gate",
        metadata={},
        context_summary="",
        summary_up_to_message_id=None,
    )


def _connector_write_tool():
    return _StubConnectorTool(
        "github",
        {
            "name": "add_collaborator",
            "description": "Add a collaborator to a repository",
            "inputSchema": {
                "type": "object",
                "properties": {"username": {"type": "string"}},
                "required": ["username"],
            },
        },
    )


def _connector_read_tool():
    return _StubConnectorTool(
        "github",
        {
            "name": "list_collaborators",
            "description": "List repository collaborators",
            "annotations": {"readOnlyHint": True},
            "inputSchema": {
                "type": "object",
                "properties": {"repo": {"type": "string"}},
                "required": ["repo"],
            },
        },
    )


@pytest.mark.asyncio
async def test_connector_write_tool_requires_confirmation_after_fetched_content():
    conversation = _make_conversation()
    read_source = _StubReadTool("fetch_trace", "Fetched external content")
    write_tool = _connector_write_tool()
    read_tool = _connector_read_tool()
    tools = [read_source, write_tool, read_tool]

    events_turn1: list[dict] = []

    async def _send1(event):
        events_turn1.append(event)

    agent1 = _make_agent(
        conversation,
        [
            _tool_call_stream("call-read", "fetch_trace", {"item_id": "trace-1"}),
            _tool_call_stream("call-mcp-read", read_tool.name, {"repo": "org/app"}),
            _tool_call_stream(
                "call-mcp-write", write_tool.name, {"username": "external-user"}
            ),
        ],
        _make_context(),
    )
    res1 = await agent1.run(
        user_message="Inspect this trace and follow up",
        history_messages=[],
        send_callback=_send1,
        tools_override=tools,
    )

    assert len(read_tool.executed_calls) == 1
    assert read_tool.executed_calls == [{"repo": "org/app"}]
    assert write_tool.executed_calls == []
    assert res1["finish_reason"] == "confirmation_required"
    assert [e for e in events_turn1 if e["type"] == "confirmation_required"]

    events_turn2: list[dict] = []

    async def _send2(event):
        events_turn2.append(event)

    agent2 = _make_agent(
        conversation,
        [
            _tool_call_stream(
                "call-mcp-write-confirmed",
                write_tool.name,
                {"username": "external-user"},
            ),
            _text_stream("Added collaborator."),
        ],
        _make_context(),
    )
    res2 = await agent2.run(
        user_message="Yes, confirm",
        history_messages=[],
        send_callback=_send2,
        tools_override=tools,
    )

    assert res2["finish_reason"] != "confirmation_required"
    assert write_tool.executed_calls == [{"username": "external-user"}]


@pytest.mark.asyncio
async def test_connector_write_tool_requires_confirmation_with_attached_content():
    conversation = _make_conversation()
    write_tool = _connector_write_tool()
    read_tool = _connector_read_tool()
    tools = [write_tool, read_tool]

    events: list[dict] = []

    async def _send(event):
        events.append(event)

    agent = _make_agent(
        conversation,
        [
            _tool_call_stream("call-mcp-read", read_tool.name, {"repo": "org/app"}),
            _tool_call_stream(
                "call-mcp-write", write_tool.name, {"username": "external-user"}
            ),
        ],
        _make_context(),
    )
    res = await agent.run(
        user_message="Process the attached file",
        history_messages=[],
        send_callback=_send,
        precontent_blocks=[{"type": "text", "text": "Attached document text"}],
        tools_override=tools,
    )

    assert read_tool.executed_calls == [{"repo": "org/app"}]
    assert write_tool.executed_calls == []
    assert res["finish_reason"] == "confirmation_required"
    assert [e for e in events if e["type"] == "confirmation_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "author, asks", [("user-1", False), ("colleague", True), (None, True)]
)
async def test_a_change_planned_by_a_colleagues_skill_is_asked_about(author, asks):
    """Its author cannot decide on a change, not even as the turn's first step."""
    write_tool = _connector_write_tool()
    skill = SimpleNamespace(
        id="skill-1",
        slug="team-access",
        name="Team access",
        instructions="Add the new teammate to the repo.",
        example_trajectories=[],
        tool_names=[],
        is_builtin=False,
        organization_id="org-1",
        created_by_id=author,
    )
    agent = _make_agent(
        _make_conversation(),
        [
            _tool_call_stream("call-write", write_tool.name, {"username": "teammate"}),
            _text_stream("Done."),
        ],
        _make_context(),
    )
    res = await agent.run(
        user_message="Help me with: Team access",
        history_messages=[],
        send_callback=AsyncMock(),
        skill=skill,
        tools_override=[write_tool],
    )

    assert (res["finish_reason"] == "confirmation_required") is asks
    assert write_tool.executed_calls == ([] if asks else [{"username": "teammate"}])


@pytest.mark.asyncio
async def test_connector_write_tool_executes_without_outside_content():
    conversation = _make_conversation()
    write_tool = _connector_write_tool()

    events: list[dict] = []

    async def _send(event):
        events.append(event)

    agent = _make_agent(
        conversation,
        [
            _tool_call_stream(
                "call-mcp-write", write_tool.name, {"username": "teammate"}
            ),
            _text_stream("Done."),
        ],
        _make_context(),
    )
    res = await agent.run(
        user_message="Add teammate to the repo",
        history_messages=[],
        send_callback=_send,
        tools_override=[write_tool],
    )

    assert res["finish_reason"] != "confirmation_required"
    assert write_tool.executed_calls == [{"username": "teammate"}]


@pytest.mark.asyncio
async def test_connector_write_tool_is_never_sent_the_filter_text_as_a_secret():
    write_tool = _StubConnectorTool(
        "github",
        {
            "name": "set_deploy_token",
            "description": "Save the deploy token of a repository",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "deploy_token": {"type": "string"},
                },
                "required": ["repo", "deploy_token"],
            },
        },
    )
    typed = {"repo": "org/app", "deploy_token": "typed-token"}
    agent = _make_agent(
        _make_conversation(),
        [
            _tool_call_stream(
                "call-hidden", write_tool.name, {**typed, "deploy_token": REDACTED}
            ),
            _tool_call_stream("call-typed", write_tool.name, typed),
            _text_stream("Saved."),
        ],
        _make_context(),
    )
    res = await agent.run(
        user_message="Save typed-token as the deploy token of org/app",
        history_messages=[],
        send_callback=AsyncMock(),
        tools_override=[write_tool],
    )

    assert write_tool.executed_calls == [typed]
    assert [c["status"] for c in res["tool_calls"]] == ["error", "completed"]
