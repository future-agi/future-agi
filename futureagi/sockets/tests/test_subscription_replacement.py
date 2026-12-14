"""Exercise replacement and replay with a single synthetic socket."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio

from sockets.consumer import MAX_PENDING_SUBSCRIPTION_FRAMES, DataConsumer
from sockets.targets import relay_group

pytestmark = pytest.mark.asyncio


class RecordingLayer:
    def __init__(self):
        self.members = set()
        self.operations = []

    async def group_add(self, group, channel):
        self.operations.append(("join", group))
        self.members.add((group, channel))

    async def group_discard(self, group, channel):
        self.operations.append(("leave", group))
        self.members.discard((group, channel))


@pytest_asyncio.fixture
async def subscribed(monkeypatch):
    socket = DataConsumer()
    socket.scope = {}
    socket.user = SimpleNamespace(id=uuid4())
    socket.organization_id = str(uuid4())
    socket.channel_name = "synthetic-channel"
    socket.channel_layer = RecordingLayer()
    socket.send_json = AsyncMock()
    access = AsyncMock(return_value=True)
    monkeypatch.setattr("sockets.consumer.template_workspace_access", access)
    old = uuid4()
    await socket.receive_json({"type": "subscribe", "uuid": str(old)})
    group = relay_group(socket.organization_id, str(old))
    assert socket.channel_layer.members == {(group, socket.channel_name)}
    assert socket.current_subscription == group
    assert socket._membership.template_id == old
    socket.send_json.reset_mock()
    socket.channel_layer.operations.clear()
    return socket, old, access


@pytest.mark.parametrize("partial", [False, True], ids=["before-add", "after-add"])
async def test_failed_join_preserves_previous_subscription(subscribed, partial):
    socket, old, _ = subscribed
    layer = socket.channel_layer
    old_group = socket.current_subscription
    join = layer.group_add

    async def failed_join(group, channel):
        if partial:
            await join(group, channel)
        raise RuntimeError("synthetic join failure")

    layer.group_add = failed_join
    await socket.receive_json({"type": "subscribe", "uuid": str(uuid4())})
    assert socket.send_json.await_args.args[0]["type"] == "error"
    assert layer.members == {(old_group, socket.channel_name)}
    assert ("leave", old_group) not in layer.operations
    assert socket.current_subscription == old_group
    assert socket._membership.template_id == old

    socket._membership.ensure_member = AsyncMock(return_value=True)
    data = {"message": "previous stream"}
    await socket.send_data(
        {"target": {"kind": "subscription", "id": str(old)}, "data": data}
    )
    socket.send_json.assert_awaited_with(data)


async def test_authorized_replacement_joins_before_leaving(subscribed):
    socket, _, _ = subscribed
    old_group = socket.current_subscription
    new = uuid4()
    new_group = relay_group(socket.organization_id, str(new))
    await socket.receive_json({"type": "subscribe", "uuid": str(new)})
    assert socket.channel_layer.operations == [
        ("join", new_group),
        ("leave", old_group),
    ]
    assert socket.channel_layer.members == {(new_group, socket.channel_name)}
    assert socket.current_subscription == new_group
    assert socket._membership.template_id == new
    assert socket.send_json.await_args.args[0]["type"] == "subscription_confirmed"


@pytest.mark.parametrize("overflow", [False, True], ids=["simple", "overflow"])
async def test_pending_unsubscribe_survives_refused_replacement(subscribed, overflow):
    socket, old, access = subscribed
    old_group = socket.current_subscription
    denied = uuid4()
    access.return_value = False
    socket._membership.ensure_member = AsyncMock(return_value=False)

    async def frame(kind, target):
        await socket.receive(text_data=json.dumps({"type": kind, "uuid": str(target)}))

    await frame("unsubscribe", old)
    await frame("subscribe", denied)
    if overflow:
        for i in range(MAX_PENDING_SUBSCRIPTION_FRAMES):
            await frame("unsubscribe", f"unused-{i}")
        assert (
            len(socket._pending_subscription_frames) <= MAX_PENDING_SUBSCRIPTION_FRAMES
        )
    socket.send_json.assert_not_awaited()
    assert socket.channel_layer.operations == []

    socket._membership.ensure_member.return_value = True
    await socket.receive(text_data=json.dumps({"type": "ping"}))
    assert socket.channel_layer.operations == [("leave", old_group)]
    assert not socket.channel_layer.members
    assert socket.current_subscription is None
    assert socket._membership.template_id is None
    access.assert_awaited_with(socket.user.id, socket.organization_id, denied)
    replies = [call.args[0] for call in socket.send_json.await_args_list]
    assert replies[:2] == [
        {
            "type": "unsubscription_confirmed",
            "uuid": str(old),
            "current_subscription": None,
        },
        {"type": "error", "message": "Subscription unavailable"},
    ]
    assert replies[-1] == {"type": "pong"}
