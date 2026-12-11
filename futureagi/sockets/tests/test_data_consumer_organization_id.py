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
        patch.object(
            consumer._guard, "ensure_live", new=AsyncMock(return_value=True)
        ),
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
