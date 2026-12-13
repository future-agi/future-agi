"""Managed-credit schedules for the agentcc gateway.

Managed-credit and managed-reservation schedules, side by side:

- the settlement drain (every 30 s): the gateway's outboxes into the ledger;
- the push sweep (every 60 s): ``sweep_unacked_pushes`` re-requests the granted
  push of every account whose gateway ack is behind its version;
- the R4 gateway reconciler (hourly): ``reconcile.check_gateway`` runs I5, I6
  and I11 for each managed-credit account;
- the settled-entries publication (every 5 min): ``publish_backlogs`` publishes
  each provisioned consumer's backlog when ``agentcc.services.settled_entries``
  is shipped in this build.

A build without the ledger or settled-entries module skips each activity cleanly
with a structured warning and never schedules an unshipped module (OME-2632).
"""

from __future__ import annotations

import importlib.util

import structlog
from django.db.models import F

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = structlog.get_logger(__name__)

RECONCILE_BATCH = 500


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _is_expected_missing_import(exc: ImportError, *prefixes: str) -> bool:
    missing = getattr(exc, "name", None) or ""
    if not missing:
        return True
    return any(
        missing == prefix or missing.startswith(f"{prefix}.") for prefix in prefixes
    )


def _skipped(dependency: str) -> dict:
    logger.warning(
        "managed_ledger_schedule_skipped",
        dependency=dependency,
        reason="ledger_dependency_unavailable",
    )
    return {}


@temporal_activity(time_limit=120, queue="default")
def drain_managed_settlements_activity():
    """Settle the gateway's managed-credit outboxes into the ledger."""
    try:
        from ee.usage.services.managed_settlement import drain_managed_settlements
    except ImportError as exc:
        if not _is_expected_missing_import(
            exc, "ee.usage.services.managed_settlement", "ee.usage"
        ):
            raise
        logger.warning(
            "managed_settlement_drain_skipped",
            dependency="ee.usage.services.managed_settlement",
            reason="settlement_dependency_unavailable",
        )
        return {}
    return drain_managed_settlements()


@temporal_activity(time_limit=120, queue="default")
def sweep_unacked_pushes_activity():
    """Re-request the granted push of every account the gateway has not acked."""
    try:
        from ee.usage.services.managed_credits import sweep_unacked_pushes
    except ImportError as exc:
        if not _is_expected_missing_import(
            exc, "ee.usage.services.managed_credits", "ee.usage"
        ):
            raise
        return _skipped("ee.usage.services.managed_credits")
    return {"swept": sweep_unacked_pushes()}


@temporal_activity(time_limit=900, queue="default")
def reconcile_managed_gateway_activity():
    """R4: I5, I6 and I11 for each managed-credit account against the gateway."""
    try:
        from ee.usage.models.managed_credits import ManagedCreditAccount
        from ee.usage.services.reconcile import check_gateway
    except ImportError as exc:
        if not _is_expected_missing_import(
            exc,
            "ee.usage.models.managed_credits",
            "ee.usage.services.reconcile",
            "ee.usage",
        ):
            raise
        return _skipped("ee.usage.services.reconcile")
    from django.utils import timezone

    counts = {"orgs": 0, "failed": 0, "errors": 0}
    accounts = ManagedCreditAccount.objects.select_related("organization").order_by(
        F("last_reconciled_at").asc(nulls_first=True), "organization_id"
    )[:RECONCILE_BATCH]
    for account in accounts:
        org = account.organization
        try:
            results = check_gateway(org)
        except Exception:  # noqa: BLE001 - isolate one org failure so others still reconcile
            logger.exception("managed_gateway_reconcile_failed", org_id=str(org.pk))
            counts["errors"] += 1
            continue
        counts["orgs"] += 1
        if not all(result.ok for result in results):
            counts["failed"] += 1
        ManagedCreditAccount.objects.filter(pk=account.pk).update(
            last_reconciled_at=timezone.now()
        )
    logger.info("managed_gateway_reconcile_completed", **counts)
    return counts


@temporal_activity(time_limit=900, queue="default")
def reconcile_managed_reservations_activity():
    """Recover dispatch outcomes from durable spend/void receipts every 15 min."""
    try:
        from ee.usage.services.gateway_metered_ledger import (
            reconcile_managed_reservations,
        )
    except ImportError as exc:
        if not _is_expected_missing_import(
            exc, "ee.usage.services.gateway_metered_ledger", "ee.usage"
        ):
            raise
        return _skipped("ee.usage.services.gateway_metered_ledger")
    return reconcile_managed_reservations()


@temporal_activity(time_limit=600, queue="default")
def publish_settled_entries_backlog_activity():
    """FA-8a: publish each settled-entries consumer's backlog, late rows included."""
    try:
        from agentcc.services.settled_entries import (
            LedgerUnavailable,
            publish_backlogs,
        )
    except ImportError as exc:
        if not _is_expected_missing_import(
            exc,
            "agentcc.services.settled_entries",
            "ee.usage.services.managed_credits",
        ):
            raise
        return _skipped("agentcc.services.settled_entries")

    try:
        return publish_backlogs()
    except LedgerUnavailable:
        return _skipped("ee.usage.services.managed_credits")


def build_agentcc_managed_schedules() -> list[ScheduleConfig]:
    """Build managed-credit schedules only for modules shipped in this build."""
    schedules: list[ScheduleConfig] = []
    if _module_available("ee.usage.services.gateway_metered_ledger"):
        schedules.append(
            ScheduleConfig(
                schedule_id="agentcc-managed-reservations-reconcile",
                activity_name="reconcile_managed_reservations_activity",
                interval_seconds=900,
                catchup_window_seconds=3600,
                queue="default",
                description="Recover managed reservations from durable spend and void receipts (every 15 min)",
            )
        )
    if _module_available("ee.usage.services.managed_settlement"):
        schedules.append(
            ScheduleConfig(
                schedule_id="agentcc-managed-settlement-drain",
                activity_name="drain_managed_settlements_activity",
                interval_seconds=30,
                queue="default",
                description=(
                    "Settle gateway managed-credit outboxes into the ledger and re-push "
                    "accounts the gateway lost (every 30 s)"
                ),
            )
        )
    if _module_available("ee.usage.services.managed_credits"):
        schedules.append(
            ScheduleConfig(
                schedule_id="agentcc-managed-push-sweep",
                activity_name="sweep_unacked_pushes_activity",
                interval_seconds=60,
                queue="default",
                description=(
                    "Re-request the granted push of managed-credit accounts the gateway "
                    "has not acknowledged (every 60 s)"
                ),
            )
        )
    if _module_available("agentcc.services.settled_entries"):
        schedules.append(
            ScheduleConfig(
                schedule_id="agentcc-settled-entries-publish",
                activity_name="publish_settled_entries_backlog_activity",
                interval_seconds=300,
                queue="default",
                description=(
                    "Publish settled entries for every provisioned consumer, including "
                    "rows that committed late (every 5 min)"
                ),
            )
        )
    if _module_available("ee.usage.services.reconcile"):
        schedules.append(
            ScheduleConfig(
                schedule_id="agentcc-managed-gateway-reconcile",
                activity_name="reconcile_managed_gateway_activity",
                interval_seconds=3600,
                catchup_window_seconds=6 * 3600,
                queue="default",
                description=(
                    "R4: reconcile each managed-credit account with the gateway "
                    "(I5, I6, I11; hourly)"
                ),
            )
        )
    return schedules


AGENTCC_MANAGED_SCHEDULES: list[ScheduleConfig] = build_agentcc_managed_schedules()
