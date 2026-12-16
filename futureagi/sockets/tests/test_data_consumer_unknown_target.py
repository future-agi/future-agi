"""DataConsumer subscribe denial for unknown targets and the missing-org membership warning."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from sockets.consumer import DataConsumer
from sockets.targets import relay_group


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
