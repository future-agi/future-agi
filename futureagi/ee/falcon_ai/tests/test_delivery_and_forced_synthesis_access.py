"""Regression tests for session access checks on frame delivery and forced synthesis."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async

from ai_tools.base import ToolContext
from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent
from ee.agenthub.cluster_rca.falcon_bridge import run_cluster_rca
from ee.falcon_ai.consumers import WORKSPACE_ACCESS_CLOSE_CODE
from ee.falcon_ai.tests.test_deleted_workspace import (
    _admin,
    _run,
    _side_workspace,
    _socket_agent,
)
from ee.falcon_ai.tests.test_run_access import (
    _conversation,
    _end_access,
    _member,
    _open_socket,
    _run_turn,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_tool_result_withheld_when_access_ends_before_delivery(
    user, organization, workspace
):
    """Revoking workspace access after tool start withholds tool_call_result."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    buffered_events = []

    async def agent_run(send_callback, one_time_callback=None, **_kwargs):
        await send_callback(
            {
                "type": "tool_call_start",
                "data": {"call_id": "c1", "tool_name": "read_records"},
            }
        )
        await sync_to_async(_end_access)(
            "workspace_access_removed", member, organization, workspace
        )
        await send_callback(
            {
                "type": "tool_call_result",
                "data": {
                    "call_id": "c1",
                    "tool_name": "read_records",
                    "status": "completed",
                    "result_full": "sensitive-tool-output",
                },
            }
        )
        return {
            "id": "m1",
            "content": "done",
            "tool_calls": [],
            "model_used": "test",
            "mode": "general",
            "input_tokens": 1,
            "output_tokens": 1,
        }

    with patch(
        "ee.falcon_ai.consumers.StreamBuffer.append_event",
        side_effect=lambda ev: buffered_events.append(ev),
    ):
        sent, _statuses = _run_turn(consumer, conversation, agent_run)

    assert "tool_call_start" in sent
    assert "tool_call_result" not in sent
    assert all(ev.get("type") != "tool_call_result" for ev in buffered_events)
    assert consumer._access_refused() is True
    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)


def test_one_time_credential_withheld_by_consumer_when_access_ends_after_issue(
    user, organization, workspace
):
    """A one-time credential is never sent via live_only_send after access ends."""
    member = _member(organization, [workspace])
    conversation = _conversation(member, organization, workspace)
    consumer = _open_socket(member)
    secret = "fagi_live_one_time_secret_token_value"

    async def agent_run(send_callback, one_time_callback=None, **_kwargs):
        await send_callback(
            {
                "type": "tool_call_start",
                "data": {"call_id": "c-key", "tool_name": "create_api_key"},
            }
        )
        await sync_to_async(_end_access)(
            "workspace_access_removed", member, organization, workspace
        )
        assert one_time_callback is not None
        await one_time_callback(
            {
                "type": "tool_call_result",
                "data": {
                    "call_id": "c-key",
                    "tool_name": "create_api_key",
                    "status": "completed",
                    "result_full": secret,
                },
            }
        )
        return {
            "id": "m2",
            "content": "created",
            "tool_calls": [],
            "model_used": "test",
            "mode": "general",
            "input_tokens": 1,
            "output_tokens": 1,
        }

    delivered_payloads = []
    orig_deliver = consumer._deliver_json

    async def spy_deliver(content, close=False):
        ok = await orig_deliver(content, close=close)
        if ok:
            delivered_payloads.append(content)
        return ok

    consumer._deliver_json = spy_deliver
    sent, _statuses = _run_turn(consumer, conversation, agent_run)

    assert "tool_call_result" not in sent
    assert secret not in repr(delivered_payloads)
    assert consumer._access_refused() is True
    consumer.close.assert_called_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)


def test_agent_loop_withholds_single_tool_result_and_credential_after_access_ends(
    user, organization, workspace, monkeypatch
):
    """Single-tool batch: access passes before execution, then ends before delivery."""
    side = _side_workspace(organization, user)
    admin = _admin(organization)
    agent, tool, spy = _socket_agent(admin, organization, side, monkeypatch)
    # First check (before tool execution) allows; second check (before delivery) refuses.
    agent.workspace_check = AsyncMock(side_effect=[True, False])
    send_callback = AsyncMock()
    one_time = AsyncMock()

    _run(agent, tool, send_callback=send_callback, one_time_callback=one_time)

    spy.assert_called_once()
    assert agent.workspace_ended is True
    sent_types = [call.args[0].get("type") for call in send_callback.await_args_list]
    assert "tool_call_result" not in sent_types
    one_time.assert_not_awaited()


def test_deliver_json_withholds_after_detached_access_refusal(
    user, organization, workspace
):
    """Once any access refusal is recorded, _deliver_json sends nothing."""
    member = _member(organization, [workspace])
    consumer = _open_socket(member)
    consumer._detached_access_ended = True

    with patch(
        "channels.generic.websocket.AsyncJsonWebsocketConsumer.send_json",
        new=AsyncMock(),
    ) as base_send:
        delivered = async_to_sync(consumer._deliver_json)(
            {"type": "tool_call_result", "data": {"result_full": "secret"}}
        )

    assert delivered is False
    base_send.assert_not_awaited()


def test_unauthenticated_cluster_rca_bridge_request_is_refused(organization, workspace):
    """Cluster analysis / forced synthesis entry point refuses unauthenticated sessions."""
    unauth_user = SimpleNamespace(is_authenticated=False, is_active=True)
    ctx = ToolContext(unauth_user, organization, workspace)
    send_callback = AsyncMock()
    cluster_uuid = str(uuid.uuid4())
    project_uuid = str(uuid.uuid4())

    with (
        patch(
            "ee.agenthub.cluster_rca.falcon_bridge._resolve_cluster",
            return_value=(cluster_uuid, project_uuid, 3),
        ),
        patch("ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent") as mock_agent_cls,
    ):
        result = async_to_sync(run_cluster_rca)(
            tool_context=ctx,
            context_info={"entity_type": "error_cluster", "entity_id": "E-1"},
            user_message="Analyze cluster",
            send_callback=send_callback,
        )

    mock_agent_cls.assert_not_called()
    assert result is not None
    assert result["content"] == ""
    sent_frames = [c.args[0] for c in send_callback.await_args_list]
    assert any(f.get("type") in ("error", "rca_error") for f in sent_frames)


def test_forced_synthesis_refuses_unauthenticated_falcon_session(
    organization, workspace
):
    """_force_synthesis refuses when the attached Falcon session is unauthenticated."""
    agent = ClusterAnalysisAgent.__new__(ClusterAnalysisAgent)
    agent.cluster_id = str(uuid.uuid4())
    agent.project_id = str(uuid.uuid4())
    agent.on_event = MagicMock()
    agent._stop_event = None
    agent._workspace_check = None
    agent._workspace_refused = False
    agent.synthesis = None
    agent.findings = []
    agent._falcon_tool_context = ToolContext(
        SimpleNamespace(is_authenticated=False, is_active=True),
        organization,
        workspace,
    )

    with patch("ee.agenthub.cluster_rca.agent.call_llm_raw") as mock_llm:
        forced = agent._force_synthesis(messages=[], turn=2)

    assert forced is False
    assert agent._workspace_refused is True
    assert agent.synthesis is None
    mock_llm.assert_not_called()
