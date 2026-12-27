"""Two-socket regression tests for Falcon chat reconnect replay and post-reconnect Stop."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis
from channels.layers import InMemoryChannelLayer

from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.stream_buffer import StreamBuffer


class _FakeRedis:
    """In-memory Redis stub supporting StreamBuffer list, status, and stop keys."""

    def __init__(self):
        self.lists: dict[str, list[str]] = {}
        self.kv: dict[str, str] = {}

    def rpush(self, key: str, value: str) -> int:
        bucket = self.lists.setdefault(key, [])
        bucket.append(value)
        return len(bucket)

    def lrange(self, key: str, start: int, end: int) -> list[str]:
        bucket = self.lists.get(key, [])
        if end == -1:
            return list(bucket[start:])
        return list(bucket[start : end + 1])

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.kv[key] = value

    def get(self, key: str):
        return self.kv.get(key)

    def delete(self, key: str) -> None:
        self.lists.pop(key, None)
        self.kv.pop(key, None)

    def expire(self, key: str, ttl: int) -> None:
        pass


def _make_consumer(
    *,
    user,
    organization,
    workspace,
    channel_layer: InMemoryChannelLayer,
    channel_name: str,
) -> tuple[FalconAIConsumer, list[dict]]:
    sent: list[dict] = []
    consumer = FalconAIConsumer()
    consumer.user = user
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = workspace
    consumer.workspace_id = str(workspace.id)
    consumer.channel_layer = channel_layer
    consumer.channel_name = channel_name
    consumer.scope = {"user": user}

    async def _send_json(payload):
        sent.append(payload)

    consumer.send_json = _send_json
    consumer._ensure_workspace = AsyncMock(return_value=True)
    consumer._close_if_workspace_unavailable = AsyncMock(return_value=False)
    consumer._stop_run_unless_allowed = AsyncMock(return_value=None)
    consumer._save_assistant_message = AsyncMock(return_value=MagicMock(id="msg-1"))
    consumer._emit_turn_usage = AsyncMock(return_value=None)
    consumer._update_conversation_tokens = AsyncMock(return_value=None)
    return consumer, sent


async def _drain_channel(consumer: FalconAIConsumer, channel_layer, channel_name: str):
    """Deliver all queued channel-layer messages to ``consumer``."""
    while True:
        try:
            msg = await asyncio.wait_for(
                channel_layer.receive(channel_name), timeout=0.05
            )
        except TimeoutError:
            break
        handler = getattr(consumer, msg["type"], None)
        if handler is not None:
            await handler(msg)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_reconnect_replays_only_unseen_events_and_receives_live_tail_and_done(
    user, organization, workspace, conversation, monkeypatch
):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(StreamBuffer, "_get_redis", classmethod(lambda cls: fake_redis))
    layer = InMemoryChannelLayer()

    c1, sent1 = _make_consumer(
        user=user,
        organization=organization,
        workspace=workspace,
        channel_layer=layer,
        channel_name="chan-socket-1",
    )
    c2, sent2 = _make_consumer(
        user=user,
        organization=organization,
        workspace=workspace,
        channel_layer=layer,
        channel_name="chan-socket-2",
    )
    c2._owns_conversation = AsyncMock(return_value=True)

    sent_one = asyncio.Event()
    socket1_disconnected = asyncio.Event()
    sent_two = asyncio.Event()
    socket2_reconnected = asyncio.Event()

    class _ControlledAgent:
        def __init__(self, *args, **kwargs):
            self.partial_content = ""
            self.partial_tool_calls = []
            self.model_used = "test-model"
            self.mode = "chat"
            self.total_input_tokens = 0
            self.total_output_tokens = 0
            self.llm_client = MagicMock(_gateway_cost=0.0)

        async def run(self, *, send_callback, **kwargs):
            await send_callback(
                {
                    "type": "text_delta",
                    "data": {"message_id": "msg-1", "delta": "one "},
                }
            )
            sent_one.set()
            await socket1_disconnected.wait()

            await send_callback(
                {
                    "type": "text_delta",
                    "data": {"message_id": "msg-1", "delta": "two "},
                }
            )
            sent_two.set()
            await socket2_reconnected.wait()

            await send_callback(
                {
                    "type": "text_delta",
                    "data": {"message_id": "msg-1", "delta": "three"},
                }
            )
            return {
                "id": "msg-1",
                "content": "one two three",
                "mode": "chat",
                "model_used": "test-model",
                "input_tokens": 1,
                "output_tokens": 1,
            }

    with (
        patch("ee.falcon_ai.consumers.AgentLoop", _ControlledAgent),
        patch(
            "ee.falcon_ai.consumers.check_usage",
            return_value=MagicMock(allowed=True),
        ),
        patch.object(
            c1,
            "_get_conversation_and_history",
            AsyncMock(return_value=(conversation, [])),
        ),
    ):
        run_task = asyncio.create_task(
            c1._run_agent(str(conversation.id), "hi", "chat")
        )
        c1._agent_task = run_task

        await asyncio.wait_for(sent_one.wait(), timeout=2)
        first_deltas = [e for e in sent1 if e.get("type") == "text_delta"]
        assert len(first_deltas) == 1
        assert first_deltas[0]["data"]["delta"] == "one "
        last_seq = first_deltas[0]["seq"]
        assert last_seq == 1

        # Socket 1 disconnects while the agent keeps running.
        c1._close_sent = True
        socket1_disconnected.set()
        await asyncio.wait_for(sent_two.wait(), timeout=2)

        # Socket 2 reconnects with last_seq=1: receives only 'two ' via replay.
        await c2._handle_reconnect(
            {"conversation_id": str(conversation.id), "last_seq": last_seq}
        )
        assert sent2[0]["type"] == "reconnect_status"
        assert sent2[0]["data"]["status"] == "running"
        assert [e["data"]["delta"] for e in sent2 if e["type"] == "text_delta"] == [
            "two "
        ]

        # Agent emits 'three' and 'done' after replay finishes; socket 2 gets them live.
        socket2_reconnected.set()
        await asyncio.wait_for(run_task, timeout=2)
        await _drain_channel(c2, layer, "chan-socket-2")

    combined = "".join(
        e["data"]["delta"]
        for e in first_deltas + sent2
        if e.get("type") == "text_delta"
    )
    assert combined == "one two three"
    assert any(e.get("type") == "done" for e in sent2)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_stop_after_reconnect_cancels_original_run_and_acknowledges_owner(
    user, organization, workspace, conversation, monkeypatch
):
    from accounts.models import Organization, User, Workspace

    fake_redis = _FakeRedis()
    monkeypatch.setattr(StreamBuffer, "_get_redis", classmethod(lambda cls: fake_redis))
    layer = InMemoryChannelLayer()

    c1, _ = _make_consumer(
        user=user,
        organization=organization,
        workspace=workspace,
        channel_layer=layer,
        channel_name="chan-stop-1",
    )
    c2, sent2 = _make_consumer(
        user=user,
        organization=organization,
        workspace=workspace,
        channel_layer=layer,
        channel_name="chan-stop-2",
    )
    c2._owns_conversation = AsyncMock(return_value=True)

    other_org = await asyncio.to_thread(
        Organization.objects.create, name="Other Stop Org"
    )
    other_user = await asyncio.to_thread(
        User.objects.create_user,
        email="other-stop@example.com",
        password="test-password-123!",
        organization=other_org,
    )
    other_ws = await asyncio.to_thread(
        Workspace.objects.create,
        name="Other Stop WS",
        organization=other_org,
        created_by=other_user,
    )
    c_other, sent_other = _make_consumer(
        user=other_user,
        organization=other_org,
        workspace=other_ws,
        channel_layer=layer,
        channel_name="chan-stop-other",
    )
    c_other._owns_conversation = AsyncMock(return_value=False)

    at_barrier = asyncio.Event()
    next_action_ran = False
    entered_cancellation_cleanup = False

    class _BarrierAgent:
        def __init__(self, *args, **kwargs):
            self.partial_content = "partial"
            self.partial_tool_calls = []
            self.model_used = "test-model"
            self.mode = "chat"
            self.total_input_tokens = 0
            self.total_output_tokens = 0
            self.llm_client = MagicMock(_gateway_cost=0.0)

        async def run(self, *, send_callback, **kwargs):
            nonlocal next_action_ran, entered_cancellation_cleanup
            at_barrier.set()
            try:
                await asyncio.sleep(30)
                next_action_ran = True
            except asyncio.CancelledError:
                entered_cancellation_cleanup = True
                raise
            return {"id": "msg-1", "content": "done"}

    with (
        patch("ee.falcon_ai.consumers.AgentLoop", _BarrierAgent),
        patch(
            "ee.falcon_ai.consumers.check_usage",
            return_value=MagicMock(allowed=True),
        ),
        patch.object(
            c1,
            "_get_conversation_and_history",
            AsyncMock(return_value=(conversation, [])),
        ),
    ):
        run_task = asyncio.create_task(
            c1._run_agent(str(conversation.id), "long reply", "chat")
        )
        c1._agent_task = run_task
        await asyncio.wait_for(at_barrier.wait(), timeout=2)

        # Disconnect socket 1 without cancelling the run.
        c1._close_sent = True
        assert not run_task.done()

        # Non-owner socket cannot cancel the owner's run.
        await c_other._handle_stop({"conversation_id": str(conversation.id)})
        assert not run_task.done()
        assert sent_other == []

        # Owner reconnects on socket 2, receives running status, then sends Stop.
        await c2._handle_reconnect({"conversation_id": str(conversation.id)})
        assert sent2[0]["type"] == "reconnect_status"
        assert sent2[0]["data"]["status"] == "running"

        await c2._handle_stop({"conversation_id": str(conversation.id)})
        await _drain_channel(c2, layer, "chan-stop-2")

    assert run_task.done()
    assert entered_cancellation_cleanup is True
    assert next_action_ran is False
    stopped_frames = [e for e in sent2 if e.get("type") == "stopped"]
    assert len(stopped_frames) == 1
    assert stopped_frames[0]["data"]["conversation_id"] == str(conversation.id)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_pieces_that_redis_does_not_keep_are_shown_and_a_reconnect_goes_on(
    user, organization, workspace, conversation, monkeypatch
):
    """Redis misses pieces in the middle. The page drops a number that is not above
    the last one, so the numbers go up, and a reconnect gets what follows its last."""

    class _MissesSome(_FakeRedis):
        def rpush(self, key, value):
            if any(f"piece-{n}." in value for n in (3, 4, 5)):
                raise redis.TimeoutError("slow")
            return super().rpush(key, value)

    fake_redis = _MissesSome()
    monkeypatch.setattr(StreamBuffer, "_get_redis", classmethod(lambda cls: fake_redis))
    layer = InMemoryChannelLayer()
    people = {
        "user": user,
        "organization": organization,
        "workspace": workspace,
        "channel_layer": layer,
    }
    consumer, sent = _make_consumer(**people, channel_name="chan-gap-1")
    back, sent_back = _make_consumer(**people, channel_name="chan-gap-2")
    back._owns_conversation = AsyncMock(return_value=True)

    class _Agent:
        def __init__(self, *args, **kwargs):
            self.partial_content = ""
            self.partial_tool_calls = []
            self.model_used = "test-model"
            self.mode = "chat"
            self.total_input_tokens = self.total_output_tokens = 0
            self.llm_client = MagicMock(_gateway_cost=0.0)

        async def run(self, *, send_callback, **kwargs):
            for n in range(1, 11):
                await send_callback(
                    {
                        "type": "text_delta",
                        "data": {"message_id": "msg-1", "delta": f"piece-{n}."},
                    }
                )
            return {
                "id": "msg-1",
                "content": "all",
                "mode": "chat",
                "model_used": "test-model",
                "input_tokens": 1,
                "output_tokens": 1,
            }

    with (
        patch("ee.falcon_ai.consumers.AgentLoop", _Agent),
        patch(
            "ee.falcon_ai.consumers.check_usage",
            return_value=MagicMock(allowed=True),
        ),
        patch.object(
            consumer,
            "_get_conversation_and_history",
            AsyncMock(return_value=(conversation, [])),
        ),
    ):
        await asyncio.wait_for(
            consumer._run_agent(str(conversation.id), "hi", "chat"), timeout=5
        )

    def shown(events, last=0):
        """What the page shows (useFalconSocket.js): only numbers above the last."""
        for event in events:
            if event.get("seq", 0) > last:
                last = event["seq"]
                yield event

    pieces = [e for e in shown(sent) if e["type"] == "text_delta"]
    assert [e["data"]["delta"] for e in pieces] == [f"piece-{n}." for n in range(1, 11)]
    assert "done" in [e["type"] for e in shown(sent)]

    await back._handle_reconnect(
        {"conversation_id": str(conversation.id), "last_seq": pieces[6]["seq"]}
    )
    replayed = [e["data"]["delta"] for e in sent_back if e["type"] == "text_delta"]
    assert replayed == ["piece-8.", "piece-9.", "piece-10."]
