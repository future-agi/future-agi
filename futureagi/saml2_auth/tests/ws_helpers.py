"""ASGI websocket helpers that retain the production JWT middleware path."""

from __future__ import annotations

import sys
import types
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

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

    vars(daphne_testing)["DaphneProcess"] = DaphneProcess
    sys.modules["daphne"] = daphne
    sys.modules["daphne.testing"] = daphne_testing
    from channels.testing import WebsocketCommunicator


def _load_asgi_application() -> Any:
    """Import ``tfc.asgi.application`` without turning on process-global OTel.

    ``tfc/asgi.py`` runs ``init_telemetry`` and ``instrument_for_django()``
    at import time when OTel is enabled, which inserts OpenTelemetry's
    ``SqlCommenter`` middleware (appending raw ``str`` SQL entries to
    ``connection.queries_log`` on debug cursors) and instruments psycopg and
    HTTP clients for the remainder of the pytest worker. Stub
    ``init_telemetry`` during the import, matching the other ASGI tests.
    """
    if "tfc.asgi" in sys.modules:
        return sys.modules["tfc.asgi"].application
    with patch("tfc.telemetry.init_telemetry", return_value=None):
        from tfc.asgi import application

        return application


async def connect_socket(token: str) -> WebsocketCommunicator:
    """Connect to the real ``/ws/connect/`` route through ``tfc.asgi.application``."""

    application = _load_asgi_application()
    communicator = WebsocketCommunicator(
        application,
        "/ws/connect/",
        subprotocols=["fi.auth.v1", f"bearer.{quote(token, safe='')}"],
    )
    connected, detail = await communicator.connect()
    assert connected, f"connect websocket was rejected: {detail!r}"
    return communicator


graph_socket = connect_socket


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

    nothing: bool = await communicator.receive_nothing(timeout=timeout)
    return nothing
