"""A gateway that breaks the connection in the middle of its answer.

A broken connection does not say whether the gateway did the work. A call that
is safe to repeat reports it as GatewayClientError, like a timeout. A POST may
have made something, and its callers read GatewayClientError as "nothing was
made", so there the transport error stays as it is.
"""

import json
import socket
import struct
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch

import httpx
import pytest
from django.core.cache import cache
from django.db.models import F

from agentcc.models import AgentccAPIKey
from agentcc.services import key_notices
from agentcc.services.gateway_client import GatewayClient, GatewayClientError


class BreakingGateway(ThreadingHTTPServer):
    """``breaks`` is how the next answers end: "closed" part way through the
    body, "reset" by the peer, or None for a whole answer."""

    breaks: str | None = "closed"

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[tuple[str, str]] = []

    @property
    def client(self) -> GatewayClient:
        return GatewayClient(f"http://127.0.0.1:{self.server_port}", "admin-token")


class _Handler(BaseHTTPRequestHandler):
    server: BreakingGateway

    def log_message(self, *args):
        pass

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.requests.append((self.command, self.path.partition("?")[0]))
        body = json.dumps({"status": "revoked"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.server.breaks is None:
            self.wfile.write(body)
            return
        self.wfile.write(body[:5])
        self.wfile.flush()
        if self.server.breaks == "reset":
            # Close with a reset instead of an orderly end of stream.
            self.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            self.connection.close()
        self.close_connection = True

    do_GET = do_POST = do_PUT = do_DELETE = _answer


@pytest.fixture
def gateway() -> Iterator[BreakingGateway]:
    server = BreakingGateway()
    Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("breaks", ["closed", "reset"])
@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_a_broken_answer_to_a_repeatable_call_is_a_gateway_error(
    gateway, method, breaks
):
    gateway.breaks = breaks

    with pytest.raises(GatewayClientError) as raised:
        gateway.client._request(method, "/-/keys/gw-1")

    assert raised.value.status_code is None
    assert isinstance(raised.value.__cause__, httpx.TransportError)
    assert gateway.requests == [(method, "/-/keys/gw-1")]


@pytest.mark.parametrize("breaks", ["closed", "reset"])
def test_a_broken_answer_to_a_create_is_not_reported_as_nothing_made(gateway, breaks):
    gateway.breaks = breaks

    with pytest.raises(httpx.TransportError):
        gateway.client.create_key(name="new key")

    assert gateway.requests == [("POST", "/-/keys")]


@pytest.mark.django_db
@pytest.mark.parametrize("breaks", ["closed", "reset"])
def test_a_revoke_is_kept_and_sent_again_when_the_gateway_breaks_the_connection(
    auth_client, organization, workspace, gateway, breaks
):
    cache.delete(key_notices.NOTICE_SWEEP_CURSOR_KEY)
    cache.delete(key_notices.NOTICE_SWEEP_FAILED_RUNS_KEY)
    key = AgentccAPIKey.objects.create(
        gateway_key_id="gw-broken-revoke",
        organization=organization,
        workspace=workspace,
        name="broken revoke",
        key_hash="a" * 64,
    )
    rows = AgentccAPIKey._base_manager.filter(pk=key.pk)
    rows.update(gateway_notified_version=F("sync_version"))
    gateway.breaks = breaks

    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=gateway.client
    ):
        response = auth_client.post(f"/agentcc/api-keys/{key.pk}/revoke/")

    assert response.status_code == 200, response.data
    assert "gateway could not be reached" in response.data["result"]["warning"]
    row = rows.get()
    assert row.status == AgentccAPIKey.REVOKED
    assert row.sync_version > row.gateway_notified_version

    gateway.breaks = None
    summary = key_notices.sweep(gateway.client)

    assert summary["acked"] == 1
    assert gateway.requests == [("DELETE", "/-/keys/gw-broken-revoke")] * 2
    row = rows.get()
    assert row.sync_version == row.gateway_notified_version
