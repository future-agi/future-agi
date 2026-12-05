"""Falcon stops working in a workspace once it is deleted.

An open socket keeps the workspace it loaded at connect. Deleting a workspace
only marks it inactive, and an organization-wide role still passes the
access check on that stale row. Each chat turn and each tool call reads the
workspace again, so a deleted one is refused like a missing one.
"""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from asgiref.sync import async_to_sync

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.registry import registry
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Conversation, Message
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db(transaction=True)


def _admin(organization):
    """Synthetic organization Admin: access to every workspace by role."""
    suffix = uuid.uuid4().hex
    admin = User.objects.create_user(
        email=f"falcon-admin-{suffix}@example.invalid",
        password="Synthetic-falcon-admin-password",
        name="Synthetic Falcon Admin",
        organization=organization,
        organization_role="Admin",
    )
    OrganizationMembership.no_workspace_objects.create(
        user=admin,
        organization=organization,
        role="Admin",
        level=Level.ADMIN,
        is_active=True,
    )
    return User.objects.get(pk=admin.pk)


def _side_workspace(organization, owner):
    return Workspace.no_workspace_objects.create(
        name=f"Synthetic side {uuid.uuid4().hex[:8]}",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )


def _delete(workspace):
    """What the workspace delete endpoint does: mark it and its members inactive."""
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)
    WorkspaceMembership.no_workspace_objects.filter(workspace=workspace).update(
        is_active=False
    )


def _connect(user, workspace):
    """Run the socket handshake for ``user`` with ``workspace`` in the URL."""
    consumer = FalconAIConsumer()
    consumer.scope = {
        "type": "websocket",
        "query_string": f"workspace_id={workspace.id}".encode(),
        "user": user,
    }
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    consumer._membership = MagicMock(spec=consumer._membership)
    with patch("ee.falcon_ai.consumers.check_ee_feature"):
        async_to_sync(consumer.connect)()
    return consumer


def _conversation(user, organization, workspace):
    return Conversation.no_workspace_objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        title="Synthetic conversation",
    )


def _chat(consumer, conversation, message):
    """Send one chat frame. The agent run is a stub: no model, no task."""
    consumer.send_json = AsyncMock()
    consumer._start_agent_run = MagicMock()
    async_to_sync(consumer._handle_chat)(
        {
            "type": "chat",
            "conversation_id": str(conversation.id),
            "message": message,
        }
    )


def test_chat_in_a_deleted_workspace_closes_the_socket(user, organization, workspace):
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    earlier = _conversation(admin, organization, side)
    consumer = _connect(admin, side)
    consumer.accept.assert_called_once()
    assert consumer.workspace == side

    _delete(side)
    # The socket still holds the row it loaded at connect, and the Admin role
    # passes the access check on it: only a fresh read sees the delete.
    assert consumer.workspace.is_active is True
    assert admin.can_access_workspace(consumer.workspace) is True
    assert async_to_sync(consumer._workspace_still_allowed)() is False

    _chat(consumer, earlier, "synthetic chat after the workspace was deleted")

    consumer.close.assert_called_once_with(code=4003)
    consumer.send_json.assert_not_awaited()
    consumer._start_agent_run.assert_not_called()
    assert not consumer._agent_runs
    assert not Message.no_workspace_objects.filter(conversation=earlier).exists()


def test_chat_in_a_live_workspace_still_runs(user, organization, workspace):
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    current = _conversation(admin, organization, side)
    consumer = _connect(admin, side)
    assert async_to_sync(consumer._workspace_still_allowed)() is True

    _chat(consumer, current, "synthetic chat in a live workspace")

    consumer.close.assert_not_called()
    consumer.send_json.assert_not_awaited()
    consumer._start_agent_run.assert_called_once()
    saved = Message.no_workspace_objects.filter(conversation=current)
    assert [(m.role, m.content) for m in saved] == [
        ("user", "synthetic chat in a live workspace")
    ]


def _model_that_calls(tool_name, arguments):
    """A model that calls ``tool_name`` once, then answers.

    ``stream.turns`` holds the messages of every model call.
    """
    turns = []

    async def stream(messages, tools=None):
        turns.append(messages)
        if len(turns) == 1:
            call = {
                "index": 0,
                "id": "call_1",
                "function": {"name": tool_name, "arguments": json.dumps(arguments)},
            }
            yield {
                "choices": [
                    {"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
                ],
                "model": "test-model",
            }
            return
        yield {
            "choices": [{"delta": {"content": "Done"}, "finish_reason": "stop"}],
            "model": "test-model",
        }

    stream.turns = turns
    return stream


def _socket_agent(admin, organization, side, monkeypatch):
    """The agent a chat socket on ``side`` builds, and a spy on the key tool."""
    consumer = FalconAIConsumer()
    consumer.user = admin
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = side
    # Loaded now, as the socket's context is: before any delete below.
    context = ToolContext(user=admin, organization=organization, workspace=side)
    agent = AgentLoop(
        context,
        _conversation(admin, organization, side),
        workspace_check=consumer._workspace_still_allowed,
    )
    tool = registry.get("create_api_key")
    assert tool is not None
    spy = Mock(wraps=tool.run)
    monkeypatch.setattr(tool, "run", spy)
    monkeypatch.setattr(
        agent.llm_client,
        "stream_completion",
        _model_that_calls("create_api_key", {"name": "synthetic key"}),
    )
    return agent, tool, spy


def _run(agent, tool):
    return async_to_sync(agent.run)(
        "Create a user API key",
        [],
        AsyncMock(),
        tools_override=[tool],
        system_prompt_override="Use the key tool.",
        raise_on_stream_error=True,
    )


def test_tool_in_a_deleted_workspace_is_refused(
    user, organization, workspace, monkeypatch
):
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, tool, spy = _socket_agent(admin, organization, side, monkeypatch)

    _delete(side)
    result = _run(agent, tool)

    [call] = result["tool_calls"]
    assert (call["tool_name"], call["status"]) == ("create_api_key", "error")
    assert "Access denied to this workspace" in call["result_full"]
    spy.assert_not_called()
    assert not OrgApiKey.no_workspace_objects.filter(workspace=side).exists()


def test_tool_in_a_live_workspace_still_runs(
    user, organization, workspace, monkeypatch
):
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, tool, spy = _socket_agent(admin, organization, side, monkeypatch)

    result = _run(agent, tool)

    [call] = result["tool_calls"]
    assert (call["tool_name"], call["status"]) == ("create_api_key", "completed")
    spy.assert_called_once()
    assert OrgApiKey.no_workspace_objects.filter(workspace=side).count() == 1


def test_refused_tool_ends_the_reply_without_another_model_call(
    user, organization, workspace, monkeypatch
):
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, tool, spy = _socket_agent(admin, organization, side, monkeypatch)
    # A new conversation gets a generated title, which is a model call too.
    agent.conversation.title = "New conversation"
    turns = agent.llm_client.stream_completion.turns

    _delete(side)
    result = _run(agent, tool)

    assert agent.workspace_ended is True
    assert len(turns) == 1, "the model was called after the refused tool"
    assert result["content"] == ""
    assert result["title"] is None
    spy.assert_not_called()


def test_reply_in_a_live_workspace_continues_after_the_tool(
    user, organization, workspace, monkeypatch
):
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, tool, spy = _socket_agent(admin, organization, side, monkeypatch)
    agent.conversation.title = "New conversation"
    turns = agent.llm_client.stream_completion.turns

    result = _run(agent, tool)

    assert agent.workspace_ended is False
    # The tool turn, the answer after the tool result, and the title.
    assert len(turns) == 3
    assert result["content"] == "Done"
    spy.assert_called_once()


def test_cluster_analysis_refusal_ends_the_reply(
    user, organization, workspace, monkeypatch
):
    """A cluster analysis the workspace check ended marks the reply ended too,
    so the socket closes as it does after a refused tool."""
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, _tool, _spy = _socket_agent(admin, organization, side, monkeypatch)
    refusal = {"id": str(uuid.uuid4()), "content": "", "workspace_unavailable": True}
    bridge = AsyncMock(return_value=refusal)

    with patch("ee.agenthub.cluster_rca.falcon_bridge.run_cluster_rca", bridge):
        result = async_to_sync(agent.run)(
            "/cluster-rca",
            [],
            AsyncMock(),
            context_info={"entity_type": "error_cluster", "entity_id": "E-1"},
            skill=Mock(slug="cluster-rca"),
        )

    assert result is refusal
    assert agent.workspace_ended is True
    assert bridge.await_args.kwargs["workspace_check"] is agent.workspace_check
    assert agent.llm_client.stream_completion.turns == []


def _socket_on(admin, organization, side):
    """A chat socket on ``side`` whose run and close are observable."""
    consumer = FalconAIConsumer()
    consumer.user = admin
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = side
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    return consumer


def test_socket_closes_after_a_refused_tool(user, organization, workspace):
    """A tool call refused mid-reply closes the socket with 4003, as a chat
    message in that workspace does, once the reply is saved and done."""
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    conversation = _conversation(admin, organization, side)
    consumer = _socket_on(admin, organization, side)

    async def _refused_run(self, *args, **kwargs):
        self.workspace_ended = True
        return {
            "id": str(uuid.uuid4()),
            "content": "",
            "tool_calls": [],
            "completion_card": None,
            "model_used": "test-model",
            "mode": "general",
            "input_tokens": 0,
            "output_tokens": 0,
        }

    with (
        patch.object(AgentLoop, "run", _refused_run),
        patch("ee.falcon_ai.consumers.StreamBuffer"),
        patch(
            "ee.falcon_ai.consumers.check_usage",
            return_value=Mock(allowed=True, reason=""),
        ),
    ):
        async_to_sync(consumer._run_agent)(
            str(conversation.id), "synthetic question", ""
        )

    consumer.close.assert_awaited_once_with(code=4003)
    sent = [c.args[0]["type"] for c in consumer.send_json.await_args_list]
    assert sent[-1] == "done"
    assert Message.no_workspace_objects.filter(
        conversation=conversation, role="assistant"
    ).exists()
