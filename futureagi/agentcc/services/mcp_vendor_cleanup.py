"""Durable cleanup handles survive consent superseding and transient failures."""

from __future__ import annotations

from collections.abc import Callable
from copy import copy

import structlog
from django.db.models import F
from django.utils import timezone

from agentcc.models.mcp_vendor import AgentccMCPVendorCleanup as Cleanup
from agentcc.models.mcp_vendor import AgentccMCPVendorConnection as Connection
from agentcc.models.mcp_vendor import AgentccMCPVendorReceipt as Receipt
from agentcc.services.mcp_vendor_http import Revocation, VendorUnavailable

logger = structlog.get_logger(__name__)


def remember(row: Connection) -> Cleanup:
    """Persist the current generation's cleanup handles under the binding lock."""
    obligation, _ = Cleanup.objects.get_or_create(
        connection=row,
        consent_generation=row.consent_generation,
        defaults={
            "vendor_account_ref": row.vendor_account_ref,
            "encrypted_session": row.encrypted_session,
        },
    )
    changed = False
    for name in ("vendor_account_ref", "encrypted_session"):
        value = getattr(row, name)
        if value and value != getattr(obligation, name):
            setattr(obligation, name, value)
            changed = True
    if changed:
        obligation.outcome, obligation.reason = "pending", ""
        obligation.version += 1
        obligation.save()
    return obligation


def run(
    row: Connection,
    revoke_one: Callable[..., Revocation],
    *,
    offboard: bool = False,
) -> Revocation:
    """Execute pending vendor cleanup obligations across all consent generations."""
    remember(row)
    all_subjects = offboard and row.binding.vendor == "pipedream"
    if all_subjects:
        for generation in range(1, row.consent_generation):
            Cleanup.objects.get_or_create(connection=row, consent_generation=generation)
    results: list[Revocation] = []
    obligations = row.cleanup_obligations.order_by("consent_generation")
    for obligation in obligations:
        if obligation.outcome != "pending" and not all_subjects:
            results.append(Revocation(obligation.outcome, obligation.reason))
            continue
        snapshot = copy(row)
        snapshot.consent_generation = obligation.consent_generation
        snapshot.vendor_account_ref = obligation.vendor_account_ref
        snapshot.encrypted_session = obligation.encrypted_session
        try:
            result = revoke_one(snapshot, offboard=offboard)
        except (VendorUnavailable, OSError, ValueError, RuntimeError):
            logger.warning(
                "mcp_vendor_cleanup_failed",
                connection_id=str(row.pk),
                generation=obligation.consent_generation,
            )
            result = Revocation("pending", "vendor_unavailable")
        if obligation.in_flight:
            result = Revocation("pending", "lease_incomplete")
        applied = Cleanup.objects.filter(
            pk=obligation.pk, version=obligation.version
        ).update(
            vendor_account_ref=snapshot.vendor_account_ref,
            outcome=result.outcome,
            reason=result.reason,
            version=F("version") + 1,
            updated_at=timezone.now(),
        )
        if not applied:
            result = Revocation("pending", "cleanup_changed")
        Receipt.objects.create(
            connection=row,
            organization_id=row.binding.organization_id,
            connection_ref=row.pk,
            server_id=row.binding.server_id,
            consent_generation=obligation.consent_generation,
            step="generation_cleanup",
            outcome=result.outcome,
            reason=result.reason,
        )
        results.append(result)
    for outcome in ("pending", "unconfirmed"):
        for result in results:
            if result.outcome == outcome:
                return result
    return Revocation("confirmed")
