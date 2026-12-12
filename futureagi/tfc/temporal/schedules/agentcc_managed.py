"""Temporal schedules for managed gateway credits and reservations."""

from tfc.logging.temporal import get_logger
from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

logger = get_logger(__name__)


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
    except ImportError:
        logger.warning(
            "managed_settlement_drain_skipped",
            dependency="ee.usage.services.managed_settlement",
            reason="settlement_dependency_unavailable",
        )
        return {}
    return drain_managed_settlements()


@temporal_activity(time_limit=120, queue="default")
def sweep_unacked_pushes_activity():
    """Retry credit pushes the gateway has not acknowledged."""
    try:
        from ee.usage.services.managed_credits import sweep_unacked_pushes
    except ImportError:
        return _skipped("ee.usage.services.managed_credits")
    return {"swept": sweep_unacked_pushes()}


@temporal_activity(time_limit=900, queue="default")
def reconcile_managed_reservations_activity():
    """Recover managed reservations from durable spend and void receipts."""
    try:
        from ee.usage.services.gateway_metered_ledger import (
            reconcile_managed_reservations,
        )
    except ImportError:
        return _skipped("ee.usage.services.gateway_metered_ledger")
    return reconcile_managed_reservations()


AGENTCC_MANAGED_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="agentcc-managed-settlement-drain",
        activity_name="drain_managed_settlements_activity",
        interval_seconds=30,
        queue="default",
        description="Settle managed gateway outboxes into the ledger (every 30 s)",
    ),
    ScheduleConfig(
        schedule_id="agentcc-managed-push-sweep",
        activity_name="sweep_unacked_pushes_activity",
        interval_seconds=60,
        queue="default",
        description="Retry unacknowledged managed-credit pushes (every 60 s)",
    ),
    ScheduleConfig(
        schedule_id="agentcc-managed-reservations-reconcile",
        activity_name="reconcile_managed_reservations_activity",
        interval_seconds=900,
        catchup_window_seconds=3600,
        queue="default",
        description="Reconcile managed reservations with receipts (every 15 min)",
    ),
]
