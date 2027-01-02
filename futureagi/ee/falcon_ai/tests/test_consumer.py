"""
Unit tests for FalconAIConsumer WebSocket consumer.

Tests cover:
- Authentication enforcement (connect/reject)
- Ping/pong
- Chat message handling
- Feedback handling
- Disconnect cleanup
- Reconnect replay limited to the conversation owner
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.consumers import WORKSPACE_ACCESS_CLOSE_CODE, FalconAIConsumer

logger = logging.getLogger("tests.usage_events")


def _make_consumer(query_string="workspace_id=ws-123", user=None):
    """Create a consumer instance with a mocked scope."""
    consumer = FalconAIConsumer()
    consumer.scope = {
        "type": "websocket",
        "query_string": query_string.encode(),
        "user": user,
    }
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    # Membership revalidation has its own tests (test_consumer_membership.py).
    consumer._membership = MagicMock(
        spec=consumer._membership,
        ensure_member=AsyncMock(return_value=True),
        closed=False,
    )
    consumer._workspace_still_allowed = AsyncMock(return_value=True)
    # These protocol unit tests use synthetic user/org objects. Live turn
    # authorization and its ordering use real rows in test_chat_turn_access_gate.
    consumer._chat_access_allowed = AsyncMock(return_value=True)
    # Synthetic protocol targets are authorized here; real conversation scoping
    # and denial-before-effects are covered in test_chat_conversation_boundary.
    consumer._owns_conversation = AsyncMock(return_value=True)
    return consumer


def _make_user(is_authenticated=True, organization=None):
    """Create a mock authenticated user."""
    user = MagicMock(is_authenticated=is_authenticated)
    user.id = uuid.uuid4()
    user.email = "test@futureagi.com"
    user.organization = organization
    user.config = {}
    user.can_access_workspace = MagicMock(return_value=True)
    return user


def _make_org(org_id=None):
    """Create a mock organization."""
    org = MagicMock()
    org.id = org_id or uuid.uuid4()
    return org


@pytest.mark.asyncio
@pytest.mark.django_db
class TestFalconAIConsumer:
    # --- Authentication ---
    #
    # A refusal accepts the handshake only to deliver its close code: a
    # browser cannot read a code sent before acceptance, so the client would
    # keep reconnecting. Nothing else is sent and no group is joined.

    async def test_rejects_unauthenticated_connection(self):
        """Should close with 4001 when user is not in scope."""
        consumer = _make_consumer(user=None)
        await consumer.connect()
        consumer.close.assert_called_with(code=4001)
        consumer.accept.assert_awaited_once()
        consumer.send_json.assert_not_called()
        consumer.channel_layer.group_add.assert_not_called()

    async def test_rejects_anonymous_user(self):
        """Should close with 4001 when user.is_authenticated is False."""
        user = _make_user(is_authenticated=False)
        consumer = _make_consumer(user=user)
        await consumer.connect()
        consumer.close.assert_called_with(code=4001)

    # --- Organization authorization ---

    @patch.object(FalconAIConsumer, "_get_organization", new_callable=AsyncMock)
    async def test_rejects_user_without_organization(self, mock_get_org):
        """Should close with 4002 when user has no organization."""
        mock_get_org.return_value = None
        user = _make_user(is_authenticated=True)
        consumer = _make_consumer(query_string="", user=user)
        await consumer.connect()
        consumer.close.assert_called_with(code=4002)
        consumer.accept.assert_awaited_once()
        consumer.send_json.assert_not_called()
        consumer.channel_layer.group_add.assert_not_called()

    # --- Valid connection ---

    @patch("ee.falcon_ai.consumers.check_ee_feature")
    @patch.object(FalconAIConsumer, "_get_workspace", new_callable=AsyncMock)
    @patch.object(FalconAIConsumer, "_get_organization", new_callable=AsyncMock)
    async def test_accepts_valid_connection(
        self,
        mock_get_org,
        mock_get_ws,
        mock_check_feature,
    ):
        """Should accept connection with valid auth and org."""
        org = _make_org()
        mock_get_org.return_value = org
        mock_get_ws.return_value = MagicMock(id=uuid.uuid4())

        user = _make_user(is_authenticated=True, organization=org)
        consumer = _make_consumer(query_string="", user=user)
        await consumer.connect()

        consumer.accept.assert_called_once()
        assert consumer.organization == org
        mock_check_feature.assert_called_once()

    @patch("ee.falcon_ai.consumers.check_ee_feature")
    @patch.object(FalconAIConsumer, "_get_organization", new_callable=AsyncMock)
    async def test_rejects_unlicensed_organization(
        self,
        mock_get_org,
        mock_check_feature,
    ):
        from tfc.ee_gating import FeatureUnavailable

        org = _make_org()
        mock_get_org.return_value = org
        mock_check_feature.side_effect = FeatureUnavailable("falcon_ai")
        consumer = _make_consumer(query_string="", user=_make_user(organization=org))

        await consumer.connect()

        # The OSS stub's upgrade-required code; 4003 would make the client
        # treat the refusal as a rejected token and refresh it.
        consumer.close.assert_called_once_with(code=4402)
        consumer.accept.assert_awaited_once()
        consumer.send_json.assert_not_called()
        consumer.channel_layer.group_add.assert_not_called()

    # --- Ping / pong ---

    async def test_ping_pong(self):
        """Should respond with pong for ping messages."""
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        await consumer.receive_json({"type": "ping"})
        consumer.send_json.assert_called_with({"type": "pong"})

    # --- Unknown message type ---

    async def test_unknown_message_type(self):
        """Should return error for unknown message types."""
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        await consumer.receive_json({"type": "unknown_type"})
        call_args = consumer.send_json.call_args[0][0]
        assert call_args["type"] == "error"
        assert "Unknown message type" in call_args["data"]["error"]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        ("tool_call", "finish_reason", "error_frame", "done"),
        [
            pytest.param(False, None, True, False, id="provider-error-after-text"),
            pytest.param(True, None, True, False, id="provider-error-during-tool"),
            pytest.param(False, "stop", False, False, id="eof-after-finish"),
            pytest.param(False, "stop", True, True, id="error-before-done"),
        ],
    )
    async def test_managed_stream_interruption_fails_turn(
        self,
        falcon_context,
        conversation,
        monkeypatch,
        tool_call,
        finish_reason,
        error_frame,
        done,
    ):
        delta = {"content": "I found"}
        if tool_call:
            delta = {
                "tool_calls": [
                    {"id": "call-1", "function": {"name": "whoami", "arguments": "{"}}
                ]
            }
        chunk = {"choices": [{"delta": delta, "finish_reason": finish_reason}]}
        frames = [json.dumps(chunk)]
        if error_frame:
            frames.append(json.dumps({"error": {"message": "sample provider detail"}}))
        if done:
            frames.append("[DONE]")
        body = "".join(f"data: {frame}\n\n" for frame in frames)
        handler = MagicMock(return_value=httpx.Response(200, text=body))
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
        )
        monkeypatch.setattr("ee.usage.deployment.DeploymentMode.is_cloud", lambda: True)
        monkeypatch.setattr(
            "ee.licensing.managed_ai._cloud_gateway_credentials",
            lambda: ("https://gateway.example.invalid", "sample-token"),
        )

        consumer = _make_consumer()
        consumer.user = falcon_context.user
        consumer.organization = falcon_context.organization
        consumer.organization_id = str(falcon_context.organization.id)
        consumer.workspace = falcon_context.workspace
        consumer._get_conversation_and_history = AsyncMock(
            return_value=(conversation, [])
        )
        consumer._save_assistant_message = AsyncMock()
        consumer._emit_chat_usage = MagicMock()
        conversation_id = str(conversation.id)
        with (
            patch("ee.falcon_ai.consumers.StreamBuffer") as buffer,
            patch(
                "ee.falcon_ai.consumers.check_usage",
                return_value=SimpleNamespace(allowed=True),
            ),
            patch.object(AgentLoop, "MAX_ITERATIONS", 1),
            patch.object(AgentLoop, "_execute_tool", new_callable=AsyncMock) as execute,
        ):
            await consumer._run_agent(conversation_id, "Summarize this trace", "")

        handler.assert_called_once()
        events = [call.args[0] for call in consumer.send_json.await_args_list]
        if not tool_call:
            assert any(event["type"] == "text_delta" for event in events)
        assert events[-1]["type"] == "error"
        assert events[-1]["data"]["conversation_id"] == conversation_id
        assert "partial" in events[-1]["data"]["error"]
        assert "sample provider detail" not in repr(events)
        assert not {"done", "tool_call_start"}.intersection(e["type"] for e in events)
        buffer.return_value.set_status.assert_called_with("error")
        buffer.return_value.append_event.assert_called_with(events[-1])
        execute.assert_not_awaited()
        # Kept with its error, so that a page that is loaded again shows it too.
        consumer._save_assistant_message.assert_awaited_once()
        kept = consumer._save_assistant_message.await_args.args[1]
        assert kept["told"] == events[-1]["data"]["error"]
        assert kept["tool_calls"] == []
        consumer._emit_chat_usage.assert_not_called()

    # --- Rate limiting ---

    @patch("ee.falcon_ai.consumers.StreamBuffer")
    async def test_full_window_stop_cancels_newer_run_after_older_run_finishes(
        self, mock_buffer
    ):
        consumer = _make_consumer()
        consumer._get_conversation_and_history = AsyncMock(side_effect=RuntimeError())
        older = consumer._start_agent_run(consumer._run_agent("older", "hello", ""))
        task = consumer._start_agent_run(asyncio.Event().wait())
        try:
            await older
            mock_buffer.return_value.set_status.assert_called_with("error")
            consumer._message_timestamps = [time.time()] * consumer._rate_limit
            await consumer.receive_json({"type": "stop"})

            assert task.cancelled()
            consumer.send_json.assert_awaited_with({"type": "stopped"})
            assert len(consumer._message_timestamps) == consumer._rate_limit
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.parametrize("finished_run", [False, True], ids=["no-run", "finished"])
    async def test_stops_without_active_run_count_toward_limit(self, finished_run):
        consumer = _make_consumer()
        if finished_run:
            await consumer._start_agent_run(asyncio.sleep(0))

        for _ in range(consumer._rate_limit):
            await consumer.receive_json({"type": "stop"})
        consumer.send_json.assert_not_awaited()

        await consumer.receive_json({"type": "stop"})
        frame = consumer.send_json.await_args.args[0]
        assert frame["type"] == "error"
        assert "Rate limit exceeded" in frame["data"]["error"]

    @pytest.mark.parametrize("pending_run", [False, True], ids=["idle", "pending"])
    async def test_chat_blocked_when_rate_limit_reached(self, pending_run):
        consumer = _make_consumer()
        consumer._message_timestamps = [time.time()] * consumer._rate_limit
        consumer._handle_chat = AsyncMock()
        chat = {"type": "chat", "conversation_id": str(uuid.uuid4()), "message": "hi"}
        run = consumer._start_agent_run(asyncio.Event().wait()) if pending_run else None
        try:
            await consumer.receive_json(chat)
        finally:
            if run is not None:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)

        consumer._handle_chat.assert_not_called()
        frame = consumer.send_json.await_args.args[0]
        assert frame["type"] == "error"
        assert "Rate limit exceeded" in frame["data"]["error"]

    # --- Chat message validation ---

    async def test_chat_requires_message(self):
        """Should error when chat has empty message."""
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        await consumer.receive_json(
            {"type": "chat", "conversation_id": str(uuid.uuid4()), "message": ""}
        )
        call_args = consumer.send_json.call_args[0][0]
        assert call_args["type"] == "error"
        assert "Message is required" in call_args["data"]["error"]

    async def test_chat_requires_conversation_id(self):
        """Should error when chat has no conversation_id."""
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        await consumer.receive_json({"type": "chat", "message": "Hello"})
        call_args = consumer.send_json.call_args[0][0]
        assert call_args["type"] == "error"
        assert "conversation_id is required" in call_args["data"]["error"]

    # --- Feedback ---

    async def test_feedback_requires_message_id(self):
        """Should error when feedback has no message_id."""
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        await consumer.receive_json({"type": "feedback", "feedback": "thumbs_down"})
        call_args = consumer.send_json.call_args[0][0]
        assert call_args["type"] == "error"
        assert "message_id is required" in call_args["data"]["error"]

    @patch.object(FalconAIConsumer, "_update_message_feedback", new_callable=AsyncMock)
    async def test_feedback_success(self, mock_update):
        """Should send feedback_updated when feedback is saved."""
        mock_update.return_value = True
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        msg_id = str(uuid.uuid4())
        await consumer.receive_json(
            {"type": "feedback", "message_id": msg_id, "feedback": "thumbs_down"}
        )
        call_args = consumer.send_json.call_args[0][0]
        assert call_args["type"] == "feedback_updated"
        assert call_args["message_id"] == msg_id

    @patch.object(FalconAIConsumer, "_update_message_feedback", new_callable=AsyncMock)
    async def test_feedback_taken_back_is_stored_as_empty(self, mock_update):
        """The page sends null for a vote taken back; the column allows no null."""
        mock_update.return_value = True
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        msg_id = str(uuid.uuid4())
        await consumer.receive_json(
            {"type": "feedback", "message_id": msg_id, "feedback": None}
        )
        mock_update.assert_awaited_once_with(msg_id, "")
        assert consumer.send_json.call_args[0][0]["type"] == "feedback_updated"

    @patch.object(FalconAIConsumer, "_update_message_feedback", new_callable=AsyncMock)
    async def test_feedback_message_not_found(self, mock_update):
        """Should error when message not found for feedback."""
        mock_update.return_value = False
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        await consumer.receive_json(
            {
                "type": "feedback",
                "message_id": str(uuid.uuid4()),
                "feedback": "thumbs_down",
            }
        )
        call_args = consumer.send_json.call_args[0][0]
        assert call_args["type"] == "error"
        assert "Message not found" in call_args["data"]["error"]

    @patch.object(FalconAIConsumer, "_update_message_feedback", new_callable=AsyncMock)
    async def test_feedback_without_workspace_closes_before_the_write(
        self, mock_update
    ):
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()
        consumer._workspace_still_allowed = AsyncMock(return_value=False)

        await consumer._handle_feedback(
            {
                "type": "feedback",
                "message_id": str(uuid.uuid4()),
                "feedback": "thumbs_down",
            }
        )

        consumer.close.assert_awaited_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
        mock_update.assert_not_awaited()
        consumer.send_json.assert_not_awaited()

    async def test_reconnect_without_workspace_closes_before_the_replay(
        self, stream_buffers
    ):
        streams, reads = stream_buffers
        conversation_id = str(uuid.uuid4())
        _seed_stream(streams, conversation_id, "running")
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()
        consumer._owns_conversation = AsyncMock(return_value=True)
        consumer._workspace_still_allowed = AsyncMock(return_value=False)

        await consumer._handle_reconnect(
            {"type": "reconnect", "conversation_id": conversation_id}
        )

        consumer.close.assert_awaited_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
        consumer.send_json.assert_not_awaited()
        assert reads == [], "the buffered stream was read"

    # --- Disconnect ---

    async def test_disconnect_leaves_agent_task_running(self):
        """Disconnect lets the agent finish so the response can be saved."""
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()

        # Create a real asyncio task that we can cancel
        async def long_running():
            await asyncio.sleep(100)

        mock_task = asyncio.create_task(long_running())
        consumer._agent_task = mock_task

        await consumer.disconnect(1000)
        assert not mock_task.cancelled()
        mock_task.cancel()
        await asyncio.gather(mock_task, return_exceptions=True)

    async def test_disconnect_without_agent_task(self):
        """Should handle disconnect gracefully when no agent task is running."""
        consumer = _make_consumer()
        consumer.user = _make_user()
        consumer.organization = _make_org()
        consumer._agent_task = None

        # Should not raise
        await consumer.disconnect(1000)

    @patch("ee.falcon_ai.consumers.emit")
    @patch("ee.falcon_ai.consumers.BillingConfig")
    @patch("agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost")
    async def test_emit_chat_usage_includes_tokens_and_gateway_cost(
        self, mock_cost, mock_billing_config, mock_emit
    ):
        mock_cost.return_value = {
            "total_cost": 0.01,
            "pricing_source": "available_models",
        }
        mock_billing_config.get.return_value.calculate_ai_credits.return_value = 3

        consumer = _make_consumer()
        consumer.organization_id = "org-123"

        consumer._emit_chat_usage(
            input_tokens=100,
            output_tokens=40,
            model_used="turing_small",
            conversation_id="conv-123",
            gateway_cost_usd=0.02,
        )

        event = mock_emit.call_args.args[0]
        assert event.event_type == "falcon_ai_chat"
        assert event.amount == 3
        assert event.properties["prompt_tokens"] == 100
        assert event.properties["completion_tokens"] == 40
        assert event.properties["total_tokens"] == 140
        assert event.properties["gateway_cost_usd"] == "0.02"
        assert event.properties["raw_cost_usd"] == "0.02"
        assert event.properties["pricing_source"] == "gateway"
        assert event.properties["workspace_id"] == ""

        mock_emit.reset_mock()
        consumer.workspace = SimpleNamespace(id="ws-falcon")
        consumer._emit_chat_usage(
            input_tokens=100,
            output_tokens=40,
            model_used="turing_small",
            conversation_id="conv-123",
            gateway_cost_usd=0.02,
        )
        assert mock_emit.call_args.args[0].properties["workspace_id"] == "ws-falcon"

    @pytest.mark.parametrize(
        ("model", "gateway_cost", "held", "expected"),
        [
            ("gemini-3.7-flash", 0.02, True, 0.01),
            ("gemini-3.7-flash", 0.02, False, 0.02),
            ("turing_small", 0.02, True, 0.02),
            # No gateway cost: 1M input tokens at the price of the catalogue.
            ("gemini-3.7-flash", 0, True, 0.75),
            ("gemini-3.7-flash", 0, False, 1.5),
        ],
    )
    async def test_emit_chat_usage_keeps_the_held_price(
        self, settings, monkeypatch, model, gateway_cost, held, expected
    ):
        """Gemini 3.7 Flash costs twice as much from 1 January 2027;
        PLATFORM_AI_PRICES_AT keeps the price of a chat turn."""
        from agentic_eval.core_evals.run_prompt import model_pricing

        settings.PLATFORM_AI_PRICES_AT = (
            datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC) if held else None
        )
        monkeypatch.setattr(
            model_pricing, "_utcnow", lambda: datetime(2027, 1, 2, tzinfo=UTC)
        )
        consumer = _make_consumer()
        consumer.organization_id = "org-123"
        with (
            patch("ee.falcon_ai.consumers.emit") as emit,
            patch("ee.falcon_ai.consumers.BillingConfig") as config,
        ):
            credits = config.get.return_value.calculate_ai_credits
            credits.return_value = 3
            consumer._emit_chat_usage(1_000_000, 0, model, "conv-123", gateway_cost)

        credits.assert_called_once_with(pytest.approx(expected))
        properties = emit.call_args.args[0].properties
        assert float(properties["raw_cost_usd"]) == pytest.approx(expected)
        assert float(properties["gateway_cost_usd"]) == gateway_cost

    async def test_a_root_cause_turn_is_charged_the_cost_it_reports(
        self, settings, monkeypatch
    ):
        """Its cost comes from ``call_llm_raw``, which has held the price
        already: the turn charges that figure as it is."""
        from agentic_eval.core_evals.run_prompt import model_pricing

        settings.PLATFORM_AI_PRICES_AT = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
        monkeypatch.setattr(
            model_pricing, "_utcnow", lambda: datetime(2027, 1, 2, tzinfo=UTC)
        )
        consumer = _make_consumer()
        consumer.organization_id = "org-123"
        with (
            patch("ee.falcon_ai.consumers.emit") as emit,
            patch("ee.falcon_ai.consumers.BillingConfig") as config,
        ):
            credits = config.get.return_value.calculate_ai_credits
            credits.return_value = 3
            consumer._emit_chat_usage_from_cost(0.02, "gemini-3.7-flash", "conv-123")

        credits.assert_called_once_with(0.02)
        assert emit.call_args.args[0].properties["raw_cost_usd"] == "0.02"
        assert emit.call_args.args[0].properties["workspace_id"] == ""

        emit.reset_mock()
        consumer.workspace = SimpleNamespace(id="ws-falcon-cost")
        with (
            patch("ee.falcon_ai.consumers.emit", emit),
            patch("ee.falcon_ai.consumers.BillingConfig") as config,
        ):
            config.get.return_value.calculate_ai_credits.return_value = 3
            consumer._emit_chat_usage_from_cost(0.02, "gemini-3.7-flash", "conv-123")
        assert emit.call_args.args[0].properties["workspace_id"] == "ws-falcon-cost"

    @pytest.mark.parametrize("month", [1, 2])
    @pytest.mark.parametrize(("gateway_cost", "expected"), [(0.02, 0.02), (0, 0.0)])
    async def test_emit_chat_usage_of_a_model_that_leaves_per_character_pricing(
        self, settings, monkeypatch, month, gateway_cost, expected
    ):
        """Held at a date when it priced by the character, a chat turn is
        charged as it was then, before and after its token prices begin."""
        from agentic_eval.core_evals.run_prompt import model_pricing

        settings.PLATFORM_AI_PRICES_AT = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
        monkeypatch.setattr(
            model_pricing, "_utcnow", lambda: datetime(2027, month, 2, tzinfo=UTC)
        )
        consumer = _make_consumer()
        consumer.organization_id = "org-123"
        with (
            patch("ee.falcon_ai.consumers.emit") as emit,
            patch("ee.falcon_ai.consumers.BillingConfig") as config,
        ):
            config.get.return_value.calculate_ai_credits.return_value = 3
            consumer._emit_chat_usage(
                1_000_000, 0, "gemini-2.5-pro", "conv-123", gateway_cost
            )

        properties = emit.call_args.args[0].properties
        assert float(properties["raw_cost_usd"]) == pytest.approx(expected)

    @patch("ee.falcon_ai.consumers.check_usage")
    @patch("ee.falcon_ai.url_fetcher.fetch_urls_from_message")
    @patch("ee.falcon_ai.consumers.StreamBuffer")
    @patch("ee.falcon_ai.consumers.AgentLoop")
    @patch.object(
        FalconAIConsumer, "_update_conversation_tokens", new_callable=AsyncMock
    )
    @patch.object(FalconAIConsumer, "_save_assistant_message", new_callable=AsyncMock)
    @patch.object(
        FalconAIConsumer, "_get_conversation_and_history", new_callable=AsyncMock
    )
    @patch.object(FalconAIConsumer, "_save_user_message", new_callable=AsyncMock)
    @patch("ee.falcon_ai.consumers.emit")
    @patch("ee.falcon_ai.consumers.BillingConfig")
    @patch("agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost")
    async def test_chat_message_path_emits_usage_with_accumulated_tokens(
        self,
        mock_cost,
        mock_billing_config,
        mock_emit,
        mock_save_user_message,
        mock_get_history,
        mock_save_assistant,
        mock_update_tokens,
        mock_agent_loop,
        mock_stream_buffer,
        mock_fetch_urls,
        mock_check_usage,
    ):
        mock_fetch_urls.return_value = ""
        mock_check_usage.return_value = SimpleNamespace(allowed=True, reason="")
        mock_cost.return_value = {
            "total_cost": 0.01,
            "pricing_source": "available_models",
        }
        mock_billing_config.get.return_value.calculate_ai_credits.return_value = 5

        stream_buffer = mock_stream_buffer.return_value
        stream_buffer.clear.return_value = None
        stream_buffer.set_status.return_value = None
        stream_buffer.append_event.return_value = None
        stream_buffer.cleanup_after_done.return_value = None

        agent = mock_agent_loop.return_value
        agent.partial_content = None
        agent.total_input_tokens = 0
        agent.total_output_tokens = 0
        agent.llm_client = SimpleNamespace(_gateway_cost=0.07)
        agent.run = AsyncMock(
            return_value={
                "id": str(uuid.uuid4()),
                "content": "Here is the answer.",
                "tool_calls": [],
                "completion_card": None,
                "model_used": "turing_large",
                "mode": "general",
                "input_tokens": 120,
                "output_tokens": 45,
            }
        )

        mock_save_user_message.return_value = MagicMock(id=uuid.uuid4())
        mock_get_history.return_value = (MagicMock(id=uuid.uuid4()), [])

        org = _make_org("org-123")
        workspace = MagicMock(id=uuid.uuid4())
        consumer = _make_consumer(
            query_string=f"workspace_id={workspace.id}",
            user=_make_user(organization=org),
        )
        consumer.organization = org
        consumer.organization_id = str(org.id)
        consumer.workspace = workspace
        consumer.workspace_id = str(workspace.id)
        # connect() sets the user; this test drives receive_json directly.
        consumer.user = consumer.scope["user"]
        # Conversation scoping and the workspace gate have their own tests
        # (test_workspace_memories.py); the workspace here is not a stored row.
        consumer._owns_conversation = AsyncMock(return_value=True)
        consumer._workspace_still_allowed = AsyncMock(return_value=True)

        conversation_id = str(uuid.uuid4())
        await consumer.receive_json(
            {
                "type": "chat",
                "conversation_id": conversation_id,
                "message": "Summarize usage for this turn",
                "context": {"page": "usage"},
            }
        )
        task = consumer._agent_task
        assert task is not None
        await task
        assert not task.cancelling(), "Chat turn was cancelled before completion"
        stream_buffer.cleanup_after_done.assert_called_once_with()

        event = mock_emit.call_args.args[0]
        logger.info("captured_falcon_usage_event %s", event.model_dump(mode="json"))

        assert mock_save_user_message.await_count == 1
        assert mock_save_assistant.await_count == 1
        assert mock_save_assistant.await_args.args[1]["input_tokens"] == 120
        assert mock_save_assistant.await_args.args[1]["output_tokens"] == 45
        mock_update_tokens.assert_not_awaited()
        # The run gets the socket's own workspace check for its tool calls.
        assert (
            mock_agent_loop.call_args.kwargs["workspace_check"]
            is consumer._workspace_still_allowed
        )
        # A reply the check did not end leaves the socket open.
        consumer.close.assert_not_called()

        assert event.event_type == "falcon_ai_chat"
        assert event.amount == 5
        assert event.properties["source"] == "falcon_ai"
        assert event.properties["source_id"] == conversation_id
        assert event.properties["prompt_tokens"] == 120
        assert event.properties["completion_tokens"] == 45
        assert event.properties["total_tokens"] == 165
        assert event.properties["gateway_cost_usd"] == "0.07"
        assert event.properties["pricing_source"] == "gateway"

    @patch("ee.falcon_ai.consumers.check_usage")
    @patch("ee.falcon_ai.url_fetcher.fetch_urls_from_message")
    @patch("ee.falcon_ai.consumers.StreamBuffer")
    @patch("ee.falcon_ai.consumers.AgentLoop")
    @patch.object(
        FalconAIConsumer, "_update_conversation_tokens", new_callable=AsyncMock
    )
    @patch.object(FalconAIConsumer, "_save_assistant_message", new_callable=AsyncMock)
    @patch.object(
        FalconAIConsumer, "_get_conversation_and_history", new_callable=AsyncMock
    )
    @patch.object(FalconAIConsumer, "_save_user_message", new_callable=AsyncMock)
    @patch("ee.falcon_ai.consumers.emit")
    @patch("ee.falcon_ai.consumers.BillingConfig")
    @patch("agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost")
    async def test_one_time_tool_output_reaches_socket_but_not_replay_buffer(
        self,
        mock_cost,
        mock_billing_config,
        mock_emit,
        mock_save_user_message,
        mock_get_history,
        mock_save_assistant,
        mock_update_tokens,
        mock_agent_loop,
        mock_stream_buffer,
        mock_fetch_urls,
        mock_check_usage,
    ):
        mock_fetch_urls.return_value = ""
        mock_check_usage.return_value = SimpleNamespace(allowed=True, reason="")
        mock_cost.return_value = {
            "total_cost": 0.0,
            "pricing_source": "available_models",
        }
        mock_billing_config.get.return_value.calculate_ai_credits.return_value = 0
        stream_buffer = mock_stream_buffer.return_value
        one_time_text = f"synthetic-one-time-{uuid.uuid4().hex}"
        message_id = str(uuid.uuid4())

        async def run(**kwargs):
            await kwargs["send_callback"](
                {
                    "type": "tool_call_result",
                    "data": {"call_id": "tc_1", "result_full": "Key ID only"},
                }
            )
            await kwargs["one_time_callback"](
                {
                    "type": "tool_call_result",
                    "data": {"call_id": "tc_1", "result_full": one_time_text},
                }
            )
            return {
                "id": message_id,
                "content": "Done.",
                "tool_calls": [],
                "completion_card": None,
                "model_used": "turing_large",
                "mode": "admin",
                "input_tokens": 0,
                "output_tokens": 0,
            }

        agent = mock_agent_loop.return_value
        agent.partial_content = None
        agent.llm_client = SimpleNamespace(_gateway_cost=0)
        agent.run = AsyncMock(side_effect=run)
        mock_save_user_message.return_value = MagicMock(id=uuid.uuid4())
        mock_get_history.return_value = (MagicMock(id=uuid.uuid4()), [])

        org = _make_org()
        workspace = MagicMock(id=uuid.uuid4())
        consumer = _make_consumer(
            query_string=f"workspace_id={workspace.id}",
            user=_make_user(organization=org),
        )
        consumer.organization = org
        consumer.organization_id = str(org.id)
        consumer.workspace = workspace
        consumer.workspace_id = str(workspace.id)
        # connect() sets the user; this test drives receive_json directly.
        consumer.user = consumer.scope["user"]
        # Conversation scoping and the workspace gate have their own tests
        # (test_workspace_memories.py); the workspace here is not a stored row.
        consumer._owns_conversation = AsyncMock(return_value=True)
        consumer._workspace_still_allowed = AsyncMock(return_value=True)
        consumer._chat_access_allowed = AsyncMock(return_value=True)

        conversation_id = str(uuid.uuid4())
        await consumer.receive_json(
            {
                "type": "chat",
                "conversation_id": conversation_id,
                "message": "Create a user API key named qa-key",
                "context": {"page": "usage"},
            }
        )
        task = consumer._agent_task
        assert task is not None
        await task

        sent = [c.args[0] for c in consumer.send_json.call_args_list]
        [live] = [e for e in sent if one_time_text in repr(e)]
        assert live["data"]["result_full"] == one_time_text
        assert live["data"]["conversation_id"] == conversation_id
        buffered = [c.args[0] for c in stream_buffer.append_event.call_args_list]
        assert any(e["type"] == "tool_call_result" for e in buffered)
        assert one_time_text not in repr(buffered)

    @pytest.mark.asyncio
    @patch("ee.falcon_ai.consumers.check_usage")
    @patch("ee.falcon_ai.url_fetcher.fetch_urls_from_message")
    @patch("ee.falcon_ai.consumers.StreamBuffer")
    @patch("ee.falcon_ai.consumers.AgentLoop")
    @patch.object(
        FalconAIConsumer, "_update_conversation_tokens", new_callable=AsyncMock
    )
    @patch.object(FalconAIConsumer, "_save_assistant_message", new_callable=AsyncMock)
    @patch.object(
        FalconAIConsumer, "_get_conversation_and_history", new_callable=AsyncMock
    )
    @patch.object(FalconAIConsumer, "_save_user_message", new_callable=AsyncMock)
    @patch.object(FalconAIConsumer, "_emit_chat_usage")
    async def test_turn_for_deleted_chat_sends_no_done(
        self,
        mock_emit_usage,
        mock_save_user_message,
        mock_get_history,
        mock_save_assistant,
        mock_update_tokens,
        mock_agent_loop,
        mock_stream_buffer,
        mock_fetch_urls,
        mock_check_usage,
    ):
        mock_fetch_urls.return_value = ""
        mock_check_usage.return_value = SimpleNamespace(allowed=True, reason="")
        stream_buffer = mock_stream_buffer.return_value
        agent = mock_agent_loop.return_value
        agent.partial_content = None
        agent.llm_client = SimpleNamespace(_gateway_cost=0)
        agent.run = AsyncMock(
            return_value={
                "id": str(uuid.uuid4()),
                "content": "",
                "tool_calls": [],
                "model_used": "turing_large",
                "mode": "general",
                "input_tokens": 10,
                "output_tokens": 3,
            }
        )
        # The chat was deleted during the turn: the save finds no conversation.
        mock_save_assistant.return_value = None
        mock_save_user_message.return_value = MagicMock(id=uuid.uuid4())
        mock_get_history.return_value = (MagicMock(id=uuid.uuid4()), [])

        org = _make_org("org-123")
        workspace = MagicMock(id=uuid.uuid4())
        consumer = _make_consumer(
            query_string=f"workspace_id={workspace.id}",
            user=_make_user(organization=org),
        )
        consumer.organization = org
        consumer.organization_id = str(org.id)
        consumer.workspace = workspace
        consumer.workspace_id = str(workspace.id)
        consumer.user = consumer.scope["user"]
        consumer._owns_conversation = AsyncMock(return_value=True)
        consumer._workspace_still_allowed = AsyncMock(return_value=True)
        consumer._chat_access_allowed = AsyncMock(return_value=True)

        conversation_id = str(uuid.uuid4())
        await consumer.receive_json(
            {"type": "chat", "conversation_id": conversation_id, "message": "Hi"}
        )
        await consumer._agent_task

        sent_types = [c.args[0]["type"] for c in consumer.send_json.call_args_list]
        assert "done" not in sent_types
        stream_buffer.cleanup_after_done.assert_not_called()
        assert stream_buffer.set_status.call_args.args == ("cancelled",)
        mock_update_tokens.assert_not_awaited()
        # Usage already incurred before the delete is still recorded once.
        mock_emit_usage.assert_called_once()
        assert mock_emit_usage.call_args.args[:2] == (10, 3)


def _member_with_legacy_fk(*, membership_active):
    """Synthetic user whose legacy FK points at a new organization.

    ``membership_active`` is True or False for a single membership row in that
    organization, or None for a truly legacy account with no membership rows.
    """
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )

    suffix = uuid.uuid4().hex
    org = Organization.objects.create(name=f"Synthetic Falcon scope {suffix}")
    set_workspace_context(organization=org)
    try:
        user = User.objects.create_user(
            email=f"falcon-scope-{suffix}@example.invalid",
            password="Synthetic-falcon-scope-password",
            name="Synthetic Falcon User",
            organization=org,
            organization_role="Member",
        )
        if membership_active is not None:
            OrganizationMembership.no_workspace_objects.create(
                user=user,
                organization=org,
                role="Member",
                level=Level.MEMBER,
                is_active=membership_active,
            )
    finally:
        clear_workspace_context()
    return org, User.objects.get(pk=user.pk)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "membership_active, resolves", [(None, True), (True, True), (False, False)]
)
def test_legacy_fk_resolves_only_without_membership_rows(membership_active, resolves):
    from asgiref.sync import async_to_sync

    org, user = _member_with_legacy_fk(membership_active=membership_active)
    consumer = _make_consumer(query_string="", user=user)
    consumer.user = user
    organization = async_to_sync(consumer._get_organization)()
    assert (organization.id if organization else None) == (org.id if resolves else None)


@pytest.mark.django_db(transaction=True)
def test_removed_member_connect_is_refused_before_former_org():
    from asgiref.sync import async_to_sync

    _, user = _member_with_legacy_fk(membership_active=False)
    consumer = _make_consumer(query_string="", user=user)
    async_to_sync(consumer.connect)()
    consumer.close.assert_called_once_with(code=4002)
    # Accepted only to deliver the refusal code; no group joined.
    consumer.accept.assert_awaited_once()
    consumer.channel_layer.group_add.assert_not_called()


REPLAY_TEXT_MARKER = "synthetic-replay-text"
REPLAY_TOOL_MARKER = "synthetic-replay-tool-result"


@pytest.fixture
def stream_buffers(monkeypatch):
    """In-memory stand-in for the stream buffer, keyed by conversation id.

    Returns the seeded streams and the conversation ids whose buffer was read.
    """
    streams = {}
    reads = []

    class FakeStreamBuffer:
        def __init__(self, conversation_id):
            self.conversation_id = str(conversation_id)

        def get_status(self):
            reads.append(self.conversation_id)
            return streams.get(self.conversation_id, {}).get("status")

        def turn_id(self):
            return None

        def get_all_events(self):
            reads.append(self.conversation_id)
            return list(streams.get(self.conversation_id, {}).get("events", []))

    monkeypatch.setattr("ee.falcon_ai.consumers.StreamBuffer", FakeStreamBuffer)
    return streams, reads


def _seed_stream(streams, conversation_id, status):
    """Buffer a text delta and a tool result for the conversation."""
    cid = str(conversation_id)
    events = [
        {
            "type": "text_delta",
            "data": {"delta": REPLAY_TEXT_MARKER, "conversation_id": cid},
        },
        {
            "type": "tool_call_result",
            "data": {
                "call_id": "synthetic-call",
                "tool_name": "synthetic_tool",
                "status": "completed",
                "result_summary": REPLAY_TOOL_MARKER,
                "conversation_id": cid,
            },
        },
    ]
    if status == "done":
        events.append(
            {
                "type": "done",
                "data": {"message_id": str(uuid.uuid4()), "conversation_id": cid},
            }
        )
    streams[cid] = {"status": status, "events": events}
    return events


def _workspace_peer(organization, workspace):
    """Synthetic second member of the same organization and workspace."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    suffix = uuid.uuid4().hex
    peer = User.objects.create_user(
        email=f"falcon-peer-{suffix}@example.invalid",
        password="Synthetic-falcon-peer-password",
        name="Synthetic Falcon Peer",
        organization=organization,
        organization_role="Member",
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=peer,
        organization=organization,
        defaults={"role": "Member", "level": Level.MEMBER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=peer,
        workspace=workspace,
        defaults={
            "role": "Workspace Member",
            "level": Level.WORKSPACE_MEMBER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    return User.objects.get(pk=peer.pk)


def _reconnect_frames(user, organization, workspace, conversation_id):
    """Send a reconnect frame as ``user`` and return every frame sent back."""
    from asgiref.sync import async_to_sync

    consumer = _make_consumer(query_string="", user=user)
    consumer.user = user
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = workspace
    del consumer._owns_conversation
    async_to_sync(consumer.receive_json)(
        {"type": "reconnect", "conversation_id": str(conversation_id)}
    )
    return [call.args[0] for call in consumer.send_json.call_args_list]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("status", ["running", "done"])
def test_reconnect_replays_buffered_stream_only_to_owner(
    stream_buffers, conversation, user, workspace, status
):
    streams, reads = stream_buffers
    events = _seed_stream(streams, conversation.id, status)
    organization = user.organization

    owner_frames = _reconnect_frames(user, organization, workspace, conversation.id)
    assert owner_frames[0] == {
        "type": "reconnect_status",
        "data": {
            "status": status,
            "event_count": len(events),
            "conversation_id": str(conversation.id),
        },
    }
    assert owner_frames[1:] == events
    assert REPLAY_TEXT_MARKER in str(owner_frames)
    assert REPLAY_TOOL_MARKER in str(owner_frames)

    peer = _workspace_peer(organization, workspace)
    other_org, outsider = _member_with_legacy_fk(membership_active=True)
    reads.clear()
    for caller, caller_org, caller_workspace in (
        (peer, organization, workspace),
        (outsider, other_org, None),
    ):
        frames = _reconnect_frames(
            caller, caller_org, caller_workspace, conversation.id
        )
        assert frames == [
            {
                "type": "error",
                "data": {
                    "error": "Conversation not found",
                    "conversation_id": str(conversation.id),
                },
            }
        ]
        assert REPLAY_TEXT_MARKER not in str(frames)
        assert REPLAY_TOOL_MARKER not in str(frames)
    # Neither status nor events were read for the other callers.
    assert reads == []
