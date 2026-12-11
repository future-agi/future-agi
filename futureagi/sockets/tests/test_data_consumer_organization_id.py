"""Regression tests for OME-1828: DataConsumer must bind ``self.organization_id``.

Previously ``DataConsumer`` initialized and assigned ``self._organization_id``
while ``MembershipSocketGuard.ensure_member()``, ``handle_subscribe``,
``send_data``, ``membership_changed`` and ``_uuid_group_name`` all read
``self.organization_id``, causing every inbound frame and pushed event to be
silently dropped.
"""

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
        patch.object(
            consumer._guard, "ensure_live", new=AsyncMock(return_value=True)
        ),
    ):
        await consumer.connect()

    # Attribute name and string normalization (UUID -> str) must match guards & targets.
    assert hasattr(consumer, "organization_id")
    assert not hasattr(consumer, "_organization_id")
    assert consumer.organization_id == org_str
    assert consumer.room_group_name == relay_group(org_str)
    consumer.accept.assert_awaited_once()

    # Joined per-user, organization relay group, and member group.
    joined_groups = [group for group, _ in consumer.channel_layer.added]
    assert relay_group(org_str) in joined_groups
    assert f"member_{org_str}_{consumer.user.id}" in joined_groups

    # Inbound ping frame must not be silently dropped by MembershipSocketGuard.
    await consumer.receive(text_data=json.dumps({"type": "ping"}))
    consumer.send_json.assert_awaited_with({"type": "pong"})

    # Organization-targeted pushed event from relay_delivery must be delivered.
    consumer.send_json.reset_mock()
    group, event = relay_delivery(org_uuid, {"event": "run_updated", "id": "r1"})
    assert group == consumer.room_group_name
    await consumer.send_data(event)
    consumer.send_json.assert_awaited_once_with({"event": "run_updated", "id": "r1"})


@pytest.mark.asyncio
async def test_subscribe_and_subscription_push_use_organization_id():
    org_uuid = uuid4()
    org_str = str(org_uuid)
    target_uuid = str(uuid4())
    consumer = _make_consumer()

    with (
        patch(
            "sockets.consumer.resolve_socket_organization",
            new=AsyncMock(return_value=org_uuid),
        ),
        patch.object(
            consumer._guard, "ensure_live", new=AsyncMock(return_value=True)
        ),
    ):
        await consumer.connect()

    with patch(
        "sockets.consumer.template_workspace_access",
        new=AsyncMock(return_value=True),
    ) as access_mock:
        await consumer.receive(
            text_data=json.dumps({"type": "subscribe", "uuid": target_uuid})
        )

    access_mock.assert_awaited_once()
    assert access_mock.await_args.args[1] == org_str
    expected_group = relay_group(org_str, target_uuid)
    consumer.send_json.assert_awaited_with(
        {
            "type": "subscription_confirmed",
            "uuid": target_uuid,
            "current_subscription": expected_group,
        }
    )

    consumer.send_json.reset_mock()
    group, event = relay_delivery(
        org_uuid, {"event": "stream_chunk", "n": 1}, subscription=target_uuid
    )
    assert group == expected_group
    with patch(
        "sockets.membership.template_workspace_access",
        new=AsyncMock(return_value=True),
    ) as membership_access_mock:
        await consumer.send_data(event)
    membership_access_mock.assert_awaited_once()
    assert membership_access_mock.await_args.args[1] == org_str
    consumer.send_json.assert_awaited_once_with({"event": "stream_chunk", "n": 1})


@pytest.mark.asyncio
async def test_membership_changed_matches_string_organization_id():
    org_uuid = uuid4()
    org_str = str(org_uuid)
    consumer = _make_consumer()

    with (
        patch(
            "sockets.consumer.resolve_socket_organization",
            new=AsyncMock(return_value=org_uuid),
        ),
        patch.object(
            consumer._guard, "ensure_live", new=AsyncMock(return_value=True)
        ),
    ):
        await consumer.connect()

    with patch.object(
        consumer._membership, "ensure_member", new=AsyncMock(return_value=True)
    ) as ensure_mock:
        # Unrelated org is ignored.
        await consumer.membership_changed({"organization_id": str(uuid4())})
        ensure_mock.assert_not_awaited()

        # Matching org triggers forced revalidation.
        await consumer.membership_changed({"organization_id": org_str})
        ensure_mock.assert_awaited_once_with(force=True)


@pytest.mark.asyncio
async def test_disconnect_before_group_setup_does_not_raise_attribute_error():
    consumer = _make_consumer()
    assert consumer.user_group_name is None
    assert consumer.room_group_name is None
    await consumer.disconnect(4002)
