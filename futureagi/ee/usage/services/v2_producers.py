"""Deterministic Pricing V2 usage producers for memory storage & gateway BYOK calls (OME-1586)."""

from __future__ import annotations

import hashlib
from typing import Any

from ee.usage.schemas.events import UsageEvent
from ee.usage.services.emitter import emit


def _deterministic_event_id(prefix: str, org_id: str, dedup_key: str) -> str:
    digest = hashlib.sha256(
        f"{prefix}:{org_id}:{dedup_key}".encode("utf-8")
    ).hexdigest()[:24]
    return f"{prefix}:{digest}"


def emit_memory_storage_gib_hours(
    *,
    org_id: str,
    gib_hours: float,
    window_id: str,
    namespace: str = "default",
    extra_properties: dict[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit idempotent memory-storage GiB-hour usage event (OME-1586)."""
    if not org_id or gib_hours <= 0:
        return None
    event = UsageEvent(
        org_id=str(org_id),
        event_type="memory_storage_gib_hours",
        amount=round(float(gib_hours), 6),
        event_id=_deterministic_event_id(
            "mem-storage", str(org_id), f"{namespace}:{window_id}"
        ),
        properties={
            "namespace": namespace,
            "window_id": window_id,
            "unit": "gib_hours",
            **(extra_properties or {}),
        },
    )
    emit(event)
    return event


def emit_gateway_byok_request(
    *,
    org_id: str,
    request_id: str,
    provider: str,
    model: str,
    extra_properties: dict[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit idempotent BYOK gateway request usage event (OME-1586)."""
    if not org_id or not request_id:
        return None
    event = UsageEvent(
        org_id=str(org_id),
        event_type="gateway_byok_requests",
        amount=1,
        event_id=_deterministic_event_id("gw-byok", str(org_id), request_id),
        properties={
            "request_id": request_id,
            "provider": provider,
            "model": model,
            "unit": "requests",
            **(extra_properties or {}),
        },
    )
    emit(event)
    return event
