"""EE Billing V2 adapter for gateway ``kind=mcp_call`` usage ingestion.

Delegates to Cloud ``ee.cloud.billing.v2_usage_ingest.ingest_v2_usage_events``
when the Cloud overlay is installed. When running shippable EE without the
Cloud overlay, persists idempotent ``UsageEventLog`` and ``UsageSummary`` rows
using the exact same org-namespaced UUIDv5 keys and existing catalog constants.
"""

from __future__ import annotations

import importlib
from collections import defaultdict
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid5

import structlog
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from agentcc.services.managed_tool_pricing import (
    BYO_EXECUTION_FEE_MICROS,
    DEFAULT_MANAGED_TOOL_MARKUP_BPS,
    MANAGED_EXECUTION_FEE_MICROS,
)
from agentcc.services.mcp_usage_registry import (
    MCPCallUsageRecord,
    register_mcp_usage_ingest_port,
)
from ee.usage.deployment import DeploymentMode
from ee.usage.models.usage import UsageEventLog, UsageSummary
from ee.usage.schemas.event_types import V2BillingEventType

logger = structlog.get_logger(__name__)

_MANAGED_CONNECTOR_CLASSES = frozenset({"managed", "managed_oauth", "oauth"})
_SKIPPED_CONNECTOR_CLASSES = frozenset({"platform", "internal"})
_UPSTREAM_PASSTHROUGH_DIMENSION = "paid_tool_upstream_usd"


def _deterministic_v2_event_id(org_id: str, idempotency_key: str, suffix: str) -> UUID:
    """Match Cloud ``v2_usage_ingest._deterministic_event_uuid`` org-scoped key."""
    seed = f"fagi:v2:usage:caller:{org_id}:{idempotency_key}:{suffix}"
    return uuid5(NAMESPACE_URL, seed)


def _load_cloud_v2_ingest() -> Callable[..., dict[str, object]] | None:
    """Return Cloud ``ingest_v2_usage_events`` when ``ee.cloud`` is installed."""
    try:
        mod = importlib.import_module("ee.cloud.billing.v2_usage_ingest")
    except ModuleNotFoundError as exc:
        missing = getattr(exc, "name", None) or ""
        if missing == "ee.cloud" or missing.startswith("ee.cloud."):
            return None
        raise
    fn = getattr(mod, "ingest_v2_usage_events", None)
    if not callable(fn):
        return None
    return cast(Callable[..., dict[str, object]], fn)


def _record_properties(
    rec: MCPCallUsageRecord, *, is_managed: bool
) -> dict[str, object]:
    exec_fee_micros = (
        MANAGED_EXECUTION_FEE_MICROS if is_managed else BYO_EXECUTION_FEE_MICROS
    )
    props: dict[str, object] = {
        "source_kind": "mcp_call",
        "connector_class": rec.connector_class,
        "execution_fee_micros": exec_fee_micros,
        "managed_tool_markup_bps": DEFAULT_MANAGED_TOOL_MARKUP_BPS,
    }
    if rec.tool_call_id:
        props["tool_call_id"] = rec.tool_call_id
    if rec.request_id:
        props["request_id"] = rec.request_id
    if rec.server_id:
        props["server_id"] = rec.server_id
    if rec.tool:
        props["tool"] = rec.tool
    if rec.outcome:
        props["outcome"] = rec.outcome
    return props


def _effective_upstream_usd(rec: MCPCallUsageRecord, *, is_managed: bool) -> Decimal:
    """Return upstream pass-through USD for V2 usage ingestion.

    Managed connector calls already settle upstream vendor cost on the
    ``tool_call`` path via ``tool_credit_settlement`` (scoped credits and
    managed-credit wallet). Suppress pass-through here so managed calls are
    charged only the execution-fee meter and never double-charged on the
    invoiced ``paid_tool_upstream_usd`` meter.
    """
    return Decimal("0") if is_managed else rec.upstream_usd


def _to_cloud_v2_event(rec: MCPCallUsageRecord) -> dict[str, object]:
    is_managed = rec.connector_class in _MANAGED_CONNECTOR_CLASSES
    upstream_usd = _effective_upstream_usd(rec, is_managed=is_managed)
    return {
        "org_id": str(rec.organization_id),
        "idempotency_key": rec.idempotency_key,
        "kind": "mcp_call",
        "connector_class": rec.connector_class,
        "calls": rec.calls,
        "upstream_usd": str(upstream_usd),
        "timestamp": rec.occurred_at,
        "properties": _record_properties(rec, is_managed=is_managed),
    }


def _ingest_local_ee(records: Sequence[MCPCallUsageRecord]) -> int:
    """Persist idempotent V2 MCP usage rows directly into ``ee.usage`` tables."""
    accepted = 0
    deltas: defaultdict[tuple[UUID, str, str], Decimal] = defaultdict(
        lambda: Decimal("0")
    )
    now = timezone.now()

    with transaction.atomic():
        for rec in records:
            if rec.connector_class in _SKIPPED_CONNECTOR_CLASSES:
                continue
            org_id_str = str(rec.organization_id)
            period = rec.occurred_at.strftime("%Y-%m")
            is_managed = rec.connector_class in _MANAGED_CONNECTOR_CLASSES
            exec_dim = (
                V2BillingEventType.MCP_MANAGED_CALLS.value
                if is_managed
                else V2BillingEventType.MCP_BYO_CALLS.value
            )
            props = _record_properties(rec, is_managed=is_managed)

            if rec.calls > 0:
                call_amount = Decimal(rec.calls)
                call_event_id = _deterministic_v2_event_id(
                    org_id_str, rec.idempotency_key, "mcp_calls"
                )
                _, created = UsageEventLog.objects.get_or_create(
                    event_id=call_event_id,
                    defaults={
                        "organization_id": rec.organization_id,
                        "event_type": exec_dim,
                        "dimension": exec_dim,
                        "amount_raw": call_amount,
                        "amount_display": call_amount,
                        "period": period,
                        "timestamp": rec.occurred_at,
                        "properties": props,
                        "status": "success",
                    },
                )
                if created:
                    accepted += 1
                    deltas[(rec.organization_id, exec_dim, period)] += call_amount

            upstream_usd = _effective_upstream_usd(rec, is_managed=is_managed)
            if upstream_usd > Decimal("0"):
                upstream_event_id = _deterministic_v2_event_id(
                    org_id_str, rec.idempotency_key, "paid_tool_upstream"
                )
                _, created = UsageEventLog.objects.get_or_create(
                    event_id=upstream_event_id,
                    defaults={
                        "organization_id": rec.organization_id,
                        "event_type": _UPSTREAM_PASSTHROUGH_DIMENSION,
                        "dimension": _UPSTREAM_PASSTHROUGH_DIMENSION,
                        "amount_raw": upstream_usd,
                        "amount_display": upstream_usd,
                        "period": period,
                        "timestamp": rec.occurred_at,
                        "properties": props,
                        "status": "success",
                    },
                )
                if created:
                    accepted += 1
                    deltas[
                        (rec.organization_id, _UPSTREAM_PASSTHROUGH_DIMENSION, period)
                    ] += upstream_usd

        for (org_id, dimension, period), delta in sorted(
            deltas.items(), key=lambda item: (str(item[0][0]), item[0][1], item[0][2])
        ):
            updated = UsageSummary.objects.filter(
                organization_id=org_id,
                dimension=dimension,
                period=period,
                deleted=False,
            ).update(
                total_usage_raw=F("total_usage_raw") + delta,
                total_usage=F("total_usage") + delta,
                last_flushed_at=now,
            )
            if not updated:
                try:
                    with transaction.atomic():
                        UsageSummary.objects.create(
                            organization_id=org_id,
                            dimension=dimension,
                            period=period,
                            total_usage_raw=delta,
                            total_usage=delta,
                            last_flushed_at=now,
                        )
                except IntegrityError:
                    UsageSummary.objects.filter(
                        organization_id=org_id,
                        dimension=dimension,
                        period=period,
                        deleted=False,
                    ).update(
                        total_usage_raw=F("total_usage_raw") + delta,
                        total_usage=F("total_usage") + delta,
                        last_flushed_at=now,
                    )

    return accepted


class EEMCPUsageIngestPort:
    """Enterprise implementation of ``MCPUsageIngestPort``."""

    def ingest_mcp_call_usage(self, records: Sequence[MCPCallUsageRecord]) -> int:
        """Ingest validated MCP usage records into Cloud V2 or local EE usage."""
        if not records or DeploymentMode.is_oss():
            return 0
        cloud_ingest = _load_cloud_v2_ingest()
        if cloud_ingest is not None:
            payload = [_to_cloud_v2_event(rec) for rec in records]
            result = cloud_ingest(payload)
            errors = result.get("errors") if isinstance(result, dict) else None
            if errors:
                logger.warning(
                    "mcp_call_v2_ingest_partial_errors",
                    error_count=len(errors) if isinstance(errors, list) else 1,
                )
            accepted = result.get("accepted", 0) if isinstance(result, dict) else 0
            return int(accepted) if isinstance(accepted, (int, float)) else 0
        return _ingest_local_ee(records)


def register_mcp_usage_ingest_port_ee() -> None:
    """Register the EE MCP usage ingestion port with ``agentcc``."""
    register_mcp_usage_ingest_port(EEMCPUsageIngestPort())
