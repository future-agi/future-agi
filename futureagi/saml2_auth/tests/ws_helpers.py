"""ASGI websocket helpers that retain the production JWT middleware path.

A socket is opened as the web app opens one: a one-time ticket is minted by a
JSON POST to ``handoff-ws-ticket`` with the session in the Authorization
header, then the socket connects with ``?ticket=`` through
``tfc.asgi.application``. A refused mint, or a socket the middleware or the
consumer closes at connect, fails the helper instead of handing the test a
socket whose later close codes would come from that refusal.
"""

from __future__ import annotations

import sys
import types
from typing import Any
from urllib.parse import quote

from asgiref.sync import sync_to_async

try:
    from channels.testing import WebsocketCommunicator
except ModuleNotFoundError as exc:
    if exc.name != "daphne":
        raise
    # Channels imports its optional live-server class from daphne before it
    # exposes WebsocketCommunicator.  The supplied backend venv intentionally
    # omits daphne; this tiny import shim is never used by the communicator,
    # which still drives the real ASGI application below.
    daphne = types.ModuleType("daphne")
    daphne_testing = types.ModuleType("daphne.testing")

    class DaphneProcess:  # pragma: no cover - import-only optional dependency
        pass

    daphne_testing.DaphneProcess = DaphneProcess
    sys.modules["daphne"] = daphne
    sys.modules["daphne.testing"] = daphne_testing
    from channels.testing import WebsocketCommunicator

# The web app's origin, the only one that may mint a socket ticket (synthetic).
# Tests that open sockets set ``settings.APP_BASE_URL`` to it.
APP_ORIGIN = "https://app.saml-sockets.test"
GRAPH_PATH = "/ws/graphs/"
DATA_PATH = "/ws/connect/"


def mint_ticket(token: str, path: str, query: dict[str, str] | None = None) -> str:
    """A one-time socket ticket for ``path``, minted as the web app mints one."""

    from django.urls import reverse
    from rest_framework.test import APIClient

    from tfc.middleware.workspace_context import clear_workspace_context

    response = APIClient().post(
        reverse("handoff-ws-ticket"),
        {"path": path, "query": query or {}},
        format="json",
        HTTP_ORIGIN=APP_ORIGIN,
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    clear_workspace_context()
    assert (
        response.status_code == 200
    ), f"socket ticket for {path} was refused: {response.status_code}"
    ticket = response.json()["ticket"]
    assert isinstance(ticket, str) and ticket, f"no socket ticket for {path}"
    return ticket


async def ticketed_socket(
    token: str, path: str, query: dict[str, str] | None = None
) -> WebsocketCommunicator:
    """Connect to ``path`` through ``tfc.asgi.application`` with a real ticket.

    The middleware accepts and then closes a socket it refuses, so a True
    ``connect()`` alone proves nothing: the helper also requires that no close
    is waiting once the socket is accepted.
    """

    from tfc.asgi import application

    ticket = await sync_to_async(mint_ticket)(token, path, query)
    communicator = WebsocketCommunicator(
        application, f"{path}?ticket={quote(ticket, safe='')}"
    )
    connected, detail = await communicator.connect(timeout=5)
    assert connected, f"{path} websocket was rejected: {detail!r}"
    if not await communicator.receive_nothing(timeout=0.2):
        message = await communicator.receive_output(timeout=1)
        await communicator.disconnect()
        raise AssertionError(
            f"{path} websocket closed at connect: "
            f"{message.get('type')} {message.get('code')} {message.get('reason')!r}"
        )
    return communicator


async def graph_socket(token: str) -> WebsocketCommunicator:
    """Connect to the real graph route through ``tfc.asgi.application``."""

    return await ticketed_socket(token, GRAPH_PATH)


async def data_socket(token: str) -> WebsocketCommunicator:
    """Connect to the real data route (``DataConsumer``) the web app opens."""

    return await ticketed_socket(token, DATA_PATH)


async def receive_close_code(
    communicator: WebsocketCommunicator, *, timeout: float = 2.0
) -> int | None:
    """Return a close code, or ``None`` when the socket remains open.

    Callers expect the socket to close, and the consumer reads the database
    before it closes, so the wait allows for a busy test run. A test that
    expects no frame at all uses ``no_outbound_frame``, which stays short.
    """

    try:
        message: dict[str, Any] = await communicator.receive_output(timeout=timeout)
    except TimeoutError:
        return None
    if message.get("type") == "websocket.close":
        return message.get("code")
    return None


async def no_outbound_frame(
    communicator: WebsocketCommunicator, *, timeout: float = 0.05
) -> bool:
    """Whether the real ASGI application has no message ready for the client."""

    return await communicator.receive_nothing(timeout=timeout)
