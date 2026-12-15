# ruff: noqa: F811 -- shared waitlist fixtures
"""Launch waitlist on WebSockets: each consumer's "no organization" refusal applies."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from channels.routing import URLRouter

from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from accounts.tests.waitlist_fixtures import gated_org, waitlist_on  # noqa: F401
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.org_scope import resolve_socket_organization
from sockets.routing import websocket_urlpatterns
from sockets.workspace_access import PERMISSION_DENIED, WorkspaceAccessGate
from tfc.constants.levels import Level
from tfc.middleware.jwt_auth import AUTH_PROTOCOL, JWTAuthMiddleware

pytestmark = pytest.mark.django_db(transaction=True)

NO_ORGANIZATION_CLOSE_CODE = 4002
APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))


@pytest.fixture(autouse=True)
def process_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


@pytest.fixture
def gated_workspace(gated_org):
    from accounts.models.organization_membership import OrganizationMembership

    workspace = Workspace.no_workspace_objects.create(
        name="Waitlist workspace",
        organization=gated_org.organization,
        is_default=True,
        is_active=True,
        created_by=gated_org.user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=gated_org.user,
        workspace=workspace,
        role="Workspace Owner",
        level=Level.OWNER,
        is_active=True,
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=gated_org.user, organization=gated_org.organization
        ),
    )
    return workspace


class TestResolveSocketOrganization:
    def test_gated_org_resolves_to_none(self, gated_org):
        user = gated_org.user
        assert async_to_sync(resolve_socket_organization)({}, user) is None
        scope = {
            "query_string": f"organization_id={gated_org.organization.id}".encode()
        }
        assert async_to_sync(resolve_socket_organization)(scope, user) is None

    def test_env_off_resolves_as_today(self, gated_org, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        resolved = async_to_sync(resolve_socket_organization)({}, gated_org.user)
        assert resolved == gated_org.organization.id


def test_data_socket_closes_with_no_organization_code(gated_org):
    async def run():
        token = await sync_to_async(lambda: issue_tokens(gated_org.user)["access"])()
        socket = WebsocketCommunicator(
            APPLICATION,
            f"/ws/connect/?organization_id={gated_org.organization.id}",
            subprotocols=[AUTH_PROTOCOL, f"bearer.{token}"],
        )
        connected, code = await socket.connect(timeout=10)
        await socket.disconnect()
        return connected, code

    assert asyncio.run(run()) == (False, NO_ORGANIZATION_CLOSE_CODE)


class TestPromptStreamGate:
    def test_execute_is_denied_for_a_gated_workspace(self, gated_org, gated_workspace):
        gate = WorkspaceAccessGate(user=gated_org.user, workspace_id=gated_workspace.id)
        result = async_to_sync(gate.resolve)()
        assert not result.ok
        assert result.reason == PERMISSION_DENIED
        assert result.message == "You're on the early-access list."

    def test_env_off_is_granted(self, gated_org, gated_workspace, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        gate = WorkspaceAccessGate(user=gated_org.user, workspace_id=gated_workspace.id)
        result = async_to_sync(gate.resolve)()
        assert result.ok
        assert result.org_id == gated_org.organization.id


def _falcon_consumer(user, workspace):
    consumers = pytest.importorskip("ee.falcon_ai.consumers")
    consumer = consumers.FalconAIConsumer()
    consumer.scope = {
        "type": "websocket",
        "query_string": f"workspace_id={workspace.id}".encode(),
        "user": user,
    }
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    consumer._membership = MagicMock(
        spec=consumer._membership, ensure_member=AsyncMock(return_value=True)
    )
    return consumer


class TestFalcon:
    def test_gated_org_is_refused_before_the_feature_check(
        self, gated_org, gated_workspace
    ):
        consumer = _falcon_consumer(gated_org.user, gated_workspace)
        with patch("ee.falcon_ai.consumers.check_ee_feature") as feature:
            async_to_sync(consumer.connect)()
        consumer.close.assert_called_once_with(code=NO_ORGANIZATION_CLOSE_CODE)
        consumer.channel_layer.group_add.assert_not_called()
        feature.assert_not_called()

    def test_env_off_reaches_the_feature_check(
        self, gated_org, gated_workspace, settings
    ):
        from tfc.ee_gating import FeatureUnavailable

        settings.LAUNCH_WAITLIST_ENABLED = False
        consumer = _falcon_consumer(gated_org.user, gated_workspace)
        with patch(
            "ee.falcon_ai.consumers.check_ee_feature",
            side_effect=FeatureUnavailable("falcon_ai"),
        ) as feature:
            async_to_sync(consumer.connect)()
        feature.assert_called_once()
        consumer.close.assert_called_once_with(code=4402)
