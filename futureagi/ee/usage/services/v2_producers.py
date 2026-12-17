"""Deterministic Pricing V2 usage producers aligned with V2BillingEventType.

Live memory-storage ingestion in Cloud originates from the omega-ee periodic
exporter; this helper provides the canonical GB-month producer matching
``V2BillingEventType.MEMORY_STORAGE_GB_MONTH`` (``memory_storage_gb_month``).
"""

from __future__ import annotations

import hashlib
from typing import Any

from ee.usage.schemas.event_types import V2BillingEventType
from ee.usage.schemas.events import UsageEvent
from ee.usage.services.emitter import emit


def _deterministic_event_id(prefix: str, org_id: str, dedup_key: str) -> str:
    digest = hashlib.sha256(f"{prefix}:{org_id}:{dedup_key}".encode()).hexdigest()[:24]
    return f"{prefix}:{digest}"


def emit_memory_storage_gb_month(
    *,
    org_id: str,
    gb_months: float,
    window_id: str,
    namespace: str = "default",
    extra_properties: dict[str, Any] | None = None,
) -> UsageEvent | None:
    """Emit an idempotent memory-storage GB-month usage event."""
    if not org_id or gb_months <= 0:
        return None
    event = UsageEvent(
        org_id=str(org_id),
        event_type=V2BillingEventType.MEMORY_STORAGE_GB_MONTH.value,
        amount=round(float(gb_months), 6),
        event_id=_deterministic_event_id(
            "mem-storage", str(org_id), f"{namespace}:{window_id}"
        ),
        properties={
            "namespace": namespace,
            "window_id": window_id,
            "unit": "gb_months",
            **(extra_properties or {}),
        },
    )
    emit(event)
    return event
