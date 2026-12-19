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
import struct
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.core.cache import cache
from django.dispatch import Signal

from agentcc import mcp_features
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.mcp_credentials import SERVER_ID

PROTOCOL = "signed-webhook-v1"
MAX_BODY_BYTES = 1 << 20
MAX_ID_CHARS = 256
MAX_CLOCK_SKEW_SECONDS = 300
DELIVERY_TTL_SECONDS = 7 * 24 * 3600
MAX_AGENT_DELIVERIES_INDEX = 200

DELIVERY_KEY_HKDF_SALT = b"agentcc-connector-trigger-delivery-key"
DELIVERY_KEY_HKDF_INFO = b"agentcc-connector-trigger-delivery-key/v1"

_RUN_ID_NAMESPACE = uuid.UUID("a4b8a6b0-7d7c-4f2c-9a51-2c1d6b32f9e1")
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_FORBIDDEN_SEGMENT_CHARS = frozenset("/\\?#%")

# Emitted once per unique accepted delivery (never on idempotent replay).
connector_trigger_delivered = Signal()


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


def _parse_org_pk(org_id: str) -> uuid.UUID | int | str | None:
    try:
        return uuid.UUID(org_id)
    except ValueError:
        pass
    if org_id.isdigit():
        return int(org_id)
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
    created = cache.add(
        delivery_key, delivery.to_record(), timeout=DELIVERY_TTL_SECONDS
    )
    if created:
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
        connector_trigger_delivered.send(
            sender=ConnectorTriggerDelivery,
            delivery=delivery,
        )
        duplicate = False
    else:
        existing_record = cache.get(delivery_key)
        if isinstance(existing_record, Mapping) and isinstance(
            existing_record.get("runId"), str
        ):
            run_id = existing_record["runId"]
        duplicate = True

    return DeliveryOutcome(
        status=202,
        body={
            "status": "accepted",
            "runId": run_id,
            "deliveryId": delivery_id,
            "subscriptionId": subscription_id,
            "orgId": org_id,
            "agentId": agent_id,
            "duplicate": duplicate,
        },
        delivery=delivery,
        duplicate=duplicate,
    )
