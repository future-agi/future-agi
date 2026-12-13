"""Tests for DataConsumer organization_id binding and relay_group routing."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from sockets.consumer import DataConsumer
from sockets.targets import relay_delivery, relay_group


class _FakeChannelLayer:
    def __init__(self):
        self.added: list[tuple[str, str]] = []
        self.discarded: list[tuple[str, str]] = []

    async def group_add(self, group: str, channel: str) -> None:
        self.added.append((group, channel))

    async def group_discard(self, group: str, channel: str) -> None:
        self.discarded.append((group, channel))


def _make_consumer(user_id=None):
    consumer = DataConsumer()
    consumer.channel_layer = _FakeChannelLayer()
    consumer.channel_name = "test-channel-1"
    consumer.scope = {
        "user": SimpleNamespace(id=user_id or uuid4(), is_authenticated=True),
        "query_string": b"",
    }
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    return consumer


def test_data_consumer_initializes_room_group_and_organization_id():
    consumer = DataConsumer()
    assert consumer.organization_id is None
    assert consumer.room_group_name is None
    assert consumer.user_group_name is None


@pytest.mark.asyncio
async def test_connect_binds_organization_id_and_answers_ping_and_push():
    org_uuid = uuid4()
    org_str = str(org_uuid)
    consumer = _make_consumer()

    with (
        patch(
            "sockets.consumer.resolve_socket_organization",
            new=AsyncMock(return_value=org_uuid),
        ),
        patch(
            "sockets.consumer.mark_socket",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "sockets.consumer.refuse_marked_socket",
            new=AsyncMock(return_value=False),
        ),
        patch.object(consumer._guard, "ensure_live", new=AsyncMock(return_value=True)),
    ):
        await consumer.connect()

    assert consumer.organization_id == org_str
    assert consumer.room_group_name == relay_group(org_str)
    consumer.accept.assert_awaited_once()

    joined_groups = [group for group, _ in consumer.channel_layer.added]
    assert relay_group(org_str) in joined_groups

    await consumer.receive(text_data=json.dumps({"type": "ping"}))
    consumer.send_json.assert_awaited_with({"type": "pong"})

    consumer.send_json.reset_mock()
    group, event = relay_delivery(org_uuid, {"event": "run_updated", "id": "r1"})
    assert group == consumer.room_group_name
    await consumer.send_data(event)
    consumer.send_json.assert_awaited_once_with({"event": "run_updated", "id": "r1"})


@pytest.mark.asyncio
async def test_unknown_uuid_subscribe_returns_subscription_denied_and_preserves_current_subscription(
    monkeypatch,
):
    from unittest.mock import AsyncMock

    consumer = DataConsumer()
    consumer.scope = {}
    consumer.user = SimpleNamespace(id=uuid4())
    consumer.organization_id = str(uuid4())
    consumer.channel_name = "chan-unknown-uuid"
    joined = []
    left = []

    async def group_add(group, channel):
        joined.append(group)

    async def group_discard(group, channel):
        left.append(group)

    consumer.channel_layer = SimpleNamespace(
        group_add=group_add, group_discard=group_discard
    )
    consumer.send_json = AsyncMock()

    valid_template = uuid4()
    unknown_uuid = uuid4()

    async def fake_access(_user_id, _org_id, target):
        if target == valid_template:
            return True
        return None

    monkeypatch.setattr("sockets.consumer.template_workspace_access", fake_access)

    await consumer.receive_json({"type": "subscribe", "uuid": str(valid_template)})
    original_group = consumer.current_subscription
    assert original_group == relay_group(consumer.organization_id, str(valid_template))
    consumer.send_json.reset_mock()

    await consumer.receive_json({"type": "subscribe", "uuid": str(unknown_uuid)})

    assert consumer.send_json.await_args.args[0] == {
        "type": "subscription_denied",
        "uuid": str(unknown_uuid),
        "reason": "unknown_target",
        "message": "Subscription unavailable",
    }
    assert consumer.current_subscription == original_group
    assert left == []


@pytest.mark.asyncio
async def test_ensure_member_logs_warning_once_when_organization_id_missing(
    monkeypatch,
):
    from unittest.mock import MagicMock

    consumer = DataConsumer()
    consumer.user = SimpleNamespace(id=uuid4())
    consumer.organization_id = None

    warn_mock = MagicMock()
    monkeypatch.setattr("sockets.membership.logger.warning", warn_mock)

    assert await consumer._membership.ensure_member() is False
    assert await consumer._membership.ensure_member() is False
    warn_mock.assert_called_once()
    assert warn_mock.call_args.args[0] == "socket_membership_missing_organization"
