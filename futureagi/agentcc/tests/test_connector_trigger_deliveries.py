"""Tests for POST /agentcc/internal/connector-triggers/deliveries/<org>/<agent>."""

from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from django.core.cache import cache
from django.test import Client
from django.utils import timezone
from urllib3 import HTTPConnectionPool
from urllib3.exceptions import MaxRetryError, NewConnectionError

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import connector_trigger_deliveries as deliveries
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.mcp_credentials import origin_of
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CONSOLE,
    INTERNAL_SECRET,
    member,
)

pytestmark = pytest.mark.django_db

POLL_TARGETS_URL = "/agentcc/internal/mcp/connector-triggers/poll-targets/"
GMAIL_URL = "https://gmail.googleapis.com/mcp"
GMAIL_ORIGIN = origin_of(GMAIL_URL)
GMAIL_CATALOG_REF = "gmail/futureagi-rest@2.0.0"

# Cross-language HKDF+HMAC vector shared with Go connectortriggers tests.
GOLDEN_SECRET = "synthetic-connector-trigger-channel-secret-32b"
GOLDEN_KEY_HEX = "357f167725b3fd433d74e0fc2e901a93a541363d1d4581e950e9eba7e7004ef5"
GOLDEN_SIG_HEX = "22431a5aec071bd06e0995fd9a50ae58b8a867e80d7bf0e44063d166a2fd7375"
GOLDEN_BODY = (
    b'{"connectorId":"gmail-personal","data":{"id":"msg-1"},'
    b'"event":"new_email","occurredAt":"2026-12-19T20:00:00Z"}'
)


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    cache.clear()
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    settings.AGENTCC_MCP_CATALOG_ENABLED = True
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_K2_APPS_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    yield
    cache.clear()


def _signed_headers(
    *,
    secret: str = INTERNAL_SECRET,
    org_id: str,
    agent_id: str,
    subscription_id: str = "sub-1",
    delivery_id: str = "deliv-1",
    raw_body: bytes,
    timestamp: int | None = None,
) -> dict[str, str]:
    ts_str = str(int(time.time()) if timestamp is None else timestamp)
    key = deliveries.derive_delivery_signing_key(
        secret,
        org_id=org_id,
        agent_id=agent_id,
        subscription_id=subscription_id,
    )
    sig = deliveries.compute_delivery_signature(
        signing_key=key,
        timestamp=ts_str,
        subscription_id=subscription_id,
        delivery_id=delivery_id,
        raw_body=raw_body,
    )
    return {
        "HTTP_X_OMEGA_TRIGGER_VERSION": deliveries.PROTOCOL,
        "HTTP_X_OMEGA_TRIGGER_TIMESTAMP": ts_str,
        "HTTP_X_OMEGA_TRIGGER_SUBSCRIPTION": subscription_id,
        "HTTP_X_OMEGA_TRIGGER_DELIVERY": delivery_id,
        "HTTP_X_OMEGA_TRIGGER_SIGNATURE": sig,
        "HTTP_X_OMEGA_TIMESTAMP": ts_str,
        "HTTP_X_OMEGA_EVENT_ID": delivery_id,
        "HTTP_X_OMEGA_SIGNATURE": sig,
    }


def _make_org_with_gmail(
    name: str,
    *,
    server_id: str = "gmail-personal",
    mode: str = "per_user",
    enabled: bool = True,
    server_enabled: bool = True,
) -> Organization:
    org = Organization.objects.create(name=name)
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        mcp={
            "enabled": enabled,
            "servers": {
                server_id: {
                    "url": GMAIL_URL,
                    "catalog_ref": GMAIL_CATALOG_REF,
                    "enabled": server_enabled,
                    "credential": {"mode": mode},
                }
            },
        },
        is_active=True,
        deleted=False,
    )
    return org


def test_cross_language_hkdf_hmac_golden_vector():
    key = deliveries.derive_delivery_signing_key(
        GOLDEN_SECRET,
        org_id="org-vec",
        agent_id="agent-vec",
        subscription_id="sub-vec",
    )
    assert key.hex() == GOLDEN_KEY_HEX
    sig = deliveries.compute_delivery_signature(
        signing_key=key,
        timestamp="1797710400",
        subscription_id="sub-vec",
        delivery_id="deliv-vec",
        raw_body=GOLDEN_BODY,
    )
    assert sig == GOLDEN_SIG_HEX


def test_delivery_receiver_accepts_persists_signals_and_deduplicates():
    org = _make_org_with_gmail("Trigger Receiver Org")
    org_id = str(org.pk)
    agent_id = "agent-inbox"
    url = f"/agentcc/internal/connector-triggers/deliveries/{org_id}/{agent_id}"
    payload = json.dumps(
        {
            "event": "new_email",
            "connectorId": "gmail-personal",
            "occurredAt": "2026-12-19T20:00:00Z",
            "data": {"id": "msg-42", "subject": "Hello"},
        }
    ).encode("utf-8")
    headers = _signed_headers(
        org_id=org_id,
        agent_id=agent_id,
        subscription_id="sub-gmail-1",
        delivery_id="deliv-gmail-42",
        raw_body=payload,
    )

    received_signals: list[deliveries.ConnectorTriggerDelivery] = []

    def _on_delivery(sender, delivery, **_kwargs):
        received_signals.append(delivery)

    deliveries.connector_trigger_delivered.connect(_on_delivery)
    try:
        client = Client()
        resp = client.post(
            url,
            data=payload,
            content_type="application/json",
            **headers,
        )
        assert resp.status_code == 202
        assert resp["Cache-Control"] == "no-store"
        assert resp["Pragma"] == "no-cache"
        body = resp.json()
        assert body["status"] == "accepted"
        assert body["duplicate"] is False
        assert body["deliveryId"] == "deliv-gmail-42"
        assert body["subscriptionId"] == "sub-gmail-1"
        assert body["orgId"] == org_id
        assert body["agentId"] == agent_id
        assert body["runId"].startswith("trig-")

        # Persisted in delivery store and agent index.
        stored = deliveries.get_delivery(org_id, agent_id, "deliv-gmail-42")
        assert stored is not None
        assert stored["runId"] == body["runId"]
        assert stored["connectorId"] == "gmail-personal"
        assert stored["event"] == "new_email"
        assert stored["data"] == {"id": "msg-42", "subject": "Hello"}

        listed = deliveries.list_agent_deliveries(org_id, agent_id)
        assert len(listed) == 1
        assert listed[0]["runId"] == body["runId"]
        assert len(received_signals) == 1
        assert received_signals[0].run_id == body["runId"]

        # Duplicate replay returns identical runId without re-firing signal.
        replay = client.post(
            url,
            data=payload,
            content_type="application/json",
            **headers,
        )
        assert replay.status_code == 202
        replay_body = replay.json()
        assert replay_body["runId"] == body["runId"]
        assert replay_body["duplicate"] is True
        assert len(received_signals) == 1
    finally:
        deliveries.connector_trigger_delivered.disconnect(_on_delivery)


def test_delivery_receiver_security_auth_and_tenancy_boundaries(monkeypatch):
    org = _make_org_with_gmail("Security Boundary Org")
    org_id = str(org.pk)
    agent_id = "agent-sec"
    url = f"/agentcc/internal/connector-triggers/deliveries/{org_id}/{agent_id}"
    payload = json.dumps(
        {
            "event": "new_email",
            "connectorId": "gmail-personal",
            "occurredAt": "2026-12-19T20:00:00Z",
            "data": {"id": "msg-sec"},
        }
    ).encode("utf-8")
    headers = _signed_headers(
        org_id=org_id,
        agent_id=agent_id,
        subscription_id="sub-sec",
        delivery_id="deliv-sec",
        raw_body=payload,
    )
    client = Client()

    # Non-POST rejected -> 405
    assert client.get(url).status_code == 405

    # Missing/unconfigured secret -> 401
    monkeypatch.delenv(connect.INTERNAL_SECRET_ENV, raising=False)
    resp = client.post(url, data=payload, content_type="application/json", **headers)
    assert resp.status_code == 401
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)

    # Admin token reused as internal secret -> 401
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, ADMIN_TOKEN)
    admin_headers = _signed_headers(
        secret=ADMIN_TOKEN,
        org_id=org_id,
        agent_id=agent_id,
        subscription_id="sub-sec",
        delivery_id="deliv-sec",
        raw_body=payload,
    )
    resp = client.post(
        url, data=payload, content_type="application/json", **admin_headers
    )
    assert resp.status_code == 401
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)

    # Bad signature -> 401
    bad_sig_headers = {
        **headers,
        "HTTP_X_OMEGA_TRIGGER_SIGNATURE": "0" * 64,
        "HTTP_X_OMEGA_SIGNATURE": "0" * 64,
    }
    resp = client.post(
        url, data=payload, content_type="application/json", **bad_sig_headers
    )
    assert resp.status_code == 401

    # Tampered body with original signature -> 401
    tampered = payload.replace(b"msg-sec", b"msg-evil")
    resp = client.post(url, data=tampered, content_type="application/json", **headers)
    assert resp.status_code == 401

    # Cross-agent signature reuse -> 401
    other_agent_url = (
        f"/agentcc/internal/connector-triggers/deliveries/{org_id}/agent-other"
    )
    resp = client.post(
        other_agent_url, data=payload, content_type="application/json", **headers
    )
    assert resp.status_code == 401

    # Stale timestamp (>300s old) -> 401
    stale_headers = _signed_headers(
        org_id=org_id,
        agent_id=agent_id,
        subscription_id="sub-sec",
        delivery_id="deliv-stale",
        raw_body=payload,
        timestamp=int(time.time()) - 600,
    )
    resp = client.post(
        url, data=payload, content_type="application/json", **stale_headers
    )
    assert resp.status_code == 401

    # Mismatched compat header -> 400
    mismatch_headers = {**headers, "HTTP_X_OMEGA_EVENT_ID": "different-id"}
    resp = client.post(
        url, data=payload, content_type="application/json", **mismatch_headers
    )
    assert resp.status_code == 400

    # Oversized body -> 413
    oversized = b"{" + b"a" * (deliveries.MAX_BODY_BYTES + 16) + b"}"
    resp = client.post(url, data=oversized, content_type="application/json", **headers)
    assert resp.status_code == 413

    # Unknown org (valid signature for unknown org) -> 404
    unknown_org = "00000000-0000-0000-0000-000000000099"
    unknown_url = (
        f"/agentcc/internal/connector-triggers/deliveries/{unknown_org}/{agent_id}"
    )
    unknown_headers = _signed_headers(
        org_id=unknown_org,
        agent_id=agent_id,
        subscription_id="sub-sec",
        delivery_id="deliv-unknown-org",
        raw_body=payload,
    )
    resp = client.post(
        unknown_url, data=payload, content_type="application/json", **unknown_headers
    )
    assert resp.status_code == 404

    # Disabled connector -> 404
    disabled_org = _make_org_with_gmail("Disabled Server Org", server_enabled=False)
    disabled_url = (
        f"/agentcc/internal/connector-triggers/deliveries/{disabled_org.pk}/{agent_id}"
    )
    disabled_headers = _signed_headers(
        org_id=str(disabled_org.pk),
        agent_id=agent_id,
        subscription_id="sub-sec",
        delivery_id="deliv-disabled",
        raw_body=payload,
    )
    resp = client.post(
        disabled_url, data=payload, content_type="application/json", **disabled_headers
    )
    assert resp.status_code == 404

    # Hidden server (K2 flag off) -> 404
    monkeypatch.setenv("AGENTCC_MCP_K2_APPS_ENABLED", "false")
    resp = client.post(url, data=payload, content_type="application/json", **headers)
    assert resp.status_code == 404


def _start_mock_omega_ee(status_sequence: list[int], run_id: str = "run-ee-9001"):
    captured: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8")) if raw else {}
            captured.append(
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )
            status = status_sequence.pop(0) if status_sequence else 201
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if 200 <= status < 300:
                self.wfile.write(
                    json.dumps(
                        {
                            "conversation": {"id": "conv-ee-9001"},
                            "task": {"id": run_id},
                        }
                    ).encode("utf-8")
                )
            else:
                self.wfile.write(
                    json.dumps({"error": "upstream_error"}).encode("utf-8")
                )

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, captured


def test_per_user_gmail_poll_target_to_delivery_receiver_production_wiring(monkeypatch):
    """Combined production-URLconf wiring test: per-user poll-targets -> delivery receiver."""
    org = _make_org_with_gmail("Per-User Gmail E2E Org")
    ws = Workspace.objects.create(organization=org, name="E2E WS")
    active_member, _ = member(org, ws)

    cred = AgentccMCPCredential.objects.create(
        organization=org,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=active_member,
        kind=AgentccMCPCredential.Kind.OAUTH,
        origin=GMAIL_ORIGIN,
        encrypted_secret=encrypt_token("synthetic-per-user-gmail-access"),
        encrypted_refresh=encrypt_token("synthetic-per-user-gmail-refresh"),
        token_expires_at=timezone.now() + timedelta(hours=1),
        oauth_issuer="https://accounts.google.com",
        oauth_client_id="google-client-id",
        status=AgentccMCPCredential.Status.ACTIVE,
        version=1,
        gateway_purge_pending=False,
    )

    client = Client()

    # 1. Production poll-targets feed emits gateway ControlPlane.Resolve-compatible
    #    per-user identity (account, endpoint_id, key_epoch) while keeping cursor_key
    #    bound to cred.pk.
    poll_resp = client.get(
        POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET
    )
    assert poll_resp.status_code == 200
    targets = poll_resp.json()["targets"]
    assert len(targets) == 1
    target = targets[0]
    assert target["org_id"] == str(org.pk)
    assert target["account"] == f"user:{active_member.pk}"
    assert target["connector_id"] == "gmail-personal"
    assert target["provider_id"] == "gmail"
    assert target["endpoint_id"] == f"poll-gmail-user:{active_member.pk}"
    assert target["key_epoch"] == f"user-{active_member.pk}"
    assert target["cursor_key"] == f"poll-gmail-{cred.pk}"
    assert target["event"] == "new_email"
    assert target["metadata"] == {
        "server_id": "gmail-personal",
        "scope": "user",
        "user_id": str(active_member.pk),
    }

    # 2. Deliver the signed Gmail new_email envelope to the exact gateway
    #    Destination path (no trailing slash) and assert 202 + persisted state.
    agent_id = "agent-gmail-personal"
    envelope = json.dumps(
        {
            "event": target["event"],
            "connectorId": target["connector_id"],
            "occurredAt": "2026-12-19T20:05:00Z",
            "data": {
                "id": "gmail-msg-9001",
                "type": "new_email",
                "threadId": "thread-9001",
                "historyId": "5001",
            },
        }
    ).encode("utf-8")
    headers = _signed_headers(
        org_id=target["org_id"],
        agent_id=agent_id,
        subscription_id="sub-personal-gmail-1",
        delivery_id="deliv-personal-gmail-9001",
        raw_body=envelope,
    )
    delivery_url = (
        f"/agentcc/internal/connector-triggers/deliveries/{target['org_id']}/{agent_id}"
    )
    ee_server, ee_calls = _start_mock_omega_ee([201], run_id="run-ee-gmail-9001")
    ee_port = ee_server.server_address[1]
    monkeypatch.setenv("OMEGA_EE_INTERNAL_URL", f"http://127.0.0.1:{ee_port}")
    monkeypatch.setenv("OMEGA_EE_INTERNAL_TOKEN", "ee-internal-dispatch-token")
    try:
        deliv_resp = client.post(
            delivery_url,
            data=envelope,
            content_type="application/json",
            **headers,
        )
        assert deliv_resp.status_code == 202
        deliv_body = deliv_resp.json()
        assert deliv_body["status"] == "accepted"
        assert deliv_body["duplicate"] is False
        assert deliv_body["runId"] == "run-ee-gmail-9001"

        assert len(ee_calls) == 1
        call = ee_calls[0]
        assert call["path"] == "/workspace/conversations"
        assert call["headers"]["authorization"] == "Bearer ee-internal-dispatch-token"
        assert call["headers"]["x-omega-api-key"] == "ee-internal-dispatch-token"
        assert call["headers"]["x-omega-org"] == target["org_id"]
        assert "x-omega-organization-id" not in call["headers"]
        assert (
            call["headers"]["idempotency-key"]
            == f"connector-trigger:{target['org_id']}:{agent_id}:deliv-personal-gmail-9001"
        )
        assert call["body"]["agentId"] == agent_id
        assert (
            call["body"]["metadata"]["externalCorrelationId"]
            == f"connector-trigger:{target['org_id']}:{agent_id}:deliv-personal-gmail-9001"
        )
        assert (
            call["body"]["metadata"]["connectorTrigger"]["subscriptionId"]
            == "sub-personal-gmail-1"
        )
        prompt_payload = json.loads(call["body"]["input"])
        assert prompt_payload["connectorId"] == "gmail-personal"
        assert prompt_payload["event"] == "new_email"
        assert prompt_payload["data"]["id"] == "gmail-msg-9001"

        # Duplicate replay returns identical Omega EE runId without starting a second run.
        replay_resp = client.post(
            delivery_url,
            data=envelope,
            content_type="application/json",
            **headers,
        )
        assert replay_resp.status_code == 202
        assert replay_resp.json()["duplicate"] is True
        assert replay_resp.json()["runId"] == "run-ee-gmail-9001"
        assert len(ee_calls) == 1
    finally:
        ee_server.shutdown()
        ee_server.server_close()

    persisted = deliveries.get_delivery(
        target["org_id"], agent_id, "deliv-personal-gmail-9001"
    )
    assert persisted is not None
    assert persisted["runId"] == "run-ee-gmail-9001"
    assert persisted["connectorId"] == "gmail-personal"
    assert persisted["event"] == "new_email"
    assert persisted["data"]["id"] == "gmail-msg-9001"


def test_delivery_receiver_fails_closed_when_dispatch_unconfigured_or_unavailable(
    monkeypatch,
):
    org = _make_org_with_gmail("Dispatch FailClosed Org")
    org_id = str(org.pk)
    agent_id = "agent-failclosed"
    url = f"/agentcc/internal/connector-triggers/deliveries/{org_id}/{agent_id}"
    payload = json.dumps(
        {
            "event": "new_email",
            "connectorId": "gmail-personal",
            "occurredAt": "2026-12-19T20:10:00Z",
            "data": {"id": "msg-failclosed"},
        }
    ).encode("utf-8")
    headers = _signed_headers(
        org_id=org_id,
        agent_id=agent_id,
        subscription_id="sub-fc-1",
        delivery_id="deliv-fc-1",
        raw_body=payload,
    )
    client = Client()

    # 1. Neither Omega EE nor a custom signal listener configured -> 503 fail closed.
    monkeypatch.delenv("OMEGA_EE_INTERNAL_URL", raising=False)
    monkeypatch.delenv("OMEGA_REMOTE_BASE_URL", raising=False)
    monkeypatch.delenv("OMEGA_EE_INTERNAL_TOKEN", raising=False)
    monkeypatch.delenv("OMEGA_OS_API_KEY", raising=False)
    unconf = client.post(url, data=payload, content_type="application/json", **headers)
    assert unconf.status_code == 503
    assert unconf.json()["error"] == "dispatch_unconfigured"
    assert deliveries.get_delivery(org_id, agent_id, "deliv-fc-1") is None

    # 2. Omega EE URL set without internal token -> 503 fail closed.
    ee_server, ee_calls = _start_mock_omega_ee([503, 201], run_id="run-ee-recovered-1")
    ee_port = ee_server.server_address[1]
    monkeypatch.setenv("OMEGA_EE_INTERNAL_URL", f"http://127.0.0.1:{ee_port}")
    try:
        no_tok = client.post(
            url, data=payload, content_type="application/json", **headers
        )
        assert no_tok.status_code == 503
        assert no_tok.json()["error"] == "dispatch_unconfigured"
        assert len(ee_calls) == 0

        # 3. Omega EE transient 503 -> 503 without caching acceptance, then retry succeeds.
        monkeypatch.setenv("OMEGA_EE_INTERNAL_TOKEN", "ee-retry-token")
        first = client.post(
            url, data=payload, content_type="application/json", **headers
        )
        assert first.status_code == 503
        assert first.json()["error"] == "dispatch_unavailable"
        assert deliveries.get_delivery(org_id, agent_id, "deliv-fc-1") is None
        assert len(ee_calls) == 1

        second = client.post(
            url, data=payload, content_type="application/json", **headers
        )
        assert second.status_code == 202
        assert second.json()["duplicate"] is False
        assert second.json()["runId"] == "run-ee-recovered-1"
        assert len(ee_calls) == 2
        assert deliveries.get_delivery(org_id, agent_id, "deliv-fc-1") is not None
    finally:
        ee_server.shutdown()
        ee_server.server_close()


def _post_delivery(org, delivery_id: str, *, now: int | None = None):
    payload = json.dumps(
        {
            "event": "new_email",
            "connectorId": "gmail-personal",
            "occurredAt": "2026-12-19T20:10:00Z",
            "data": {"id": "msg-late"},
        }
    ).encode("utf-8")
    headers = {
        name.removeprefix("HTTP_").replace("_", "-"): value
        for name, value in _signed_headers(
            org_id=str(org.pk),
            agent_id="agent-late",
            delivery_id=delivery_id,
            raw_body=payload,
            timestamp=now,
        ).items()
    }
    return deliveries.verify_and_accept_delivery(
        org_id=str(org.pk),
        agent_id="agent-late",
        headers=headers,
        raw_body=payload,
        now=now,
    )


def _answer(status: int, body: object = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode()
    return resp


def _dispatches(monkeypatch, *answers) -> list[str]:
    """Answer the dispatches in turn; returns the keys they were sent with."""
    keys: list[str] = []
    left = list(answers)

    def post(url, *, headers, **_):
        keys.append(headers["Idempotency-Key"])
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setenv("OMEGA_EE_INTERNAL_URL", "http://agent-server.example")
    monkeypatch.setenv("OMEGA_EE_INTERNAL_TOKEN", "late-answer-token")
    monkeypatch.setattr(deliveries.requests, "post", post)
    return keys


IN_PROGRESS = {"error": {"code": "idempotency_key_in_progress", "message": "running"}}


def test_a_late_answer_is_asked_for_again_with_the_same_key(monkeypatch):
    """A dispatch that takes longer than the timeout still starts one run only."""
    org = _make_org_with_gmail("Late Answer Org")
    keys = _dispatches(
        monkeypatch,
        requests.ReadTimeout("no answer"),
        _answer(409, IN_PROGRESS),
        _answer(201, {"runId": "run-late"}),
    )
    first = _post_delivery(org, "deliv-late")
    second = _post_delivery(org, "deliv-late")
    third = _post_delivery(org, "deliv-late")
    assert (first.status, first.body["error"]) == (503, "dispatch_unavailable")
    assert (second.status, second.body["error"]) == (503, "dispatch_in_progress")
    assert (third.status, third.body["runId"]) == (202, "run-late")
    assert len(keys) == 3 and len(set(keys)) == 1
    again = _post_delivery(org, "deliv-late")
    assert again.duplicate is True and len(keys) == 3


@pytest.mark.parametrize(
    "refusal", [{"error": {"code": "conflict"}}, {"error": "conflict"}, None]
)
def test_another_conflict_stays_a_refusal(monkeypatch, refusal):
    org = _make_org_with_gmail("Conflict Org")
    _dispatches(monkeypatch, _answer(409, refusal))
    outcome = _post_delivery(org, "deliv-conflict")
    assert (outcome.status, outcome.body["error"]) == (409, "dispatch_rejected")


def _refusal(status: int, error: object, **headers: str) -> requests.Response:
    resp = _answer(status, {"error": error})
    resp.headers.update(
        {name.replace("_", "-"): text for name, text in headers.items()}
    )
    return resp


FULL = {"dimension": "concurrentTasks", "remedy": {"action": "free_a_slot"}}


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        # Somebody has to change something, so the event is not kept for a day.
        (_refusal(402, {"code": "entitlement_denied"}), "dispatch_refused"),
        (_refusal(402, {"detail": {"remedy": {"action": "x"}}}), "dispatch_refused"),
        (_refusal(422, {"code": "runtime_unsupported"}), "dispatch_refused"),
        (_refusal(422, None), "dispatch_refused"),
        (_refusal(429, {"detail": {"dimension": "spend"}}), "dispatch_refused"),
        # These pass: too many runs at the same time, today or in a moment.
        (_refusal(402, {"code": "chat_quota_exhausted"}), "dispatch_unavailable"),
        (_refusal(402, {"detail": FULL}), "dispatch_unavailable"),
        (
            _refusal(402, {"detail": {"remedy": {"action": "free_a_slot"}}}),
            "dispatch_unavailable",
        ),
        (_refusal(429, {"detail": FULL}), "dispatch_unavailable"),
        (
            _refusal(429, {"code": "rate_limited"}, Retry_After="5"),
            "dispatch_unavailable",
        ),
        # Not the agent server's own words: it may be something in between.
        (_refusal(429, None), "dispatch_unavailable"),
        (_refusal(402, "text"), "dispatch_unavailable"),
        (_refusal(503, {"code": "overloaded"}), "dispatch_unavailable"),
    ],
)
def test_only_a_refusal_that_passes_is_an_outage(monkeypatch, answer, error):
    org = _make_org_with_gmail("Refusal Org")
    _dispatches(monkeypatch, answer, _answer(201, {"runId": "run-later"}))
    outcome = _post_delivery(org, "deliv-refused")
    assert (outcome.status, outcome.body["error"]) == (503, error)
    # Nothing was started, so another attempt may start it.
    again = _post_delivery(org, "deliv-refused")
    assert (again.status, again.body["runId"]) == (202, "run-later")


def _refused_connection() -> requests.ConnectionError:
    pool = HTTPConnectionPool("agent-server.example")
    return requests.ConnectionError(
        MaxRetryError(pool, "/", NewConnectionError(pool, "refused"))
    )


@pytest.mark.parametrize(
    ("answers", "sent_again"),
    [
        # Nothing can have started: it is sent for as long as the gateway asks.
        ([_refused_connection()], True),
        ([requests.ConnectTimeout("no connection")], True),
        ([_answer(503)], True),
        # A run may have started, and its key is forgotten by now.
        ([requests.ReadTimeout("no answer")], False),
        ([requests.ConnectionError("connection reset")], False),
        ([_answer(504)], False),
        ([requests.ReadTimeout("no answer"), _refused_connection()], False),
    ],
)
def test_an_unanswered_dispatch_is_not_repeated_after_a_day(
    monkeypatch, answers, sent_again
):
    org = _make_org_with_gmail("Unanswered Org")
    keys = _dispatches(monkeypatch, *answers, _answer(201, {"runId": "run-day"}))
    start = int(time.time())
    for _ in answers:
        assert _post_delivery(org, "deliv-day", now=start).status == 503
    outcome = _post_delivery(org, "deliv-day", now=start + 24 * 3600)
    if sent_again:
        assert (outcome.status, outcome.body["runId"]) == (202, "run-day")
    else:
        assert (outcome.status, outcome.body["error"]) == (409, "outcome_unknown")
    assert len(keys) == len(answers) + (1 if sent_again else 0)


def test_dispatch_delivery_sends_omega_ee_wire_headers_and_prefers_os_api_key(
    monkeypatch,
):
    org = _make_org_with_gmail("Omega EE Wire Headers Org")
    org_id = str(org.pk)
    agent_id = "agent-ee-wire-headers"
    url = f"/agentcc/internal/connector-triggers/deliveries/{org_id}/{agent_id}"

    expected_key = "omega-os-operator-key-wire-test"
    captured: list[dict] = []

    class _StrictOmegaEEHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8")) if raw else {}
            lower_headers = {k.lower(): v for k, v in self.headers.items()}
            captured.append(
                {
                    "path": self.path,
                    "headers": lower_headers,
                    "body": body,
                }
            )
            # Mirror future-agi/omega-ee POST /workspace/conversations auth & org rules:
            # - Rejects legacy X-Omega-Organization-Id header
            # - Requires X-Omega-Org matching org_id
            # - Requires operator credential via Authorization: Bearer and X-Omega-Api-Key
            # - Verifies signed X-Omega-Tenant-Assertion over (org_id, timestamp, raw_body)
            auth_ok = (
                lower_headers.get("authorization") == f"Bearer {expected_key}"
                and lower_headers.get("x-omega-api-key") == expected_key
            )
            org_ok = (
                lower_headers.get("x-omega-org") == org_id
                and "x-omega-organization-id" not in lower_headers
            )
            assertion_ok, _ = deliveries.verify_tenant_assertion(
                lower_headers.get("x-omega-tenant-assertion"),
                lower_headers.get("x-omega-org"),
                raw,
                expected_key,
            )
            if not auth_ok or not org_ok or not assertion_ok:
                resp_body = json.dumps({"error": "unauthorized"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)
                return

            resp_body = json.dumps(
                {"conversation": {"id": "conv-ee-wire-1"}, "runId": "run-ee-wire-1"}
            ).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _StrictOmegaEEHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    client = Client()
    monkeypatch.setenv(
        "OMEGA_EE_INTERNAL_URL", f"http://127.0.0.1:{server.server_address[1]}"
    )
    monkeypatch.delenv("OMEGA_TRIGGER_ASSERTION_SECRET", raising=False)
    try:
        # 1. Wrong credential -> Omega EE returns 401 -> receiver fails closed with 502 without caching.
        monkeypatch.delenv("OMEGA_OS_API_KEY", raising=False)
        monkeypatch.setenv("OMEGA_EE_INTERNAL_TOKEN", "wrong-internal-token")
        payload_bad = json.dumps(
            {
                "id": "deliv-wire-bad",
                "connectorId": "gmail-personal",
                "event": "new_email",
                "occurredAt": "2026-12-20T10:00:00Z",
                "data": {"id": "msg-bad"},
            }
        ).encode("utf-8")
        headers_bad = _signed_headers(
            org_id=org_id,
            agent_id=agent_id,
            subscription_id="sub-wire-1",
            delivery_id="deliv-wire-bad",
            raw_body=payload_bad,
        )
        bad_resp = client.post(
            url, data=payload_bad, content_type="application/json", **headers_bad
        )
        assert bad_resp.status_code == 502
        assert bad_resp.json()["error"] == "dispatch_rejected"
        assert deliveries.get_delivery(org_id, agent_id, "deliv-wire-bad") is None

        # 2. OMEGA_OS_API_KEY set alongside OMEGA_EE_INTERNAL_TOKEN -> prefers OMEGA_OS_API_KEY
        #    and sends exact wire headers + valid X-Omega-Tenant-Assertion accepted by Omega EE.
        monkeypatch.setenv("OMEGA_OS_API_KEY", expected_key)
        payload_ok = json.dumps(
            {
                "id": "deliv-wire-ok",
                "connectorId": "gmail-personal",
                "event": "new_email",
                "occurredAt": "2026-12-20T10:01:00Z",
                "data": {"id": "msg-ok"},
            }
        ).encode("utf-8")
        headers_ok = _signed_headers(
            org_id=org_id,
            agent_id=agent_id,
            subscription_id="sub-wire-1",
            delivery_id="deliv-wire-ok",
            raw_body=payload_ok,
        )
        ok_resp = client.post(
            url, data=payload_ok, content_type="application/json", **headers_ok
        )
        assert ok_resp.status_code == 202, ok_resp.content
        assert ok_resp.json()["runId"] == "run-ee-wire-1"

        assert len(captured) == 2
        wire = captured[1]
        assert wire["path"] == "/workspace/conversations"
        assert wire["headers"]["authorization"] == f"Bearer {expected_key}"
        assert wire["headers"]["x-omega-api-key"] == expected_key
        assert wire["headers"]["x-omega-org"] == org_id
        assert "x-omega-organization-id" not in wire["headers"]
        assert "x-omega-tenant-assertion" in wire["headers"]
        assert (
            wire["headers"]["idempotency-key"]
            == f"connector-trigger:{org_id}:{agent_id}:deliv-wire-ok"
        )
    finally:
        server.shutdown()
        server.server_close()


def test_tenant_assertion_golden_vector_and_verification():
    # Shared golden vector pinned identically in future-agi/omega-ee tenant-assertion.test.ts.
    secret = "test-tenant-assertion-secret-v1-example"
    org_id = "org-11111111-2222-3333-4444-555555555555"
    ts = 1766400000
    body = b'{"agentId":"agent-1","input":"hello"}'
    expected_header = (
        "t=1766400000,"
        "v1=82541bb5591dbec40763fdd82dd1f036310bada93b13470070cdeb532c177cb2"
    )

    header = deliveries.sign_tenant_assertion(secret, org_id, body, timestamp=ts)
    assert header == expected_header
    assert deliveries.verify_tenant_assertion(header, org_id, body, secret, now=ts) == (
        True,
        "ok",
    )

    # Forged / mismatched X-Omega-Org must be rejected.
    assert deliveries.verify_tenant_assertion(
        header, "org-forged-tenant", body, secret, now=ts
    ) == (False, "tenant_assertion_invalid")

    # Tampered request body must be rejected.
    assert deliveries.verify_tenant_assertion(
        header, org_id, b'{"agentId":"agent-1","input":"tampered"}', secret, now=ts
    ) == (False, "tenant_assertion_invalid")

    # Wrong signing secret must be rejected.
    assert deliveries.verify_tenant_assertion(
        header, org_id, body, "wrong-secret", now=ts
    ) == (False, "tenant_assertion_invalid")

    # Expired or future timestamps beyond ±300s must be rejected.
    assert deliveries.verify_tenant_assertion(
        header,
        org_id,
        body,
        secret,
        now=ts + deliveries.TENANT_ASSERTION_TOLERANCE_SECONDS + 1,
    ) == (False, "tenant_assertion_expired")
    assert deliveries.verify_tenant_assertion(
        header,
        org_id,
        body,
        secret,
        now=ts - deliveries.TENANT_ASSERTION_TOLERANCE_SECONDS - 1,
    ) == (False, "tenant_assertion_expired")

    # Missing or malformed headers must be rejected.
    assert deliveries.verify_tenant_assertion(None, org_id, body, secret, now=ts) == (
        False,
        "tenant_assertion_required",
    )
    assert deliveries.verify_tenant_assertion(
        "v1=malformed", org_id, body, secret, now=ts
    ) == (False, "tenant_assertion_invalid")


def test_dispatch_delivery_uses_dedicated_tenant_assertion_secret_and_fails_closed(
    monkeypatch,
):
    expected_operator_key = "omega-os-operator-key-split"
    expected_assertion_secret = "dedicated-trigger-assertion-secret-v1"
    org_id = "org-dedicated-assertion-1"
    captured: list[dict] = []

    class _AssertionEnforcingOmegaEEHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            lower_headers = {k.lower(): v for k, v in self.headers.items()}
            ok, reason = deliveries.verify_tenant_assertion(
                lower_headers.get("x-omega-tenant-assertion"),
                lower_headers.get("x-omega-org"),
                raw,
                expected_assertion_secret,
            )
            captured.append(
                {
                    "headers": lower_headers,
                    "raw": raw,
                    "assertion_ok": ok,
                    "assertion_reason": reason,
                }
            )
            if (
                lower_headers.get("authorization") != f"Bearer {expected_operator_key}"
                or not ok
            ):
                resp_body = json.dumps({"error": {"code": reason}}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)
                return

            resp_body = json.dumps({"runId": "run-dedicated-assert-1"}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _AssertionEnforcingOmegaEEHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    delivery = deliveries.ConnectorTriggerDelivery(
        run_id="fallback-run",
        org_id=org_id,
        agent_id="agent-assert-1",
        subscription_id="sub-assert-1",
        delivery_id="deliv-assert-1",
        connector_id="gmail-personal",
        event="new_email",
        occurred_at="2026-12-22T12:00:00Z",
        received_at="2026-12-22T12:00:01Z",
        data={"id": "msg-assert-1"},
    )
    monkeypatch.setenv(
        "OMEGA_EE_INTERNAL_URL", f"http://127.0.0.1:{server.server_address[1]}"
    )
    monkeypatch.setenv("OMEGA_OS_API_KEY", expected_operator_key)
    try:
        # Wrong dedicated secret -> Omega EE returns 401 -> dispatch fails closed with 502.
        monkeypatch.setenv("OMEGA_TRIGGER_ASSERTION_SECRET", "mismatched-secret")
        with pytest.raises(deliveries.TriggerDispatchError) as exc_info:
            deliveries.dispatch_delivery_to_omega_ee(delivery)
        assert exc_info.value.status == 502
        assert exc_info.value.code == "dispatch_rejected"
        assert captured[-1]["assertion_ok"] is False
        assert captured[-1]["assertion_reason"] == "tenant_assertion_invalid"

        # Matching dedicated secret -> Omega EE verifies exact wire bytes and returns 201.
        monkeypatch.setenv("OMEGA_TRIGGER_ASSERTION_SECRET", expected_assertion_secret)
        run_id = deliveries.dispatch_delivery_to_omega_ee(delivery)
        assert run_id == "run-dedicated-assert-1"
        assert captured[-1]["assertion_ok"] is True
        assert captured[-1]["headers"]["x-omega-org"] == org_id
    finally:
        server.shutdown()
        server.server_close()
