"""An unknown bare-UUID subscribe is refused and keeps the current stream."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from sockets.consumer import DataConsumer
from sockets.targets import relay_group

pytestmark = pytest.mark.asyncio


class _RecordingLayer:
    def __init__(self):
        self.added = []
        self.discarded = []

    async def group_add(self, group, channel):
        self.added.append(group)

    async def group_discard(self, group, channel):
        self.discarded.append(group)


async def test_unknown_uuid_subscribe_is_denied_and_keeps_current_subscription(
    monkeypatch,
):
    consumer = DataConsumer()
    consumer.scope = {}
    consumer.user = SimpleNamespace(id=uuid4())
    consumer.organization_id = str(uuid4())
    consumer.channel_name = "chan-unknown-uuid"
    consumer.channel_layer = _RecordingLayer()
    consumer.send_json = AsyncMock()

    known_template = uuid4()
    unknown_uuid = uuid4()

    async def fake_access(_user_id, _org_id, target):
        return True if target == known_template else None

    monkeypatch.setattr("sockets.consumer.template_workspace_access", fake_access)

    await consumer.receive_json({"type": "subscribe", "uuid": str(known_template)})
    original_group = consumer.current_subscription
    assert original_group == relay_group(consumer.organization_id, str(known_template))
    assert consumer.send_json.await_args.args[0]["type"] == "subscription_confirmed"
    consumer.send_json.reset_mock()
    consumer.channel_layer.added.clear()

    await consumer.receive_json({"type": "subscribe", "uuid": str(unknown_uuid)})

    assert consumer.send_json.await_args.args[0] == {
        "type": "subscription_denied",
        "uuid": str(unknown_uuid),
        "reason": "unknown_target",
        "message": "Subscription unavailable",
    }
    assert consumer.current_subscription == original_group
    assert consumer._membership.template_id == known_template
    assert consumer.channel_layer.added == []
    assert consumer.channel_layer.discarded == []


async def test_prefixed_job_target_still_subscribes_without_template_lookup(
    monkeypatch,
):
    consumer = DataConsumer()
    consumer.scope = {}
    consumer.user = SimpleNamespace(id=uuid4())
    consumer.organization_id = str(uuid4())
    consumer.channel_name = "chan-job-target"
    consumer.channel_layer = _RecordingLayer()
    consumer.send_json = AsyncMock()
    access = AsyncMock(return_value=None)
    monkeypatch.setattr("sockets.consumer.template_workspace_access", access)

    target = f"generate_{uuid4()}"
    await consumer.receive_json({"type": "subscribe", "uuid": target})

    access.assert_not_awaited()
    assert consumer.send_json.await_args.args[0]["type"] == "subscription_confirmed"
    assert consumer.current_subscription == relay_group(
        consumer.organization_id, target
    )


async def test_ensure_member_warns_once_when_organization_id_missing(monkeypatch):
    consumer = DataConsumer()
    consumer.user = SimpleNamespace(id=uuid4())
    consumer.organization_id = None

    warn_mock = MagicMock()
    monkeypatch.setattr("sockets.membership.logger.warning", warn_mock)

    assert await consumer._membership.ensure_member() is False
    assert await consumer._membership.ensure_member() is False
    warn_mock.assert_called_once()
    assert warn_mock.call_args.args[0] == "socket_membership_missing_organization"
