"""A gateway that breaks the connection in the middle of its answer.

A broken connection does not say whether the gateway did the work. A call that
is safe to repeat reports it as GatewayClientError, like a timeout. A call that
does something new each time keeps the transport error, because its callers read
GatewayClientError as "nothing was made".
"""

import hashlib
import json
import socket
import struct
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch

import httpx
import pytest
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

from accounts.models.service_grant import BatchCancellationIntent, ServiceGrant
from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge, batch_cancellations, key_notices
from agentcc.services.gateway_client import GatewayClient, GatewayClientError


class BreakingGateway(ThreadingHTTPServer):
    """``breaks`` is how the next answers end: "closed" part way through the
    body, "reset" by the peer, or None for a whole answer. A request in
    ``whole`` always gets the whole answer given there, a status and a body."""

    breaks: str | None = "closed"

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[tuple[str, str]] = []
        self.whole: dict[tuple[str, str], tuple[int, dict]] = {}

    @property
    def client(self) -> GatewayClient:
        return GatewayClient(f"http://127.0.0.1:{self.server_port}", "admin-token")


class _Handler(BaseHTTPRequestHandler):
    server: BreakingGateway

    def log_message(self, *args):
        pass

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        request = (self.command, self.path.partition("?")[0])
        self.server.requests.append(request)
        whole = self.server.whole.get(request)
        status, answer = whole or (200, {"status": "revoked"})
        body = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if whole or self.server.breaks is None:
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
@pytest.mark.parametrize(
    ("call", "path"),
    [
        (lambda client: client.create_key(name="new key"), "/-/keys"),
        (lambda client: client.submit_batch([{"model": "m"}]), "/-/batches"),
        (lambda client: client.mcp_test_tool("tool"), "/-/mcp/test"),
        (lambda client: client.mcp_call_tool(org_id="o", name="t"), "/-/mcp/test"),
        (
            lambda client: client.test_alert_channel("o", "ops"),
            "/-/orgs/o/alerting/channels/test",
        ),
    ],
    ids=["create key", "submit batch", "test tool", "call tool", "test alert channel"],
)
def test_a_broken_answer_to_a_call_that_makes_something_is_not_nothing_made(
    gateway, call, path, breaks
):
    gateway.breaks = breaks

    with pytest.raises(httpx.TransportError):
        call(gateway.client)

    assert gateway.requests == [("POST", path)]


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


@pytest.mark.django_db
@pytest.mark.parametrize("breaks", ["closed", "reset"])
def test_a_rotation_returns_the_new_secret_when_the_revoke_of_the_old_key_breaks(
    auth_client, organization, workspace, user, gateway, breaks
):
    source = AgentccAPIKey.objects.create(
        gateway_key_id="gw-old",
        organization=organization,
        workspace=workspace,
        user=user,
        name="old",
        key_hash="b" * 64,
    )
    gateway.breaks = breaks

    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=gateway.client
    ):
        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "new",
                "rotates_key_id": str(source.pk),
                "revoke_rotated_key": True,
            },
            format="json",
        )

    assert gateway.requests == [("POST", "/-/keys/sync")]
    # The secret is only ever returned here.
    assert response.status_code == 201, response.json()
    result = response.json()["result"]
    assert result["id"] == str(source.pk)
    assert result["key"].startswith("sk-agentcc-")
    assert result["rotation"]["gateway_revocation_confirmed"] is False
    assert "gateway could not be reached" in result["rotation"]["warning"]
    source.refresh_from_db()
    assert source.status == AgentccAPIKey.ACTIVE
    assert source.key_hash == hashlib.sha256(result["key"].encode()).hexdigest()
    assert source.previous_key_hash == ""


@pytest.mark.django_db
@pytest.mark.parametrize("breaks", ["closed", "reset"])
def test_a_broken_key_import_after_a_404_is_an_unconfirmed_notice(
    organization, workspace, gateway, breaks
):
    key = AgentccAPIKey.objects.create(
        gateway_key_id="gw-lost",
        organization=organization,
        workspace=workspace,
        name="lost",
        key_hash="c" * 64,
    )
    gateway.breaks = breaks
    gateway.whole[("PUT", "/-/keys/gw-lost")] = (404, {"error": "not found"})

    with patch(
        "agentcc.services.auth_bridge.get_gateway_client", return_value=gateway.client
    ):
        assert not auth_bridge.notify_gateway_key_change(
            key_pk=key.pk, gateway_key_id=key.gateway_key_id
        )

    assert gateway.requests == [("PUT", "/-/keys/gw-lost"), ("POST", "/-/keys/sync")]


@pytest.mark.django_db
@pytest.mark.parametrize("breaks", ["closed", "reset"])
def test_a_broken_batch_cancel_is_read_back_and_the_run_goes_on(
    organization, gateway, breaks
):
    now = int(time.time())
    for batch in ("batch-1", "batch-2"):
        grant = ServiceGrant.objects.create(
            jti=f"broken-{batch}",
            kind="batch",
            kid="k1",
            aud="fa-gateway",
            org=organization.pk,
            via="grant",
            sub=f"batch:{batch}",
            scope="batch",
            iat=now,
            exp=now + 60,
        )
        BatchCancellationIntent.objects.create(
            grant=grant,
            gateway_batch_id=batch,
            organization_id=organization.pk,
            next_attempt_at=timezone.now(),
        )
        gateway.whole[("GET", f"/-/batches/{batch}")] = (200, {"status": "cancelled"})
    gateway.breaks = breaks

    assert batch_cancellations.retry_cancellations(gateway.client) == 2

    assert sorted(gateway.requests) == [
        ("GET", "/-/batches/batch-1"),
        ("GET", "/-/batches/batch-2"),
        ("POST", "/-/batches/batch-1/cancel"),
        ("POST", "/-/batches/batch-2/cancel"),
    ]
    assert not BatchCancellationIntent.objects.filter(confirmed_at=None).exists()
