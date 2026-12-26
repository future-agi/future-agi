"""Validation and tenant-isolated routing for gateway ``kind=mcp_call`` events.

Validates organization identity, idempotency key, connector class, call count,
and upstream pass-through amount before delegating to the registered
``MCPUsageIngestPort`` (EE Billing V2 on EE/Cloud, no-op in OSS builds).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

import structlog
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.models import Organization
from agentcc.services.mcp_usage_registry import (
    MCPCallUsageRecord,
    get_mcp_usage_ingest_port,
)

logger = structlog.get_logger(__name__)

_ALLOWED_CONNECTOR_CLASSES = frozenset(
    {"byo", "managed", "managed_oauth", "oauth", "platform", "internal"}
)
_MICROS_PER_USD = Decimal("1000000")
_MAX_IDENTIFIER_LEN = 128


def _clean_text(value: object, max_len: int = _MAX_IDENTIFIER_LEN) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or "\x00" in cleaned:
        return ""
    return cleaned[:max_len]


def _resolve_idempotency_key(record: dict[object, object]) -> str:
    for field in ("idempotency_key", "event_id"):
        key = _clean_text(record.get(field))
        if key:
            return key
    tool_call_id = _clean_text(record.get("tool_call_id"))
    if tool_call_id:
        return f"mcp_call:{tool_call_id}"[:_MAX_IDENTIFIER_LEN]
    return ""


def _parse_calls(raw: object) -> int | None:
    if raw is None:
        return 1
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not dec.is_finite() or dec <= 0 or dec != int(dec):
        return None
    return int(dec)


def _parse_non_negative_int(raw: object) -> int | None:
    if raw is None:
        return 0
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not dec.is_finite() or dec < 0 or dec != int(dec):
        return None
    return int(dec)


def _parse_upstream_usd(record: dict[object, object]) -> Decimal | None:
    raw_usd = record.get("upstream_usd")
    if raw_usd is not None:
        if isinstance(raw_usd, bool):
            return None
        try:
            val = Decimal(str(raw_usd))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not val.is_finite() or val < 0:
            return None
        return val
    raw_micros = record.get("upstream_cost_micros")
    if raw_micros is not None:
        micros = _parse_non_negative_int(raw_micros)
        if micros is None:
            return None
        return Decimal(micros) / _MICROS_PER_USD
    return Decimal("0")


def _parse_connector_class(record: dict[object, object]) -> str | None:
    raw_class = _clean_text(record.get("connector_class"), 32).lower()
    if not raw_class:
        dimension = _clean_text(record.get("dimension"), 64).lower()
        if dimension in ("mcp_managed_calls", "mcp_managed_call"):
            raw_class = "managed"
        else:
            raw_class = "byo"
    if raw_class not in _ALLOWED_CONNECTOR_CLASSES:
        return None
    return raw_class


def _parse_occurred_at(record: dict[object, object]) -> datetime:
    for field in ("timestamp", "occurred_at"):
        raw = record.get(field)
        if isinstance(raw, datetime):
            return raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            if math.isfinite(float(raw)):
                return datetime.fromtimestamp(float(raw), tz=UTC)
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                return (
                    parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
                )
            except ValueError:
                pass
    raw_ts_ms = record.get("ts_ms")
    if isinstance(raw_ts_ms, (int, float)) and not isinstance(raw_ts_ms, bool):
        ts_float = float(raw_ts_ms)
        if math.isfinite(ts_float) and ts_float > 0:
            return datetime.fromtimestamp(ts_float / 1000.0, tz=UTC)
    return timezone.now()


def _resolve_organization(
    raw_org_id: object, cache: dict[str, Organization | None]
) -> tuple[Organization | None, str]:
    org_id_text = _clean_text(raw_org_id, 64)
    if not org_id_text:
        return None, "missing_org_id"
    try:
        parsed_uuid = UUID(org_id_text)
    except ValueError:
        return None, "invalid_org_id"
    normalized = str(parsed_uuid)
    if normalized not in cache:
        try:
            cache[normalized] = Organization.objects.filter(id=parsed_uuid).first()
        except (ValueError, ValidationError):
            cache[normalized] = None
    org = cache[normalized]
    if org is None:
        return None, "unknown_org_id"
    return org, ""


def ingest_mcp_call_usage(records: Sequence[object]) -> int:
    """Validate gateway ``kind=mcp_call`` events and route them to EE V2 usage ingest.

    Each event is validated independently so one malformed or cross-tenant entry
    never poisons valid events in the same webhook batch. Returns the number of
    newly accepted usage entries recorded by the active port (``0`` in OSS).
    """
    if not records:
        return 0

    org_cache: dict[str, Organization | None] = {}
    validated: list[MCPCallUsageRecord] = []
    seen_keys: set[tuple[UUID, str]] = set()

    for entry in records:
        if not isinstance(entry, dict):
            logger.warning("mcp_call_usage_rejected", reason="not_an_object")
            continue
        idempotency_key = _resolve_idempotency_key(entry)
        org, org_error = _resolve_organization(
            entry.get("org_id") or entry.get("organization_id"), org_cache
        )
        if org is None:
            logger.warning(
                "mcp_call_usage_rejected",
                reason=org_error,
                event_id=idempotency_key,
            )
            continue
        if not idempotency_key:
            logger.warning(
                "mcp_call_usage_rejected",
                reason="missing_event_id",
                org_id=str(org.id),
            )
            continue
        calls = _parse_calls(entry.get("calls"))
        if calls is None:
            logger.warning(
                "mcp_call_usage_rejected",
                reason="invalid_calls",
                org_id=str(org.id),
                event_id=idempotency_key,
            )
            continue
        upstream_usd = _parse_upstream_usd(entry)
        if upstream_usd is None:
            logger.warning(
                "mcp_call_usage_rejected",
                reason="invalid_upstream_usd",
                org_id=str(org.id),
                event_id=idempotency_key,
            )
            continue
        connector_class = _parse_connector_class(entry)
        if connector_class is None:
            logger.warning(
                "mcp_call_usage_rejected",
                reason="invalid_connector_class",
                org_id=str(org.id),
                event_id=idempotency_key,
            )
            continue
        dedupe_key = (org.id, idempotency_key)
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        upstream_micros = (
            _parse_non_negative_int(entry.get("upstream_cost_micros")) or 0
        )
        billed_micros = _parse_non_negative_int(entry.get("billed_cost_micros")) or 0
        markup_bps = _parse_non_negative_int(entry.get("markup_bps")) or 0

        validated.append(
            MCPCallUsageRecord(
                organization_id=org.id,
                idempotency_key=idempotency_key,
                connector_class=connector_class,
                calls=calls,
                upstream_usd=upstream_usd,
                occurred_at=_parse_occurred_at(entry),
                tool_call_id=_clean_text(entry.get("tool_call_id")),
                request_id=_clean_text(entry.get("request_id")),
                server_id=_clean_text(entry.get("server_id"), 64),
                tool=_clean_text(entry.get("tool"), 255),
                outcome=_clean_text(entry.get("outcome"), 32),
                upstream_cost_micros=upstream_micros,
                billed_cost_micros=billed_micros,
                markup_bps=markup_bps,
            )
        )

    if not validated:
        return 0

    return get_mcp_usage_ingest_port().ingest_mcp_call_usage(validated)
