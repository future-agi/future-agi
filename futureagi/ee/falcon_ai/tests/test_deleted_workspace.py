"""Falcon stops working in a workspace once it is deleted.

An open socket keeps the workspace it loaded at connect. Deleting a workspace
only marks it inactive, and an organization-wide role still passes the
access check on that stale row. Each chat turn and each tool call reads the
workspace again, so a deleted one is refused like a missing one.
"""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from asgiref.sync import async_to_sync
from pydantic import BaseModel as PydanticBaseModel

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import BaseTool, ToolContext, ToolResult
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.consumers import WORKSPACE_ACCESS_CLOSE_CODE, FalconAIConsumer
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
    consumer._run_agent = MagicMock()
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

    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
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


def _model_that_calls(tool_name, arguments, times=1):
    """A model that calls ``tool_name`` ``times`` times in one turn, then answers.

    ``stream.turns`` holds the messages of every model call.
    """
    turns = []

    async def stream(messages, tools=None):
        turns.append(messages)
        if len(turns) == 1:
            calls = [
                {
                    "index": index,
                    "id": f"call_{index + 1}",
                    "function": {
                        "name": tool_name,
                        "arguments": json.dumps(arguments),
                    },
                }
                for index in range(times)
            ]
            yield {
                "choices": [
                    {"delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}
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


WRITE_TOOL = "write_synthetic_record"


class _SyntheticWriteInput(PydanticBaseModel):
    name: str


class _SyntheticWriteTool(BaseTool):
    """Unregistered write tool. It records each workspace it writes to and
    returns text for the requesting user to see once."""

    name = WRITE_TOOL
    description = "Writes a synthetic record in the current workspace."
    category = "test"
    input_model = _SyntheticWriteInput

    def __init__(self):
        self.writes = []

    def execute(self, params, context):
        self.writes.append(context.workspace.id)
        return ToolResult(
            content=f"Record {params.name} written.",
            data={"name": params.name},
            one_time_display=f"Record {params.name} written. Shown once.",
        )


def _socket_agent(admin, organization, side, monkeypatch):
    """The agent a chat socket on ``side`` builds, and a spy on a write tool."""
    consumer = FalconAIConsumer()
    consumer.user = admin
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = side
    # Loaded now, as the socket's context is: before any delete below.
    context = ToolContext(
        user=admin,
        organization=organization,
        workspace=side,
        support_session=False,
    )
    agent = AgentLoop(
        context,
        _conversation(admin, organization, side),
        workspace_check=consumer._workspace_still_allowed,
    )
    tool = _SyntheticWriteTool()
    spy = Mock(wraps=tool.run)
    monkeypatch.setattr(tool, "run", spy)
    monkeypatch.setattr(
        agent.llm_client,
        "stream_completion",
        _model_that_calls(WRITE_TOOL, {"name": "synthetic record"}),
    )
    return agent, tool, spy


def _run(agent, tool, send_callback=None, **kwargs):
    return async_to_sync(agent.run)(
        "Write a synthetic record",
        [],
        send_callback or AsyncMock(),
        tools_override=[tool],
        system_prompt_override="Use the write tool.",
        raise_on_stream_error=True,
        **kwargs,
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
    assert (call["tool_name"], call["status"]) == (WRITE_TOOL, "error")
    assert "Access denied to this workspace" in call["result_full"]
    spy.assert_not_called()
    assert tool.writes == []


def test_tool_in_a_live_workspace_still_runs(
    user, organization, workspace, monkeypatch
):
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, tool, spy = _socket_agent(admin, organization, side, monkeypatch)

    result = _run(agent, tool)

    [call] = result["tool_calls"]
    assert (call["tool_name"], call["status"]) == (WRITE_TOOL, "completed")
    spy.assert_called_once()
    assert tool.writes == [side.id]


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


def test_failing_workspace_check_is_a_refusal(
    user, organization, workspace, monkeypatch
):
    """A check that raises refuses the tool and ends the reply, and its error
    text reaches neither the client nor the saved log."""
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, tool, spy = _socket_agent(admin, organization, side, monkeypatch)
    detail = "synthetic check failure host=db.internal"
    agent.workspace_check = AsyncMock(side_effect=RuntimeError(detail))
    turns = agent.llm_client.stream_completion.turns
    send_callback = AsyncMock()

    result = _run(agent, tool, send_callback=send_callback)

    [call] = result["tool_calls"]
    assert (call["tool_name"], call["status"]) == (WRITE_TOOL, "error")
    assert "Access denied to this workspace" in call["result_full"]
    assert agent.workspace_ended is True
    assert len(turns) == 1, "the model was called after the failed check"
    spy.assert_not_called()
    assert detail not in repr(send_callback.await_args_list)
    assert detail not in repr(result)


def test_one_time_output_is_withheld_once_its_batch_is_refused(
    user, organization, workspace, monkeypatch
):
    """Two write calls in one batch: one passes the check and runs, the other
    is refused. Access had ended before the results went out, so the one-time
    text of the call that ran is not sent."""
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, tool, spy = _socket_agent(admin, organization, side, monkeypatch)
    monkeypatch.setattr(
        agent.llm_client,
        "stream_completion",
        _model_that_calls(WRITE_TOOL, {"name": "synthetic record"}, times=2),
    )
    agent.workspace_check = AsyncMock(side_effect=[True, False])
    one_time = AsyncMock()

    result = _run(agent, tool, one_time_callback=one_time)

    statuses = sorted(call["status"] for call in result["tool_calls"])
    assert statuses == ["completed", "error"]
    spy.assert_called_once()
    assert agent.workspace_ended is True
    one_time.assert_not_awaited()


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
    consumer.scope = {"type": "websocket", "user": admin}
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = side
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    # Built outside a connection, so no channel layer has been attached.
    consumer.channel_layer = None
    return consumer


async def _refused_run(self, *args, **kwargs):
    """``AgentLoop.run`` for a reply the workspace check ended."""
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


def _with_refused_reply(start):
    """Run the async ``start`` on one loop, with every chat reply ended by the
    workspace check.

    Returns ``(start's result, stream buffer, usage)``, where ``usage`` lists
    the arguments of every usage emission.
    """
    usage = []

    def _record_usage(self, *args, **kwargs):
        usage.append(args)

    with (
        patch.object(AgentLoop, "run", _refused_run),
        patch.object(FalconAIConsumer, "_emit_chat_usage", _record_usage),
        patch("ee.falcon_ai.consumers.StreamBuffer") as buffers,
        patch(
            "ee.falcon_ai.consumers.check_usage",
            return_value=Mock(allowed=True, reason=""),
        ),
    ):
        # A bare mock would report a stop request to the run's stop watcher.
        buffers.return_value.is_stop_requested.return_value = False
        outcome = async_to_sync(start)()
    return outcome, buffers.return_value, usage


def _assistant_messages(conversation):
    return Message.no_workspace_objects.filter(
        conversation=conversation, role="assistant"
    ).count()


def test_socket_closes_after_a_refused_tool(user, organization, workspace):
    """A tool call refused mid-reply closes the socket with 4404, as a chat
    message in that workspace does, once the reply is saved and done.

    Both runs start through ``_start_agent_run`` on one loop: the waiting
    sibling is stopped, the refusing run is not, and its save, usage and close
    each happen once."""
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    conversation = _conversation(admin, organization, side)
    consumer = _socket_on(admin, organization, side)

    async def start():
        sibling = consumer._start_agent_run(asyncio.Event().wait())
        run = consumer._start_agent_run(
            consumer._run_agent(str(conversation.id), "synthetic question", "")
        )
        try:
            await run
            assert not run.cancelling(), "the refusing run was asked to stop"
            assert sibling.cancelled(), "the sibling run was not stopped"
        finally:
            if not sibling.done():
                sibling.cancel()
            await asyncio.gather(sibling, return_exceptions=True)

    _outcome, stream_buffer, usage = _with_refused_reply(start)

    consumer.close.assert_awaited_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    assert len(usage) == 1
    stream_buffer.cleanup_after_done.assert_called_once_with()
    statuses = [c.args[0] for c in stream_buffer.set_status.call_args_list]
    assert statuses == ["running"], "the finished turn was given another status"
    sent = [c.args[0]["type"] for c in consumer.send_json.await_args_list]
    assert sent[-1] == "done"
    assert _assistant_messages(conversation) == 1


def test_failed_close_after_a_refused_tool_keeps_the_turn_done(
    user, organization, workspace
):
    """Runs outlive a client disconnect, so the 4404 close can fail. The turn
    is already saved and done: a failed close must not mark it an error."""
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    conversation = _conversation(admin, organization, side)
    consumer = _socket_on(admin, organization, side)
    consumer.close = AsyncMock(side_effect=RuntimeError("synthetic closed socket"))

    async def start():
        await consumer._run_agent(str(conversation.id), "synthetic question", "")

    _outcome, stream_buffer, usage = _with_refused_reply(start)

    consumer.close.assert_awaited_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    stream_buffer.cleanup_after_done.assert_called_once_with()
    statuses = [c.args[0] for c in stream_buffer.set_status.call_args_list]
    assert statuses == ["running"], "the finished turn was marked an error"
    assert len(usage) == 1
    sent = [c.args[0]["type"] for c in consumer.send_json.await_args_list]
    assert "error" not in sent
    assert _assistant_messages(conversation) == 1
