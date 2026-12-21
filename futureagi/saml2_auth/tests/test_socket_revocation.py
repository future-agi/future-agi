"""Open SAML sockets close as soon as their credential is refused.

Sockets go through the production JWT middleware and URL router with real SAML
credentials, offered in the subprotocol as the browser does. IdP changes go
through the real HTTP views. Pushes reuse a recent credential check for the
whole of each test and no client frame follows the change, so only the
change's notice can close a socket.
"""

from __future__ import annotations

import asyncio
import io
from unittest.mock import patch
from urllib.parse import quote

import pytest
from asgiref.sync import sync_to_async
from channels.routing import URLRouter
from django.core.management import call_command
from django.urls import re_path

from saml2_auth.tests.conftest import seat
from sockets.tests.test_membership_revalidation import (  # noqa: F401 - fixture
    APPLICATION,
    WebsocketCommunicator,
    closed,
    frames,
    outputs,
    process_channel_layer,
)
from tfc.middleware.jwt_auth import AUTH_PROTOCOL, JWTAuthMiddleware
from tfc.tests.sign_in import sign_in

pytestmark = pytest.mark.django_db(transaction=True)

# A refused SAML credential; clients do not reconnect after it.
SAML_CLOSE_CODE = 4001


@pytest.fixture(autouse=True)
def pushes_reuse_the_saml_check(settings):
    settings.SAML_SOCKET_REVALIDATE_SECONDS = 3600


def offer(token: str) -> list[str]:
    return [AUTH_PROTOCOL, "bearer." + quote(token, safe="")]


async def open_saml_socket(application, path: str, token: str):
    socket = WebsocketCommunicator(application, path, subprotocols=offer(token))
    assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
    await socket.send_json_to({"type": "ping"})
    assert await socket.receive_json_from(timeout=10) == {"type": "pong"}
    return socket


def change_idp(saml_tenants, idp, change: str) -> None:
    """Edit or delete the IdP as the organization's Owner does."""

    client = sign_in(saml_tenants.a1, organization=saml_tenants.org_a)
    if change == "delete":
        response = client.delete(f"/saml2_auth/idp-uploads/{idp.id}/")
    else:
        # Turning the IdP off is an edit that moves its security generation.
        response = client.put(
            f"/saml2_auth/idp-uploads/{idp.id}/",
            {"identity_type": str(idp.identity_type), "is_enabled": "false"},
            format="multipart",
        )
    assert response.status_code == 200, response.content


def revoke_saml_tokens() -> None:
    call_command("revoke_saml_tokens", stdout=io.StringIO())


@pytest.fixture
def member_saml_token(saml_tenants, idp_a, make_saml_token):
    """A SAML credential, issued through ``idp_a``, of a seated member."""

    seat(saml_tenants.a2, saml_tenants.workspace_a)
    _row, token = make_saml_token(saml_tenants.a2, saml_tenants.org_a, idp_a)
    return token


@pytest.mark.parametrize("change", ["edit", "delete", "command"])
def test_refused_saml_credential_closes_the_open_socket_at_once(
    saml_tenants, idp_a, member_saml_token, change
):
    path = f"/ws/connect/?organization_id={saml_tenants.org_a.pk}"

    async def run():
        socket = await open_saml_socket(APPLICATION, path, member_saml_token)
        try:
            if change == "command":
                await sync_to_async(revoke_saml_tokens)()
            else:
                await sync_to_async(change_idp)(saml_tenants, idp_a, change)
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [SAML_CLOSE_CODE])
        finally:
            await socket.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["edit", "delete", "command"])
def test_refused_saml_credential_closes_the_falcon_socket_and_stops_its_run(
    saml_tenants, idp_a, member_saml_token, change
):
    consumers = pytest.importorskip("ee.falcon_ai.consumers")
    falcon = JWTAuthMiddleware(
        URLRouter([re_path(r"ws/falcon-ai/$", consumers.FalconAIConsumer.as_asgi())])
    )
    path = f"/ws/falcon-ai/?workspace_id={saml_tenants.workspace_a.pk}"
    runs = []

    async def start_run(self, content):
        # Stands in for the agent loop: a run that lasts until it is stopped.
        runs.append(self._start_agent_run(asyncio.Event().wait()))

    async def run():
        socket = await open_saml_socket(falcon, path, member_saml_token)
        try:
            await socket.send_json_to({"type": "chat", "message": "synthetic"})
            for _ in range(100):
                if runs:
                    break
                await asyncio.sleep(0.02)
            assert runs, "agent run did not start"

            if change == "command":
                await sync_to_async(revoke_saml_tokens)()
            else:
                await sync_to_async(change_idp)(saml_tenants, idp_a, change)
            events = await outputs(socket)
            assert (frames(events), closed(events)) == ([], [SAML_CLOSE_CODE])
            for _ in range(100):
                if runs[0].done():
                    break
                await asyncio.sleep(0.02)
            assert runs[0].cancelled()
        finally:
            for task in runs:
                task.cancel()
            await socket.disconnect()

    with (
        patch("ee.falcon_ai.consumers.check_ee_feature"),
        patch.object(consumers.FalconAIConsumer, "_handle_chat", start_run),
    ):
        asyncio.run(run())


@pytest.mark.parametrize(
    "route_template",
    [
        "/ws/prompt-stream/?workspace_id={workspace_id}",
        "/ws/simulation-updates/?scope=epochs&workspace_id={workspace_id}",
    ],
    ids=["prompt-stream", "simulation-updates"],
)
def test_refused_saml_credential_closes_other_socket_routes(
    saml_tenants, idp_a, member_saml_token, route_template
):
    path = route_template.format(workspace_id=saml_tenants.workspace_a.pk)

    async def run():
        socket = WebsocketCommunicator(
            APPLICATION, path, subprotocols=offer(member_saml_token)
        )
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        try:
            await sync_to_async(change_idp)(saml_tenants, idp_a, "edit")
            events = await outputs(socket, settle=0.5)
            assert (frames(events), closed(events)) == ([], [SAML_CLOSE_CODE])
        finally:
            await socket.disconnect()

    asyncio.run(run())
