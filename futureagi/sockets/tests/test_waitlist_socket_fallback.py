# ruff: noqa: F811 -- shared waitlist fixtures
"""Launch waitlist on every socket org path, including the no-``organization_id`` fallback.

Through the production ``JWTAuthMiddleware`` and router: a gated org is refused
with the existing "no organization" code whether the org comes from the query
or from the membership fallback; an ungated org, or the switch off, connects
as today.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from channels.routing import URLRouter

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.services.token_service import issue_tokens
from accounts.tests.waitlist_fixtures import (  # noqa: F401
    WAITLIST_TEST_PASSWORD,
    gated_org,
    waitlist_on,
)
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.routing import websocket_urlpatterns
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.jwt_auth import AUTH_PROTOCOL, JWTAuthMiddleware

pytestmark = pytest.mark.django_db(transaction=True)

NO_ORGANIZATION_CLOSE_CODE = 4002
APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))
# Routes whose connect resolves the org through sockets.org_scope. dev serves
# no /ws/graphs/ route (sockets.routing), so it is not listed.
ORG_ROUTES = ("/ws/connect/", "/ws/simulation-updates/")


@pytest.fixture(autouse=True)
def process_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


def _path(route: str, organization_id=None) -> str:
    params = []
    if route == "/ws/simulation-updates/":
        params.append(f"test_id={uuid4()}")
    if organization_id is not None:
        params.append(f"organization_id={organization_id}")
    return f"{route}?{'&'.join(params)}" if params else route


def _connect(path: str, user: User, subprotocols=None) -> tuple[bool, int | str]:
    if subprotocols is None:
        subprotocols = [AUTH_PROTOCOL, f"bearer.{_token(user)}"]

    async def run():
        socket = WebsocketCommunicator(APPLICATION, path, subprotocols=subprotocols)
        connected, code = await socket.connect(timeout=10)
        # A route may accept only to deliver its refusal code.
        if connected and not await socket.receive_nothing(timeout=0.3):
            frame = await socket.receive_output(timeout=1)
            if frame["type"] == "websocket.close":
                connected, code = False, frame["code"]
        await socket.disconnect()
        return connected, code

    return asyncio.run(run())


def _token(user: User) -> str:
    return issue_tokens(user)["access"]


def _legacy_gated_user() -> User:
    """An account that predates membership rows: only the legacy FK names the org."""
    organization = Organization.objects.create(
        name=f"Legacy waitlist org {uuid4().hex[:8]}", waitlist_gated=True
    )
    return User.objects.create_user(
        email=f"legacy-waitlist-{uuid4().hex[:8]}@futureagi.com",
        password=WAITLIST_TEST_PASSWORD,
        name="Legacy Waitlist Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )


@pytest.mark.parametrize("route", ORG_ROUTES)
def test_no_organization_id_gated_is_refused(gated_org, route):
    user = gated_org.user
    assert _connect(_path(route), user) == (
        False,
        NO_ORGANIZATION_CLOSE_CODE,
    )


@pytest.mark.parametrize("route", ORG_ROUTES)
def test_gated_organization_id_is_refused(gated_org, route):
    user = gated_org.user
    path = _path(route, gated_org.organization.id)
    assert _connect(path, user) == (False, NO_ORGANIZATION_CLOSE_CODE)


def test_no_organization_id_legacy_fk_gated_is_refused(waitlist_on):
    user = _legacy_gated_user()
    assert _connect(_path("/ws/connect/"), user) == (
        False,
        NO_ORGANIZATION_CLOSE_CODE,
    )


def test_subprotocol_credential_without_organization_id_gated_is_refused(gated_org):
    """The browser's handshake: credential in the subprotocol offer, no query org."""
    user = gated_org.user
    protocols = [AUTH_PROTOCOL, f"bearer.{_token(user)}"]
    assert _connect("/ws/connect/", user, subprotocols=protocols) == (
        False,
        NO_ORGANIZATION_CLOSE_CODE,
    )


@pytest.mark.parametrize("with_organization_id", [False, True])
def test_ungated_org_connects_as_today(gated_org, with_organization_id):
    organization = gated_org.organization
    Organization.objects.filter(pk=organization.pk).update(waitlist_gated=False)
    user = gated_org.user
    path = _path(
        "/ws/connect/",
        organization.id if with_organization_id else None,
    )
    assert _connect(path, user)[0] is True


@pytest.mark.parametrize("with_organization_id", [False, True])
def test_switch_off_connects_as_today(gated_org, settings, with_organization_id):
    settings.LAUNCH_WAITLIST_ENABLED = False
    user = gated_org.user
    path = _path(
        "/ws/connect/",
        gated_org.organization.id if with_organization_id else None,
    )
    assert _connect(path, user)[0] is True


def _falcon_consumer(user, query: bytes):
    consumers = pytest.importorskip("ee.falcon_ai.consumers")
    consumer = consumers.FalconAIConsumer()
    consumer.scope = {"type": "websocket", "query_string": query, "user": user}
    consumer.accept = AsyncMock()
    consumer.close = AsyncMock()
    consumer.send_json = AsyncMock()
    consumer.channel_layer = AsyncMock()
    consumer.channel_name = "synthetic-channel"
    consumer._membership = MagicMock(
        spec=consumer._membership, ensure_member=AsyncMock(return_value=True)
    )
    return consumer


@pytest.mark.parametrize(
    "query",
    [b"", f"workspace_id={uuid4()}".encode()],
    ids=["no_workspace_id", "unknown_workspace_falls_back"],
)
def test_falcon_membership_fallback_gated_is_refused(gated_org, query):
    consumer = _falcon_consumer(gated_org.user, query)
    with patch("ee.falcon_ai.consumers.check_ee_feature") as feature:
        async_to_sync(consumer.connect)()
    consumer.close.assert_called_once_with(code=NO_ORGANIZATION_CLOSE_CODE)
    consumer.channel_layer.group_add.assert_not_called()
    feature.assert_not_called()
