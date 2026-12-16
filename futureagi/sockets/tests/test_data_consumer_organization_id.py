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


@pytest.fixture
def asgi_ticket_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


def _create_ticket_socket_user(query_org: bool):
    from django.utils import timezone

    from accounts.models.auth_token import AuthToken, AuthTokenType
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from accounts.services.handoff_exchange import KIND_WS, issue
    from tfc.constants.levels import Level
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )

    suffix = uuid4().hex[:8]
    org = Organization.objects.create(name=f"Synthetic socket org {suffix}")
    set_workspace_context(organization=org)
    try:
        user = User.objects.create_user(
            email=f"ws-ticket-{suffix}@example.invalid",
            password="Synthetic-ticket-socket-password",
            name="Synthetic Ticket User",
            organization=org,
            organization_role="Owner",
        )
        workspace = Workspace.no_workspace_objects.create(
            name="Synthetic Default Workspace",
            organization=org,
            created_by=user,
            is_active=True,
            is_default=True,
        )
        membership = OrganizationMembership.no_workspace_objects.create(
            user=user, organization=org, role="Owner", level=Level.OWNER, is_active=True
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=workspace,
            organization_membership=membership,
            role="Workspace Admin",
            is_active=True,
        )
        token = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )
        query = {"organization_id": str(org.id)} if query_org else {}
        ticket = issue(
            KIND_WS,
            {
                "user_id": str(user.id),
                "session_id": str(token.id),
                "path": "/ws/connect/",
                "query": query,
            },
        )
        return org, ticket
    finally:
        clear_workspace_context()


async def _exercise_ticket_socket(org_id, ticket: str) -> None:
    from channels.layers import get_channel_layer
    from channels.routing import URLRouter

    from saml2_auth.tests.ws_helpers import WebsocketCommunicator
    from sockets.routing import websocket_urlpatterns
    from tfc.middleware.jwt_auth import JWTAuthMiddleware

    asgi_app = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))
    comm = WebsocketCommunicator(asgi_app, f"/ws/connect/?ticket={ticket}")
    connected, _ = await comm.connect(timeout=10)
    assert connected

    try:
        await comm.send_json_to({"type": "ping"})
        assert await comm.receive_json_from(timeout=5) == {"type": "pong"}

        job_target = f"generate_{uuid4()}"
        await comm.send_json_to({"type": "subscribe", "uuid": job_target})
        sub_confirmed = await comm.receive_json_from(timeout=5)
        assert sub_confirmed["type"] == "subscription_confirmed"
        assert sub_confirmed["uuid"] == job_target
        assert sub_confirmed["current_subscription"] == relay_group(org_id, job_target)

        layer = get_channel_layer()
        org_group, org_event = relay_delivery(org_id, {"event": "org_ping"})
        await layer.group_send(org_group, org_event)
        assert await comm.receive_json_from(timeout=5) == {"event": "org_ping"}

        sub_group, sub_event = relay_delivery(
            org_id, {"event": "job_progress", "step": 1}, subscription=job_target
        )
        await layer.group_send(sub_group, sub_event)
        assert await comm.receive_json_from(timeout=5) == {
            "event": "job_progress",
            "step": 1,
        }

        other_org_id = uuid4()
        other_group, other_event = relay_delivery(other_org_id, {"event": "wrong_org"})
        await layer.group_send(other_group, other_event)

        other_sub_group, other_sub_event = relay_delivery(
            other_org_id,
            {"event": "wrong_org_same_target"},
            subscription=job_target,
        )
        await layer.group_send(other_sub_group, other_sub_event)

        _, cross_org_own_room_event = relay_delivery(
            other_org_id, {"event": "wrong_org_in_own_room"}
        )
        await layer.group_send(org_group, cross_org_own_room_event)

        _, sentinel_event = relay_delivery(org_id, {"event": "own_org_sentinel"})
        await layer.group_send(org_group, sentinel_event)
        assert await comm.receive_json_from(timeout=5) == {"event": "own_org_sentinel"}
    finally:
        await comm.disconnect()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "query_org", [True, False], ids=["explicit_org", "empty_query"]
)
def test_asgi_ticket_connect_answers_frames_and_delivers_relay_pushes(
    asgi_ticket_channel_layer, query_org
):
    import asyncio

    org, ticket = _create_ticket_socket_user(query_org=query_org)
    asyncio.run(_exercise_ticket_socket(org.id, ticket))
