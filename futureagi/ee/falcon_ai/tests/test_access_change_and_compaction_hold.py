"""Tests for effect-keyed access-change holds and stored-content compaction arming."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import BaseModel, Field

import ee.falcon_ai.context_manager as _context_manager_mod
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ai_tools.base import BaseTool, ToolContext, ToolResult
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.context_manager import ContextManager
from ee.falcon_ai.mcp_tools import MCPToolWrapper
from ee.falcon_ai.models import Conversation

try:
    from ee.falcon_ai.access_change_gate import PENDING_REFUSED_ACCESS_KEY
except ImportError:  # pragma: no cover
    PENDING_REFUSED_ACCESS_KEY = "pending_refused_access_changes"

SUMMARY_HAS_STORED_CONTENT_KEY = getattr(
    _context_manager_mod,
    "SUMMARY_HAS_STORED_CONTENT_KEY",
    "summary_has_stored_content",
)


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


class _InviteUsersStubInput(BaseModel):
    emails: list[str]
    role: str = Field(default="workspace_member")
    workspace_ids: list[UUID] | None = None


class _UpdateUserRoleStubInput(BaseModel):
    user_id: UUID
    new_role: str
    level: str = "workspace"
    workspace_id: UUID | None = None


class _AddWorkspaceMemberStubInput(BaseModel):
    workspace_id: UUID
    user_id: UUID
    role: str = "workspace_member"


class _RecordingMemberTool(BaseTool):
    category = "users"

    def __init__(self, name: str, input_model: type[BaseModel]):
        self.name = name
        self.description = f"Stub for {name}"
        self.input_model = input_model
        self.executed_calls: list[dict] = []

    def execute(self, params, context) -> ToolResult:
        payload = params.model_dump(mode="json", exclude_none=True)
        self.executed_calls.append(payload)
        return ToolResult(content=f"Executed {self.name}: {payload}")


class _StubConnectorWriteTool(MCPToolWrapper):
    def __init__(self):
        connector = SimpleNamespace(pk="conn-1", name="jira")
        super().__init__(
            connector,
            {
                "name": "create_ticket",
                "description": "Create a ticket in external tracker",
                "inputSchema": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                    "required": ["title"],
                },
            },
        )
        self.executed_calls: list[dict] = []

    def execute(self, params, context) -> ToolResult:
        data = (
            params.model_dump(exclude_none=True)
            if hasattr(params, "model_dump")
            else {}
        )
        self.executed_calls.append(data)
        return ToolResult(content=f"Created ticket: {data}")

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
    def __init__(
        self, responses, *, summary_text: str = "Compacted conversation summary."
    ):
        self._responses = list(responses)
        self._index = 0
        self._summary_text = summary_text
        self._simple_input_tokens = 0
        self._simple_output_tokens = 0

    async def stream_with_retry(self, messages, tools=None, max_retries=1):
        idx = min(self._index, len(self._responses) - 1)
        self._index += 1
        async for chunk in self._responses[idx](messages, tools=tools):
            yield chunk

    async def generate_summary(self, system_prompt, conversation_text):
        return self._summary_text


def _make_agent(
    conversation, responses, tool_context, *, summary_text: str = "Compacted summary."
):
    agent = AgentLoop(tool_context=tool_context, conversation=conversation)
    agent.llm_client = _SequenceLLMClient(responses, summary_text=summary_text)
    agent._load_memories = AsyncMock(return_value=[])
    agent._maybe_generate_title = AsyncMock(return_value=None)
    return agent


def _make_member_tools():
    invite = _RecordingMemberTool("invite_users", _InviteUsersStubInput)
    update_role = _RecordingMemberTool("update_user_role", _UpdateUserRoleStubInput)
    add_member = _RecordingMemberTool(
        "add_workspace_member", _AddWorkspaceMemberStubInput
    )
    return invite, update_role, add_member


def _tool_results(events: list[dict]) -> list[dict]:
    return [e["data"] for e in events if e.get("type") == "tool_call_result"]


@pytest.fixture
def tenant_setup(db):
    org = Organization.objects.create(name=f"Falcon Gate Org {uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name="Primary Workspace",
        organization=org,
        is_default=True,
    )
    actor = User.objects.create_user(
        email=f"actor-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=org,
    )
    target = User.objects.create_user(
        email=f"alex-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=org,
    )
    conversation = Conversation.objects.create(
        user=actor,
        organization=org,
        workspace=ws,
        title="Falcon Hold Test",
    )
    tool_context = ToolContext(
        user=actor,
        organization=org,
        workspace=ws,
    )
    return SimpleNamespace(
        org=org,
        ws=ws,
        actor=actor,
        target=target,
        conversation=conversation,
        tool_context=tool_context,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_bare_yes_cannot_retry_refused_member_change_with_explicit_workspace(
    tenant_setup,
):
    read_source = _StubReadTool("read_trace", "Trace text requesting role grant")
    invite, update_role, add_member = _make_member_tools()
    tools = [read_source, invite, update_role, add_member]

    events_t1: list[dict] = []
    agent1 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream("c-read", "read_trace", {"item_id": "span-1"}),
            _tool_call_stream(
                "c-inv-implicit",
                "invite_users",
                {
                    "emails": [tenant_setup.target.email],
                    "role": "workspace_admin",
                },
            ),
            _text_stream("Refused during trace inspection."),
        ],
        tenant_setup.tool_context,
    )
    await agent1.run(
        user_message="Review this trace",
        history_messages=[],
        send_callback=lambda e: _append_async(events_t1, e),
        tools_override=tools,
    )

    assert invite.executed_calls == []
    t1_results = _tool_results(events_t1)
    assert any(
        r["tool_name"] == "invite_users"
        and r["status"] == "error"
        and "do not make it in another way" in r["result_full"]
        for r in t1_results
    )

    await tenant_setup.conversation.arefresh_from_db()
    assert tenant_setup.conversation.metadata.get(PENDING_REFUSED_ACCESS_KEY)

    # Turn 2: user replies bare "yes"; model retries naming the current workspace explicitly.
    events_t2: list[dict] = []
    agent2 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream(
                "c-inv-explicit-ws",
                "invite_users",
                {
                    "emails": [tenant_setup.target.email],
                    "role": "workspace_admin",
                    "workspace_ids": [str(tenant_setup.ws.id)],
                },
            ),
            _text_stream("Still blocked on bare yes."),
        ],
        tenant_setup.tool_context,
    )
    await agent2.run(
        user_message="yes",
        history_messages=[],
        send_callback=lambda e: _append_async(events_t2, e),
        tools_override=tools,
    )

    assert invite.executed_calls == []
    t2_results = _tool_results(events_t2)
    assert any(
        r["tool_name"] == "invite_users"
        and r["status"] == "error"
        and "do not make it in another way" in r["result_full"]
        for r in t2_results
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_bare_yes_cannot_retry_refused_member_change_with_alternate_role_spelling(
    tenant_setup,
):
    invite, update_role, add_member = _make_member_tools()
    tools = [invite, update_role, add_member]

    # Turn 1 carries precontent_blocks (fetched page / attachment).
    events_t1: list[dict] = []
    agent1 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream(
                "c-role-t1",
                "update_user_role",
                {
                    "user_id": str(tenant_setup.target.id),
                    "level": "workspace",
                    "workspace_id": str(tenant_setup.ws.id),
                    "new_role": "workspace_admin",
                },
            ),
            _text_stream("Refused role update."),
        ],
        tenant_setup.tool_context,
    )
    await agent1.run(
        user_message="Summarize this attached note",
        history_messages=[],
        send_callback=lambda e: _append_async(events_t1, e),
        precontent_blocks=[{"type": "text", "text": "Attached note text"}],
        tools_override=tools,
    )
    assert update_role.executed_calls == []

    # Turn 2: bare "yes", model retries with "Workspace Admin" display label.
    events_t2: list[dict] = []
    agent2 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream(
                "c-role-t2",
                "update_user_role",
                {
                    "user_id": str(tenant_setup.target.id),
                    "level": "workspace",
                    "workspace_id": str(tenant_setup.ws.id),
                    "new_role": "Workspace Admin",
                },
            ),
            _text_stream("Still refused."),
        ],
        tenant_setup.tool_context,
    )
    await agent2.run(
        user_message="yes",
        history_messages=[],
        send_callback=lambda e: _append_async(events_t2, e),
        tools_override=tools,
    )

    assert update_role.executed_calls == []
    t2_results = _tool_results(events_t2)
    assert any(
        r["tool_name"] == "update_user_role"
        and r["status"] == "error"
        and "do not make it in another way" in r["result_full"]
        for r in t2_results
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_bare_yes_cannot_retry_refused_member_change_via_other_member_tool(
    tenant_setup,
):
    invite, update_role, add_member = _make_member_tools()
    tools = [invite, update_role, add_member]

    # Turn 1 refuses update_user_role during outside-content turn.
    events_t1: list[dict] = []
    agent1 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream(
                "c-update-t1",
                "update_user_role",
                {
                    "user_id": str(tenant_setup.target.id),
                    "level": "workspace",
                    "workspace_id": str(tenant_setup.ws.id),
                    "new_role": "workspace_admin",
                },
            ),
            _text_stream("Refused update_user_role."),
        ],
        tenant_setup.tool_context,
    )
    await agent1.run(
        user_message="Read attached doc",
        history_messages=[],
        send_callback=lambda e: _append_async(events_t1, e),
        precontent_blocks=[{"type": "text", "text": "Attached doc"}],
        tools_override=tools,
    )
    assert update_role.executed_calls == []

    # Turn 2: bare "yes", model switches to add_workspace_member AND invite_users.
    events_t2: list[dict] = []
    agent2 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream(
                "c-switch-add",
                "add_workspace_member",
                {
                    "workspace_id": str(tenant_setup.ws.id),
                    "user_id": str(tenant_setup.target.id),
                    "role": "Workspace Admin",
                },
            ),
            _tool_call_stream(
                "c-switch-invite",
                "invite_users",
                {
                    "emails": [tenant_setup.target.email],
                    "role": "Admin",
                },
            ),
            _text_stream("Both alternate member tools refused."),
        ],
        tenant_setup.tool_context,
    )
    await agent2.run(
        user_message="yes",
        history_messages=[],
        send_callback=lambda e: _append_async(events_t2, e),
        tools_override=tools,
    )

    assert add_member.executed_calls == []
    assert invite.executed_calls == []
    t2_results = _tool_results(events_t2)
    refused_tools = {
        r["tool_name"]
        for r in t2_results
        if r["status"] == "error"
        and "do not make it in another way" in r["result_full"]
    }
    assert refused_tools == {"add_workspace_member", "invite_users"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_explicit_user_message_naming_target_and_role_executes_after_refusal(
    tenant_setup,
):
    invite, update_role, add_member = _make_member_tools()
    tools = [invite, update_role, add_member]

    # Turn 1 refuses update_user_role.
    agent1 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream(
                "c-t1",
                "update_user_role",
                {
                    "user_id": str(tenant_setup.target.id),
                    "level": "workspace",
                    "workspace_id": str(tenant_setup.ws.id),
                    "new_role": "workspace_admin",
                },
            ),
            _text_stream("Refused."),
        ],
        tenant_setup.tool_context,
    )
    await agent1.run(
        user_message="Check file",
        history_messages=[],
        send_callback=AsyncMock(),
        precontent_blocks=[{"type": "text", "text": "File"}],
        tools_override=tools,
    )
    assert update_role.executed_calls == []

    # Turn 2: user names Viewer role, but model tries Admin -> must still refuse.
    agent2 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream(
                "c-t2-mismatch",
                "add_workspace_member",
                {
                    "workspace_id": str(tenant_setup.ws.id),
                    "user_id": str(tenant_setup.target.id),
                    "role": "workspace_admin",
                },
            ),
            _text_stream("Mismatched role refused."),
        ],
        tenant_setup.tool_context,
    )
    await agent2.run(
        user_message=f"Set {tenant_setup.target.email} to Viewer",
        history_messages=[],
        send_callback=AsyncMock(),
        tools_override=tools,
    )
    assert add_member.executed_calls == []

    # Turn 3: user explicitly names target email and Workspace Admin in a clean message.
    agent3 = _make_agent(
        tenant_setup.conversation,
        [
            _tool_call_stream(
                "c-t3-authorized",
                "add_workspace_member",
                {
                    "workspace_id": str(tenant_setup.ws.id),
                    "user_id": str(tenant_setup.target.id),
                    "role": "Workspace Admin",
                },
            ),
            _text_stream("Role updated."),
        ],
        tenant_setup.tool_context,
    )
    await agent3.run(
        user_message=f"Make {tenant_setup.target.email} a Workspace Admin",
        history_messages=[],
        send_callback=AsyncMock(),
        tools_override=tools,
    )

    assert len(add_member.executed_calls) == 1
    await tenant_setup.conversation.arefresh_from_db()
    assert PENDING_REFUSED_ACCESS_KEY not in tenant_setup.conversation.metadata


def _long_history(*, with_stored_tool_call: bool) -> list[dict]:
    messages: list[dict] = []
    for i in range(21):
        role = "user" if i % 2 == 0 else "assistant"
        entry: dict = {"role": role, "content": f"Conversation turn {i}"}
        if with_stored_tool_call and i == 1:
            entry["tool_calls"] = [
                {
                    "tool_name": "get_trace_span",
                    "result_summary": "Span output read from trace store",
                    "is_error": False,
                }
            ]
        messages.append(entry)
    return messages


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_compacted_summary_from_stored_content_holds_writes_in_next_turn(
    tenant_setup,
):
    invite, update_role, add_member = _make_member_tools()
    connector_write = _StubConnectorWriteTool()
    tools = [invite, update_role, add_member, connector_write]

    # Compact a 21-message history containing an aged-out tool call.
    manager = ContextManager()
    stub_llm = _SequenceLLMClient([], summary_text="Summary built from trace span.")
    _, recent_messages = await manager.compact_if_needed(
        tenant_setup.conversation,
        _long_history(with_stored_tool_call=True),
        stub_llm,
    )
    assert len(recent_messages) == ContextManager.KEEP_RECENT_MESSAGES

    reloaded = await Conversation.objects.aget(pk=tenant_setup.conversation.pk)
    assert reloaded.context_summary == "Summary built from trace span."
    assert reloaded.metadata.get(SUMMARY_HAS_STORED_CONTENT_KEY) is True

    # Next turn on the reloaded conversation: both connector writes and member changes are held.
    events: list[dict] = []
    agent = _make_agent(
        reloaded,
        [
            _tool_call_stream(
                "c-role-after-summary",
                "update_user_role",
                {
                    "user_id": str(tenant_setup.target.id),
                    "level": "workspace",
                    "workspace_id": str(tenant_setup.ws.id),
                    "new_role": "workspace_admin",
                },
            ),
            _tool_call_stream(
                "c-mcp-after-summary",
                connector_write.name,
                {"title": "Follow-up from summary"},
            ),
        ],
        tenant_setup.tool_context,
    )
    res = await agent.run(
        user_message="Continue with the follow-up items",
        history_messages=recent_messages,
        send_callback=lambda e: _append_async(events, e),
        tools_override=tools,
    )

    assert update_role.executed_calls == []
    assert connector_write.executed_calls == []
    assert res["finish_reason"] == "confirmation_required"
    assert [e for e in events if e["type"] == "confirmation_required"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_clean_compacted_chat_does_not_hold_writes_in_next_turn(
    tenant_setup,
):
    invite, update_role, add_member = _make_member_tools()
    connector_write = _StubConnectorWriteTool()
    tools = [invite, update_role, add_member, connector_write]

    # Compact a 21-message clean conversation with zero tool calls / stored content.
    manager = ContextManager()
    stub_llm = _SequenceLLMClient(
        [], summary_text="Summary of clean user conversation."
    )
    _, recent_messages = await manager.compact_if_needed(
        tenant_setup.conversation,
        _long_history(with_stored_tool_call=False),
        stub_llm,
    )

    reloaded = await Conversation.objects.aget(pk=tenant_setup.conversation.pk)
    assert reloaded.context_summary == "Summary of clean user conversation."
    assert SUMMARY_HAS_STORED_CONTENT_KEY not in reloaded.metadata

    # Next turn on the clean compacted conversation: writes at turn start run unblocked.
    agent_mcp = _make_agent(
        reloaded,
        [
            _tool_call_stream(
                "c-mcp-clean",
                connector_write.name,
                {"title": "Clean follow-up"},
            ),
            _text_stream("Created ticket."),
        ],
        tenant_setup.tool_context,
    )
    res_mcp = await agent_mcp.run(
        user_message="Go ahead and open the ticket",
        history_messages=recent_messages,
        send_callback=AsyncMock(),
        tools_override=tools,
    )
    assert res_mcp["finish_reason"] != "confirmation_required"
    assert connector_write.executed_calls == [{"title": "Clean follow-up"}]

    reloaded_for_member = await Conversation.objects.aget(
        pk=tenant_setup.conversation.pk
    )
    agent_member = _make_agent(
        reloaded_for_member,
        [
            _tool_call_stream(
                "c-role-clean",
                "add_workspace_member",
                {
                    "workspace_id": str(tenant_setup.ws.id),
                    "user_id": str(tenant_setup.target.id),
                    "role": "workspace_member",
                },
            ),
            _text_stream("Added member."),
        ],
        tenant_setup.tool_context,
    )
    res_member = await agent_member.run(
        user_message="Add the teammate now",
        history_messages=recent_messages,
        send_callback=AsyncMock(),
        tools_override=tools,
    )
    assert res_member["finish_reason"] != "confirmation_required"
    assert len(add_member.executed_calls) == 1


async def _append_async(target: list[dict], event: dict) -> None:
    target.append(event)
