"""Audit reconciliation task for MCP approvals.

Scheduled every minute via Temporal schedule ``agentcc-mcp-approvals-reconcile``
(``tfc/temporal/schedules/agentcc_mcp_approvals.py``), and also triggered on
Approvals list and decision requests. A missed retention window cannot be
reconstructed; Redis remains authority.
"""

import structlog
from celery import shared_task

from agentcc.models import AgentccMCPApproval, AgentccOrgConfig
from agentcc.services.approval_store import NO_STORE_CODE, approval_store
from agentcc.services.mcp_approval_audit import expire_audit, reconcile_organization
from agentcc.services.mcp_approval_client import (
    MCPApprovalClient,
    MCPApprovalsDisabled,
    MCPApprovalsUnavailable,
)

logger = structlog.get_logger(__name__)


@shared_task(name="agentcc.reconcile_mcp_approvals")
def reconcile_mcp_approvals():
    from accounts.models import Organization

    # Include retired configs with live audit rows so a config change cannot
    # prevent consumption/expiry reconciliation. No person/key is fabricated.
    ids = set(
        AgentccOrgConfig.objects.filter(is_active=True, deleted=False).values_list(
            "organization_id", flat=True
        )
    )
    ids.update(
        AgentccMCPApproval.objects.exclude(status="expired").values_list(
            "organization_id", flat=True
        )
    )
    count, failures, skipped = 0, 0, 0
    disabled_reason: str | None = None
    store_checked = False
    store_configured: bool | None = None
    client = MCPApprovalClient()
    for organization in Organization.objects.filter(pk__in=ids).iterator():
        if disabled_reason is not None:
            # Every organization shares one gateway: once it answers that it
            # serves no approval route or has no approval store configured, none
            # can be reconciled this run.
            skipped += 1
            continue
        try:
            reconcile_organization(organization, client)
            count += 1
        except MCPApprovalsDisabled:
            # MCP is off on the gateway: nothing to reconcile, not a failure.
            disabled_reason = MCPApprovalsDisabled.reason
            skipped += 1
        except MCPApprovalsUnavailable:
            # A gateway started without Redis (admission_cap_ledger == "absent",
            # e.g. Standalone) has no approval store, so nothing can be
            # reconciled there. A gateway with Redis whose store is failing
            # (approval_store() is True or None) still counts as a failure so
            # genuine outages stay loud.
            if not store_checked:
                store_configured = approval_store()
                store_checked = True
            if store_configured is False:
                disabled_reason = NO_STORE_CODE
                skipped += 1
            else:
                failures += 1
                logger.warning(
                    "mcp_approval_reconciliation_failed",
                    organization_id=str(organization.pk),
                )
        except Exception:  # noqa: BLE001 - boundary exception handling
            # Do not log HTTP error bodies, opaque ids or principal material.
            failures += 1
            logger.warning(
                "mcp_approval_reconciliation_failed",
                organization_id=str(organization.pk),
            )
    # Local logical expiry needs no gateway, so it runs with MCP off too.
    expire_audit()
    if disabled_reason is not None:
        logger.info(
            "mcp_approval_reconciliation_skipped",
            reason=disabled_reason,
            organizations=skipped,
        )
    if failures:
        raise RuntimeError(
            f"Approval audit reconciliation failed for {failures} organizations"
        )
    if disabled_reason is not None:
        return {
            "enabled": False,
            "reason": disabled_reason,
            "organizations": count,
            "skipped": skipped,
        }
    return {"enabled": True, "organizations": count}
