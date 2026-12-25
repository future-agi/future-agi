"""Verify, authorize, persist, and dispatch signed connector trigger deliveries.

Receives ``POST /agentcc/internal/connector-triggers/deliveries/<org>/<agent>``
signed by the gateway ``signed-webhook-v1`` delivery worker using an HKDF-SHA256
key derived from ``AGENTCC_MCP_DJANGO_SECRET`` and scoped to
``(org_id, agent_id, "trig-" + subscription_id)``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import struct
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.cache import cache
from django.dispatch import Signal
from urllib3.exceptions import NewConnectionError

from agentcc import mcp_features
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.mcp_credentials import SERVER_ID

PROTOCOL = "signed-webhook-v1"
TENANT_ASSERTION_HEADER = "X-Omega-Tenant-Assertion"
TENANT_ASSERTION_SCHEMA_VERSION = "omega-tenant-assertion/v1"
TENANT_ASSERTION_TOLERANCE_SECONDS = 300
_TENANT_ASSERTION_RE = re.compile(r"^t=(\d{1,12}),v1=([0-9a-f]{64})$")
MAX_BODY_BYTES = 1 << 20
MAX_ID_CHARS = 256
MAX_CLOCK_SKEW_SECONDS = 300
DELIVERY_TTL_SECONDS = 7 * 24 * 3600
INFLIGHT_LOCK_TTL_SECONDS = 30
DISPATCH_TIMEOUT_SECONDS = 10.0
MAX_AGENT_DELIVERIES_INDEX = 200
# The agent server remembers a dispatch by its key for 24 hours from the first
# one it got. A dispatch without an answer is not repeated after that, less a
# margin: the run may have started, and it would start a second time.
UNANSWERED_REPEAT_SECONDS = 24 * 3600 - 300

logger = logging.getLogger(__name__)

DELIVERY_KEY_HKDF_SALT = b"agentcc-connector-trigger-delivery-key"
DELIVERY_KEY_HKDF_INFO = b"agentcc-connector-trigger-delivery-key/v1"

_RUN_ID_NAMESPACE = uuid.UUID("a4b8a6b0-7d7c-4f2c-9a51-2c1d6b32f9e1")
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_FORBIDDEN_SEGMENT_CHARS = frozenset("/\\?#%")

# Emitted once per unique accepted delivery (never on idempotent replay).
connector_trigger_delivered = Signal()


class TriggerDispatchError(Exception):
    """Raised when a verified delivery cannot be dispatched to start an agent run."""

    def __init__(self, status: int, code: str, *, may_run: bool = False) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        # The run may have started although this dispatch has no answer.
        self.may_run = may_run


def _omega_ee_base_url() -> str:
    configured = (
        getattr(settings, "OMEGA_EE_INTERNAL_URL", "")
        if getattr(settings, "configured", False)
        else ""
    )
    raw = (
        os.getenv("OMEGA_EE_INTERNAL_URL")
        or configured
        or os.getenv("OMEGA_REMOTE_BASE_URL")
        or ""
    ).strip()
    return raw.rstrip("/")


def _omega_ee_internal_token() -> str:
    configured_os_key = (
        getattr(settings, "OMEGA_OS_API_KEY", "")
        if getattr(settings, "configured", False)
        else ""
    )
    configured_internal = (
        getattr(settings, "OMEGA_EE_INTERNAL_TOKEN", "")
        if getattr(settings, "configured", False)
        else ""
    )
    return (
        os.getenv("OMEGA_OS_API_KEY")
        or configured_os_key
        or os.getenv("OMEGA_EE_INTERNAL_TOKEN")
        or configured_internal
        or ""
    ).strip()


def _omega_trigger_assertion_secret(fallback_token: str) -> str:
    configured_secret = (
        getattr(settings, "OMEGA_TRIGGER_ASSERTION_SECRET", "")
        if getattr(settings, "configured", False)
        else ""
    )
    return (
        os.getenv("OMEGA_TRIGGER_ASSERTION_SECRET")
        or configured_secret
        or fallback_token
    ).strip()


def _valid_tenant_assertion_org_id(org_id: str | None) -> bool:
    return (
        isinstance(org_id, str)
        and 0 < len(org_id) <= MAX_ID_CHARS
        and org_id == org_id.strip()
        and "\n" not in org_id
        and "\r" not in org_id
        and "\x00" not in org_id
    )


def sign_tenant_assertion(
    secret: str | bytes,
    org_id: str,
    raw_body: bytes,
    *,
    timestamp: int | None = None,
) -> str:
    """Sign ``(org_id, timestamp, sha256(raw_body))`` for ``X-Omega-Tenant-Assertion``."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if not secret_bytes:
        raise ValueError("Tenant assertion secret must not be empty.")
    if not _valid_tenant_assertion_org_id(org_id):
        raise ValueError("Tenant assertion org_id must be a non-empty single-line id.")
    ts = int(time.time()) if timestamp is None else timestamp
    if type(ts) is not int or ts < 0:
        raise ValueError("Tenant assertion timestamp must be a non-negative integer.")
    body_sha256 = hashlib.sha256(raw_body).hexdigest()
    canonical = (
        f"{TENANT_ASSERTION_SCHEMA_VERSION}\n{org_id}\n{ts}\n{body_sha256}"
    ).encode()
    digest = hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def verify_tenant_assertion(
    header: str | None,
    org_id: str | None,
    raw_body: bytes,
    secret: str | bytes,
    *,
    now: int | None = None,
    tolerance_seconds: int = TENANT_ASSERTION_TOLERANCE_SECONDS,
) -> tuple[bool, str]:
    """Verify ``X-Omega-Tenant-Assertion`` matching Omega EE's constant-time contract."""
    if not isinstance(header, str) or not header.strip():
        return False, "tenant_assertion_required"
    if not _valid_tenant_assertion_org_id(org_id):
        return False, "tenant_assertion_invalid"
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if not secret_bytes:
        return False, "tenant_assertion_invalid"
    match = _TENANT_ASSERTION_RE.fullmatch(header.strip())
    if match is None:
        return False, "tenant_assertion_invalid"
    ts = int(match.group(1))
    given_hex = match.group(2)
    body_sha256 = hashlib.sha256(raw_body).hexdigest()
    canonical = (
        f"{TENANT_ASSERTION_SCHEMA_VERSION}\n{org_id}\n{ts}\n{body_sha256}"
    ).encode()
    expected_hex = hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()
    # Compare MAC before clock check so forged assertions learn nothing from error codes.
    if not hmac.compare_digest(given_hex, expected_hex):
        return False, "tenant_assertion_invalid"
    now_ts = int(time.time()) if now is None else now
    if abs(now_ts - ts) > tolerance_seconds:
        return False, "tenant_assertion_expired"
    return True, "ok"


def _valid_dispatch_base_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _extract_dispatched_run_id(body: Any, fallback: str) -> str:
    if not isinstance(body, Mapping):
        return fallback
    for key in ("runId", "run_id"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for nested_key in ("task", "run", "conversation"):
        nested = body.get(nested_key)
        if isinstance(nested, Mapping):
            nested_id = nested.get("id")
            if isinstance(nested_id, str) and nested_id.strip():
                return nested_id.strip()
    top_id = body.get("id")
    if isinstance(top_id, str) and top_id.strip():
        return top_id.strip()
    return fallback


def _never_sent(exc: requests.RequestException) -> bool:
    """Whether no connection was made, so that nothing can have started."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(reason, NewConnectionError)


def _error_of(resp: requests.Response) -> Mapping:
    try:
        body = resp.json()
    except ValueError:
        return {}
    error = body.get("error") if isinstance(body, Mapping) else None
    return error if isinstance(error, Mapping) else {}


def _still_in_progress(resp: requests.Response) -> bool:
    """Whether an earlier dispatch of the same delivery is still being answered."""
    return _error_of(resp).get("code") == "idempotency_key_in_progress"


def _needs_somebody(resp: requests.Response) -> bool:
    """Whether the agent server refuses the run until somebody changes something.

    Such an event is not kept for a day. A limit that soon frees itself is not meant:
    the server names a time to try again, too many runs are active, or the
    messages of the day are used up.
    """
    if resp.status_code == 422:
        return True
    error = _error_of(resp)
    if resp.status_code not in (402, 429) or not error or "Retry-After" in resp.headers:
        return False
    if error.get("code") == "chat_quota_exhausted":
        return False
    detail = error.get("detail")
    detail = detail if isinstance(detail, Mapping) else {}
    remedy = detail.get("remedy")
    action = remedy.get("action") if isinstance(remedy, Mapping) else None
    return detail.get("dimension") != "concurrentTasks" and action != "free_a_slot"


def dispatch_delivery_to_omega_ee(delivery: ConnectorTriggerDelivery) -> str:
    """Start the subscribed agent run on Omega EE via POST /workspace/conversations.

    Fails closed (raises ``TriggerDispatchError``) when Omega EE is unconfigured,
    missing its internal service token, unreachable, or refuses the run.
    """
    ee_url = _omega_ee_base_url()
    if not ee_url or not _valid_dispatch_base_url(ee_url):
        raise TriggerDispatchError(503, "dispatch_unconfigured")
    token = _omega_ee_internal_token()
    if not token:
        raise TriggerDispatchError(503, "dispatch_unconfigured")

    correlation_id = f"connector-trigger:{delivery.org_id}:{delivery.agent_id}:{delivery.delivery_id}"
    event_prompt = json.dumps(
        {
            "connectorId": delivery.connector_id,
            "event": delivery.event,
            "occurredAt": delivery.occurred_at,
            "subscriptionId": delivery.subscription_id,
            "deliveryId": delivery.delivery_id,
            "data": dict(delivery.data),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    payload = {
        "agentId": delivery.agent_id,
        "input": event_prompt,
        "title": f"Connector trigger: {delivery.connector_id} ({delivery.event})",
        "metadata": {
            "externalCorrelationId": correlation_id,
            "connectorTrigger": {
                "subscriptionId": delivery.subscription_id,
                "deliveryId": delivery.delivery_id,
                "connectorId": delivery.connector_id,
                "event": delivery.event,
                "occurredAt": delivery.occurred_at,
            },
        },
    }
    raw_body = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    assertion_secret = _omega_trigger_assertion_secret(token)
    tenant_assertion = sign_tenant_assertion(
        assertion_secret,
        delivery.org_id,
        raw_body,
    )
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "X-Omega-Api-Key": token,
        "Idempotency-Key": correlation_id,
        "X-Omega-Org": delivery.org_id,
        TENANT_ASSERTION_HEADER: tenant_assertion,
    }
    ca_file = (os.getenv("OMEGA_HOST_EVENTS_CA_FILE") or "").strip()
    verify_tls: bool | str = ca_file if ca_file else True
    target_url = f"{ee_url}/workspace/conversations"

    try:
        resp = requests.post(
            target_url,
            data=raw_body,
            headers=headers,
            timeout=DISPATCH_TIMEOUT_SECONDS,
            allow_redirects=False,
            verify=verify_tls,
        )
    except requests.RequestException as exc:
        logger.warning(
            "connector_trigger_dispatch_failed org_id=%s agent_id=%s delivery_id=%s error=%s",
            delivery.org_id,
            delivery.agent_id,
            delivery.delivery_id,
            type(exc).__name__,
        )
        raise TriggerDispatchError(
            503, "dispatch_unavailable", may_run=not _never_sent(exc)
        ) from exc

    if 200 <= resp.status_code < 300:
        try:
            resp_body = resp.json()
        except ValueError:
            resp_body = None
        return _extract_dispatched_run_id(resp_body, delivery.run_id)

    logger.warning(
        "connector_trigger_dispatch_rejected org_id=%s agent_id=%s delivery_id=%s status=%s",
        delivery.org_id,
        delivery.agent_id,
        delivery.delivery_id,
        resp.status_code,
    )
    if resp.status_code == 409 and _still_in_progress(resp):
        raise TriggerDispatchError(503, "dispatch_in_progress", may_run=True)
    if resp.status_code in (400, 404, 409):
        raise TriggerDispatchError(resp.status_code, "dispatch_rejected")
    if resp.status_code in (401, 403):
        raise TriggerDispatchError(502, "dispatch_rejected")
    if _needs_somebody(resp):
        # The gateway knows this code, and gives the event up after 30 seconds.
        raise TriggerDispatchError(503, "dispatch_refused")
    # A proxy answers 502 and 504 for a request that the server may have got.
    raise TriggerDispatchError(
        503, "dispatch_unavailable", may_run=resp.status_code in (502, 504)
    )


@dataclass(frozen=True)
class ConnectorTriggerDelivery:
    """Verified, tenant-authorized connector trigger delivery."""

    run_id: str
    org_id: str
    agent_id: str
    subscription_id: str
    delivery_id: str
    connector_id: str
    event: str
    occurred_at: str
    received_at: str
    data: dict[str, Any]

    def to_record(self) -> dict[str, Any]:
        return {
            "runId": self.run_id,
            "orgId": self.org_id,
            "agentId": self.agent_id,
            "subscriptionId": self.subscription_id,
            "deliveryId": self.delivery_id,
            "connectorId": self.connector_id,
            "event": self.event,
            "occurredAt": self.occurred_at,
            "receivedAt": self.received_at,
            "data": self.data,
        }


@dataclass(frozen=True)
class DeliveryOutcome:
    """HTTP response outcome for the internal delivery receiver."""

    status: int
    body: dict[str, Any]
    delivery: ConnectorTriggerDelivery | None = None
    duplicate: bool = False


def _valid_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_ID_CHARS
        and value.strip() == value
        and not any(ch in value for ch in ("\r", "\n", "\x00"))
    )


def _valid_safe_segment(value: object) -> bool:
    if not _valid_id(value):
        return False
    assert isinstance(value, str)
    if value in (".", ".."):
        return False
    return not any(ch in _FORBIDDEN_SEGMENT_CHARS for ch in value)


def _length_prefixed(*parts: str) -> bytes:
    chunks: list[bytes] = []
    for part in parts:
        encoded = part.encode("utf-8")
        chunks.append(struct.pack(">I", len(encoded)))
        chunks.append(encoded)
    return b"".join(chunks)


def derive_delivery_signing_key(
    secret: str,
    *,
    org_id: str,
    agent_id: str,
    subscription_id: str,
) -> bytes:
    """Derive the 32-byte HKDF-SHA256 delivery HMAC key matching the gateway."""
    master = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=DELIVERY_KEY_HKDF_SALT,
        info=DELIVERY_KEY_HKDF_INFO,
    ).derive(secret.encode("utf-8"))
    info = _length_prefixed(org_id, agent_id, f"trig-{subscription_id}")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=DELIVERY_KEY_HKDF_SALT,
        info=info,
    ).derive(master)


def compute_delivery_signature(
    *,
    signing_key: bytes,
    timestamp: str,
    subscription_id: str,
    delivery_id: str,
    raw_body: bytes,
) -> str:
    """Compute the hex HMAC-SHA256 signature for ``signed-webhook-v1``."""
    body_digest = hashlib.sha256(raw_body).hexdigest()
    mac_input = _length_prefixed(
        PROTOCOL,
        timestamp,
        subscription_id,
        delivery_id,
        body_digest,
    )
    return hmac.new(signing_key, mac_input, hashlib.sha256).hexdigest()


def _header(headers: Mapping[str, str], name: str) -> str:
    direct = headers.get(name)
    if isinstance(direct, str):
        return direct
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target and isinstance(value, str):
            return value
    return ""


def _delivery_cache_key(org_id: str, agent_id: str, delivery_id: str) -> str:
    digest = hashlib.sha256(f"{org_id}:{agent_id}:{delivery_id}".encode()).hexdigest()
    return f"agentcc:connector-trigger:delivery:{digest}"


def _agent_index_cache_key(org_id: str, agent_id: str) -> str:
    digest = hashlib.sha256(f"{org_id}:{agent_id}".encode()).hexdigest()
    return f"agentcc:connector-trigger:agent:{digest}"


def get_delivery(
    org_id: str,
    agent_id: str,
    delivery_id: str,
) -> dict[str, Any] | None:
    """Return a persisted connector trigger delivery record, if present."""
    if (
        not _valid_safe_segment(org_id)
        or not _valid_safe_segment(agent_id)
        or not _valid_id(delivery_id)
    ):
        return None
    stored = cache.get(_delivery_cache_key(org_id, agent_id, delivery_id))
    return dict(stored) if isinstance(stored, Mapping) else None


def list_agent_deliveries(org_id: str, agent_id: str) -> list[dict[str, Any]]:
    """Return persisted delivery records for ``(org_id, agent_id)`` (newest last)."""
    if not _valid_safe_segment(org_id) or not _valid_safe_segment(agent_id):
        return []
    index = cache.get(_agent_index_cache_key(org_id, agent_id))
    if not isinstance(index, list):
        return []
    records: list[dict[str, Any]] = []
    for delivery_id in index:
        if not isinstance(delivery_id, str):
            continue
        record = get_delivery(org_id, agent_id, delivery_id)
        if record is not None:
            records.append(record)
    return records


def _parse_org_pk(org_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(org_id)
    except ValueError:
        return None


def _authorize_tenant_connector(org_id: str, connector_id: str) -> bool:
    if not SERVER_ID.fullmatch(connector_id):
        return False
    if mcp_features.hidden_server(org_id, connector_id):
        return False
    org_pk = _parse_org_pk(org_id)
    if org_pk is None:
        return False
    configs = AgentccOrgConfig.no_workspace_objects.filter(
        organization_id=org_pk,
        is_active=True,
        deleted=False,
    )
    for cfg in configs:
        mcp = cfg.mcp if isinstance(cfg.mcp, Mapping) else None
        if not mcp or not mcp.get("enabled"):
            continue
        servers = mcp.get("servers")
        if not isinstance(servers, Mapping):
            continue
        entry = servers.get(connector_id)
        if not isinstance(entry, Mapping):
            continue
        if entry.get("enabled") is False:
            continue
        return True
    return False


def _deterministic_run_id(
    *,
    org_id: str,
    agent_id: str,
    subscription_id: str,
    delivery_id: str,
) -> str:
    token = f"{org_id}:{agent_id}:{subscription_id}:{delivery_id}"
    return f"trig-{uuid.uuid5(_RUN_ID_NAMESPACE, token)}"


def verify_and_accept_delivery(
    *,
    org_id: str,
    agent_id: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    now: int | None = None,
) -> DeliveryOutcome:
    """Verify headers, HMAC signature, envelope, and tenancy; persist idempotently."""
    secret = connect.internal_secret()
    if secret is None:
        return DeliveryOutcome(status=401, body={"error": "unauthorized"})

    if not _valid_safe_segment(org_id) or not _valid_safe_segment(agent_id):
        return DeliveryOutcome(status=400, body={"error": "invalid_request"})

    if len(raw_body) > MAX_BODY_BYTES:
        return DeliveryOutcome(status=413, body={"error": "body_too_large"})

    version = _header(headers, "X-Omega-Trigger-Version")
    timestamp_str = _header(headers, "X-Omega-Trigger-Timestamp")
    compat_timestamp = _header(headers, "X-Omega-Timestamp")
    subscription_id = _header(headers, "X-Omega-Trigger-Subscription")
    delivery_id = _header(headers, "X-Omega-Trigger-Delivery")
    compat_delivery_id = _header(headers, "X-Omega-Event-Id")
    signature = _header(headers, "X-Omega-Trigger-Signature")
    compat_signature = _header(headers, "X-Omega-Signature")

    if version != PROTOCOL:
        return DeliveryOutcome(status=400, body={"error": "invalid_headers"})
    if not _valid_id(subscription_id) or not _valid_id(delivery_id):
        return DeliveryOutcome(status=400, body={"error": "invalid_headers"})
    if compat_delivery_id and compat_delivery_id != delivery_id:
        return DeliveryOutcome(status=400, body={"error": "invalid_headers"})
    if not timestamp_str or (compat_timestamp and compat_timestamp != timestamp_str):
        return DeliveryOutcome(status=400, body={"error": "invalid_headers"})
    try:
        timestamp_int = int(timestamp_str)
    except ValueError:
        return DeliveryOutcome(status=400, body={"error": "invalid_headers"})
    if str(timestamp_int) != timestamp_str:
        return DeliveryOutcome(status=400, body={"error": "invalid_headers"})

    if (
        len(signature) != 64
        or not all(ch in _HEX_CHARS for ch in signature)
        or (compat_signature and compat_signature.lower() != signature.lower())
    ):
        return DeliveryOutcome(status=401, body={"error": "invalid_signature"})

    now_unix = int(time.time()) if now is None else int(now)
    if abs(now_unix - timestamp_int) > MAX_CLOCK_SKEW_SECONDS:
        return DeliveryOutcome(status=401, body={"error": "stale_timestamp"})

    signing_key = derive_delivery_signing_key(
        secret,
        org_id=org_id,
        agent_id=agent_id,
        subscription_id=subscription_id,
    )
    expected_sig = compute_delivery_signature(
        signing_key=signing_key,
        timestamp=timestamp_str,
        subscription_id=subscription_id,
        delivery_id=delivery_id,
        raw_body=raw_body,
    )
    if not hmac.compare_digest(signature.lower().encode(), expected_sig.encode()):
        return DeliveryOutcome(status=401, body={"error": "invalid_signature"})

    try:
        envelope = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return DeliveryOutcome(status=400, body={"error": "invalid_payload"})

    if not isinstance(envelope, dict):
        return DeliveryOutcome(status=400, body={"error": "invalid_payload"})

    event_name = envelope.get("event")
    connector_id = envelope.get("connectorId")
    occurred_at = envelope.get("occurredAt")
    data = envelope.get("data")
    if (
        not _valid_id(event_name)
        or not _valid_id(connector_id)
        or not _valid_id(occurred_at)
        or not isinstance(data, dict)
    ):
        return DeliveryOutcome(status=400, body={"error": "invalid_payload"})

    assert isinstance(event_name, str)
    assert isinstance(connector_id, str)
    assert isinstance(occurred_at, str)

    if not _authorize_tenant_connector(org_id, connector_id):
        return DeliveryOutcome(status=404, body={"error": "not_found"})

    run_id = _deterministic_run_id(
        org_id=org_id,
        agent_id=agent_id,
        subscription_id=subscription_id,
        delivery_id=delivery_id,
    )
    received_at = datetime.fromtimestamp(now_unix, tz=UTC).isoformat()
    delivery = ConnectorTriggerDelivery(
        run_id=run_id,
        org_id=org_id,
        agent_id=agent_id,
        subscription_id=subscription_id,
        delivery_id=delivery_id,
        connector_id=connector_id,
        event=event_name,
        occurred_at=occurred_at,
        received_at=received_at,
        data=data,
    )

    delivery_key = _delivery_cache_key(org_id, agent_id, delivery_id)
    existing_record = cache.get(delivery_key)
    if isinstance(existing_record, Mapping):
        existing_run_id = existing_record.get("runId")
        if isinstance(existing_run_id, str) and existing_run_id:
            run_id = existing_run_id
        return DeliveryOutcome(
            status=202,
            body={
                "status": "accepted",
                "runId": run_id,
                "deliveryId": delivery_id,
                "subscriptionId": subscription_id,
                "orgId": org_id,
                "agentId": agent_id,
                "duplicate": True,
            },
            delivery=replace(delivery, run_id=run_id),
            duplicate=True,
        )

    inflight_key = f"{delivery_key}:inflight"
    if not cache.add(inflight_key, "1", timeout=INFLIGHT_LOCK_TTL_SECONDS):
        existing_record = cache.get(delivery_key)
        if isinstance(existing_record, Mapping):
            existing_run_id = existing_record.get("runId")
            if isinstance(existing_run_id, str) and existing_run_id:
                run_id = existing_run_id
            return DeliveryOutcome(
                status=202,
                body={
                    "status": "accepted",
                    "runId": run_id,
                    "deliveryId": delivery_id,
                    "subscriptionId": subscription_id,
                    "orgId": org_id,
                    "agentId": agent_id,
                    "duplicate": True,
                },
                delivery=replace(delivery, run_id=run_id),
                duplicate=True,
            )
        return DeliveryOutcome(status=503, body={"error": "dispatch_in_progress"})

    try:
        ee_configured = bool(_omega_ee_base_url())
        has_signal_listeners = connector_trigger_delivered.has_listeners(
            sender=ConnectorTriggerDelivery
        )
        if ee_configured:
            unanswered_key = f"{delivery_key}:unanswered"
            first = cache.add(unanswered_key, now_unix, timeout=DELIVERY_TTL_SECONDS)
            since = now_unix if first else cache.get(unanswered_key, now_unix)
            if now_unix - since >= UNANSWERED_REPEAT_SECONDS:
                return DeliveryOutcome(status=409, body={"error": "outcome_unknown"})
            try:
                run_id = dispatch_delivery_to_omega_ee(delivery)
            except TriggerDispatchError as exc:
                # Only this dispatch is known to have started nothing.
                if first and not exc.may_run:
                    cache.delete(unanswered_key)
                return DeliveryOutcome(status=exc.status, body={"error": exc.code})
            delivery = replace(delivery, run_id=run_id)
            if has_signal_listeners:
                connector_trigger_delivered.send(
                    sender=ConnectorTriggerDelivery,
                    delivery=delivery,
                )
        elif has_signal_listeners:
            responses = connector_trigger_delivered.send(
                sender=ConnectorTriggerDelivery,
                delivery=delivery,
            )
            for _receiver, raw_response in responses:
                response: Any = raw_response
                if isinstance(response, str) and response.strip():
                    run_id = response.strip()
                    delivery = replace(delivery, run_id=run_id)
                    break
                if isinstance(response, Mapping):
                    extracted = _extract_dispatched_run_id(response, "")
                    if extracted:
                        run_id = extracted
                        delivery = replace(delivery, run_id=run_id)
                        break
        else:
            logger.warning(
                "connector_trigger_dispatch_unconfigured org_id=%s agent_id=%s delivery_id=%s",
                org_id,
                agent_id,
                delivery_id,
            )
            return DeliveryOutcome(status=503, body={"error": "dispatch_unconfigured"})

        cache.set(delivery_key, delivery.to_record(), timeout=DELIVERY_TTL_SECONDS)
        index_key = _agent_index_cache_key(org_id, agent_id)
        existing_index = cache.get(index_key)
        updated_index = (
            [item for item in existing_index if isinstance(item, str)]
            if isinstance(existing_index, list)
            else []
        )
        if delivery_id not in updated_index:
            updated_index.append(delivery_id)
            if len(updated_index) > MAX_AGENT_DELIVERIES_INDEX:
                updated_index = updated_index[-MAX_AGENT_DELIVERIES_INDEX:]
        cache.set(index_key, updated_index, timeout=DELIVERY_TTL_SECONDS)
    finally:
        cache.delete(inflight_key)

    return DeliveryOutcome(
        status=202,
        body={
            "status": "accepted",
            "runId": run_id,
            "deliveryId": delivery_id,
            "subscriptionId": subscription_id,
            "orgId": org_id,
            "agentId": agent_id,
            "duplicate": False,
        },
        delivery=delivery,
        duplicate=False,
    )
