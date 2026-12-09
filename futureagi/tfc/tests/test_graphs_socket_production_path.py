"""The graphs socket cannot be opened in this release.

``ws/graphs/`` takes a ``projectId`` (and evaluation ids) from each frame; a
frame naming a project of another organization must get the answer a frame
naming an unknown id gets, before any query runs. The route is not enabled in
this release, so those frame checks are not proven here: no socket ticket can
be minted for it, and a socket that connects without one, or with the bearer
in ``?token=``, is closed with 4003 by the middleware before the consumer runs.
Callers sign in through ``/accounts/token/`` and connect through
``tfc.asgi.application``, as the browser does. The graph consumer checks need
their own proof when the route is enabled.
"""

import ipaddress
import itertools
import uuid
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.views.handoff_exchange import HANDOFF_REFUSED_BODY
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.tests.production_path import (
    PASSWORD,
    make_tenant,
    use_production_request_settings,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

_ADDRESSES = itertools.count(1)
GRAPH_PATH = "/ws/graphs/"
DATA_PATH = "/ws/connect/"
# The web app's origin, the only one that may mint a socket ticket (synthetic).
APP_ORIGIN = "https://app.graphs-socket.test"


def _address():
    return str(ipaddress.ip_address("198.19.128.0") + next(_ADDRESSES))


def _token(email):
    client = APIClient(enforce_csrf_checks=True, REMOTE_ADDR=_address())
    login = client.post(
        "/accounts/token/", {"email": email, "password": PASSWORD}, format="json"
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    return login.json()["access"]


def _member_of(*tenants):
    """An account with an active membership in each tenant's organization
    (and its default workspace); its organization field names the first."""
    clear_workspace_context()
    user = User.objects.create_user(
        email=f"member-of-{len(tenants)}-{uuid.uuid4().hex[:8]}@example.com",
        password=PASSWORD,
        name="Member of several organizations",
        organization=tenants[0].organization,
        organization_role="Member",
    )
    for tenant in tenants:
        membership = OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=tenant.organization,
            role="Member",
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=tenant.workspace,
            role="Workspace Member",
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
            organization_membership=membership,
        )
    clear_workspace_context()
    return user


@pytest.fixture
def graphs(transactional_db, settings, monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    use_production_request_settings(settings)
    a = make_tenant("A")
    b = make_tenant("B")
    yield SimpleNamespace(
        b_token=_token(b.user.email),
        ab_token=_token(_member_of(a, b).email),
    )
    clear_workspace_context()


def _mint(token, path):
    """The answer to a socket ticket request for ``path``, made as the web app
    makes one before it connects."""
    client = APIClient(enforce_csrf_checks=True, REMOTE_ADDR=_address())
    with override_settings(APP_BASE_URL=APP_ORIGIN):
        response = client.post(
            reverse("handoff-ws-ticket"),
            {"path": path, "query": {}},
            format="json",
            HTTP_ORIGIN=APP_ORIGIN,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
    clear_workspace_context()
    return response


def _graph_consumer_calls(monkeypatch):
    """The paths the graph consumer is called for while the test runs."""
    from tracer.socket import GraphDataConsumer

    calls = []
    original = GraphDataConsumer.__call__

    async def recording_call(self, scope, receive, send):
        calls.append(scope.get("path"))
        return await original(self, scope, receive, send)

    monkeypatch.setattr(GraphDataConsumer, "__call__", recording_call)
    return calls


async def _close_code_at_connect(path):
    """The close code a socket to ``path`` gets at connect, or None if it
    stays open.

    A refusal may arrive as a close in place of the accept, or as an accept
    followed by a close; both are read as the close code."""
    from saml2_auth.tests.ws_helpers import WebsocketCommunicator, receive_close_code
    from tfc.asgi import application

    communicator = WebsocketCommunicator(application, path)
    try:
        connected, detail = await communicator.connect(timeout=5)
        if not connected:
            return detail
        return await receive_close_code(communicator, timeout=5)
    finally:
        await communicator.disconnect()


@pytest.mark.parametrize("caller", ["b_token", "ab_token"])
def test_graphs_socket_ticket_is_refused_while_the_data_socket_mints(graphs, caller):
    """A member of one organization, and a member of two, each mint a
    ``/ws/connect/`` ticket, and each gets the categorical refusal, with no
    ticket, for ``/ws/graphs/``."""
    token = getattr(graphs, caller)
    # Control: the same session, origin and header mint a data socket ticket,
    # so the refusal below is about the path alone.
    control = _mint(token, DATA_PATH)
    assert control.status_code == status.HTTP_200_OK, control.content
    assert control.json()["ticket"]

    refused = _mint(token, GRAPH_PATH)

    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert refused.json() == HANDOFF_REFUSED_BODY
    assert "ticket" not in refused.json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller", [None, "b_token", "ab_token"], ids=["no-ticket", "b-token", "ab-token"]
)
async def test_graphs_socket_closes_4003_before_the_consumer_runs(
    graphs, monkeypatch, caller
):
    """Without a ticket, or with a live bearer in ``?token=`` as the socket
    was once opened, the middleware closes ``/ws/graphs/`` with 4003 and the
    graph consumer is never called."""
    calls = _graph_consumer_calls(monkeypatch)
    query = (
        "" if caller is None else f"?token={quote(getattr(graphs, caller), safe='')}"
    )

    close_code = await _close_code_at_connect(f"{GRAPH_PATH}{query}")

    assert close_code == 4003
    assert calls == []
