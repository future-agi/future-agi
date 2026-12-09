"""SAML sessions on the real socket routes, through ``tfc.asgi.application``.

``/ws/graphs/`` is not enabled in this release: no socket ticket can be minted
for it, and a socket that connects without one is closed with 4003 by the
middleware before any consumer runs. The graph consumer checks need their own
proof when the route is enabled.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from asgiref.sync import sync_to_async
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.views.handoff_exchange import HANDOFF_REFUSED_BODY
from saml2_auth.tests.ws_helpers import (
    APP_ORIGIN,
    DATA_PATH,
    GRAPH_PATH,
    WebsocketCommunicator,
    data_socket,
    mint_ticket,
    no_outbound_frame,
    receive_close_code,
)
from sockets.saml_guard import SamlSocketGuard
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.integration]


@pytest.fixture(autouse=True)
def socket_settings(settings):
    """The app origin that may mint socket tickets, and an in-process layer."""

    settings.APP_BASE_URL = APP_ORIGIN
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
    }


def _graph_consumer_calls(monkeypatch) -> list[str]:
    """The paths the graph consumer is called for while the test runs."""

    from tracer.socket import GraphDataConsumer

    calls: list[str] = []
    original = GraphDataConsumer.__call__

    async def recording_call(self, scope, receive, send):
        calls.append(scope.get("path"))
        return await original(self, scope, receive, send)

    monkeypatch.setattr(GraphDataConsumer, "__call__", recording_call)
    return calls


async def _close_code_at_connect(path: str) -> int | None:
    """The close code a socket to ``path`` gets at connect, or ``None``.

    A refusal may arrive as a close in place of the accept, or as an accept
    followed by a close; both are read as the close code.
    """

    from tfc.asgi import application

    communicator = WebsocketCommunicator(application, path)
    try:
        connected, detail = await communicator.connect(timeout=5)
        if not connected:
            return detail
        return await receive_close_code(communicator, timeout=5)
    finally:
        await communicator.disconnect()


@pytest.mark.asyncio
async def test_saml_socket_activity_refreshes_token_liveness(
    idp_a, make_saml_token, saml_tenants
):
    row, _token = await sync_to_async(make_saml_token)(
        saml_tenants.a1, saml_tenants.org_a, idp_a
    )
    old_last_used = timezone.now() - timedelta(days=2, minutes=-1)
    row.last_used_at = old_last_used
    await sync_to_async(row.save)(update_fields=["last_used_at"])
    consumer = SimpleNamespace(
        scope={
            "auth_scope": SimpleNamespace(org_id=saml_tenants.org_a.id),
            "auth_token_id": row.id,
            "user": saml_tenants.a1,
        }
    )

    await SamlSocketGuard(consumer)._validate()

    await sync_to_async(row.refresh_from_db)()
    assert row.last_used_at > old_last_used


def test_graph_route_ticket_mint_refused_for_saml_session(
    idp_a, make_saml_token, saml_tenants
):
    """A SAML session that mints a ``/ws/connect/`` ticket gets the categorical
    refusal, and no ticket, for ``/ws/graphs/``."""

    _row, token = make_saml_token(saml_tenants.ab, saml_tenants.org_a, idp_a)
    # Control: the same session, origin and header mint a ticket for the data
    # route, so the refusal below is about the path alone.
    assert mint_ticket(token, DATA_PATH)

    response = APIClient().post(
        reverse("handoff-ws-ticket"),
        {"path": GRAPH_PATH, "query": {}},
        format="json",
        HTTP_ORIGIN=APP_ORIGIN,
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    clear_workspace_context()

    assert response.status_code == 400
    assert response.json() == HANDOFF_REFUSED_BODY
    assert "ticket" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bearer_in_query", [False, True], ids=["no-ticket", "token-query"]
)
async def test_graph_route_without_ticket_closes_4003_before_consumer(
    idp_a, make_saml_token, saml_tenants, monkeypatch, bearer_in_query
):
    """Without a ticket, even with a live SAML bearer in ``?token=``, the
    middleware closes ``/ws/graphs/`` with 4003 and the consumer never runs."""

    _row, token = await sync_to_async(make_saml_token)(
        saml_tenants.ab, saml_tenants.org_a, idp_a
    )
    calls = _graph_consumer_calls(monkeypatch)
    query = f"?token={quote(token, safe='')}" if bearer_in_query else ""

    close_code = await _close_code_at_connect(f"{GRAPH_PATH}{query}")

    assert close_code == 4003
    assert calls == []


@pytest.mark.asyncio
async def test_data_consumer_answers_then_revoked_inbound_frame_closes_4001(
    idp_a, make_saml_token, saml_tenants
):
    """A ticketed SAML socket is served past the middleware until its session
    is revoked; the next inbound frame then closes it with 4001, unanswered."""

    row, token = await sync_to_async(make_saml_token)(
        saml_tenants.a1, saml_tenants.org_a, idp_a
    )
    socket = await data_socket(token)
    try:
        subscription = str(uuid.uuid4())
        await socket.send_json_to({"type": "subscribe", "uuid": subscription})
        confirmed = await socket.receive_json_from(timeout=5)

        assert confirmed["type"] == "subscription_confirmed"
        assert confirmed["uuid"] == subscription

        row.is_active = False
        await sync_to_async(row.save)(update_fields=["is_active"])
        await socket.send_json_to({"type": "ping"})
        # The close follows a database revalidation; a pong first still fails.
        close_code = await receive_close_code(socket, timeout=5)

        assert close_code == 4001
        assert await no_outbound_frame(socket)
    finally:
        await socket.disconnect()
