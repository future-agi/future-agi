"""Seal hosted harness usage on the backend once a sandbox is gone."""

from __future__ import annotations

from datetime import timedelta

import structlog
from django.db import transaction
from django.utils import timezone
from temporalio.common import WorkflowIDConflictPolicy

from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)

_SWEEP_LOOKBACK = timedelta(days=7)
_SWEEP_GRACE = timedelta(minutes=10)
_SWEEP_BATCH_LIMIT = 200
# How long a seal waits for unsent sandbox usage. Well inside the sweep's lookback, so
# usage that can never be sent does not leave the run's cost open for ever.
_UNSENT_USAGE_WAIT = timedelta(days=1)


@temporal_activity(time_limit=300, max_retries=10, retry_delay=30, queue="default")
def seal_hosted_harness_usage(attempt_id: str) -> dict:
    """Replay one attempt's usage onto the billing rails and mark its cleanup receipt."""
    from simulate.models import HostedHarnessAttempt, HostedHarnessCleanupReceipt
    from simulate.services.harness_usage import (
        finalize_run_cost,
        flush_pending_sandbox_runtime_events,
        has_unsent_sandbox_runtime,
        replay_harness_usage,
    )

    attempt = HostedHarnessAttempt.no_workspace_objects.get(id=attempt_id)
    from simulate.services.harness_authoring_meter import revoke_attempt_keys

    revoke_attempt_keys(attempt_id)
    with transaction.atomic():
        receipt = (
            HostedHarnessCleanupReceipt.no_workspace_objects.select_for_update().get(
                attempt_id=attempt.id
            )
        )
        # Before the report: while Redis is away every replay adds the report's events to
        # this worker's bounded queue of unsent usage again, and a full queue drops usage.
        flush_pending_sandbox_runtime_events(attempt.id)
        now = timezone.now()
        wait = (
            has_unsent_sandbox_runtime(attempt.id)
            and now - receipt.created_at < _UNSENT_USAGE_WAIT
        )
        if not wait:
            replay_harness_usage(attempt)
            details = dict(receipt.details)
            details["usage_sealed_at"] = now.isoformat()
            receipt.details = details
            receipt.save(update_fields=["details", "updated_at"])
    if wait:
        # Outside the transaction, so what was sent stays recorded. The retries and then
        # the sweep seal again; each interval keeps its event ids.
        raise RuntimeError(f"sandbox usage of attempt {attempt.id} is not sent yet")
    if has_unsent_sandbox_runtime(attempt.id):
        logger.error(
            "hosted_harness_usage_sealed_with_unsent_sandbox_runtime",
            attempt_id=str(attempt.id),
        )
    finalize_run_cost(attempt.job_id)
    return {"attempt_id": str(attempt.id), "sealed": True}


def schedule_usage_seal(attempt_id: str) -> bool:
    """Enqueue the seal for one attempt; a seal already queued for it is reused."""
    try:
        seal_hosted_harness_usage.apply_async(
            args=[attempt_id],
            task_id=f"hosted-harness-usage-seal-{attempt_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=30,
        )
    except Exception:
        # Never raise into cleanup: the sweep re-enqueues an unsealed receipt.
        logger.error("hosted_harness_usage_seal_not_scheduled", attempt_id=attempt_id)
        return False
    return True


@temporal_activity(time_limit=300, max_retries=0, queue="default")
def seal_unsealed_hosted_harness_usage() -> dict[str, int]:
    """Re-enqueue the seal for cleanup receipts whose seal never ran."""
    from simulate.models import HostedHarnessCleanupReceipt
    from simulate.services.harness_authoring_meter import sweep_meter

    sweep_meter()

    now = timezone.now()
    attempt_ids = list(
        HostedHarnessCleanupReceipt.no_workspace_objects.filter(
            verified_absent=True,
            created_at__gte=now - _SWEEP_LOOKBACK,
            created_at__lte=now - _SWEEP_GRACE,
            details__usage_sealed_at__isnull=True,
        )
        .order_by("created_at")
        .values_list("attempt_id", flat=True)[:_SWEEP_BATCH_LIMIT]
    )
    scheduled = sum(schedule_usage_seal(str(attempt_id)) for attempt_id in attempt_ids)
    counts = {"scanned": len(attempt_ids), "scheduled": scheduled}
    if attempt_ids:
        logger.info("hosted_harness_usage_seal_sweep", **counts)
    return counts


@temporal_activity(time_limit=300, max_retries=10, retry_delay=30, queue="default")
def bill_hosted_harness_builder_turn(
    conversation_id: str, payload: dict, lease_scope: str = ""
) -> dict:
    """Retry billing one builder chat turn after an inline on_commit failure.

    ``lease_scope`` is the lease that ran the turn, so a turn the gateway meters is not
    billed again from the guest's ledger. Retries queued before it was passed carry none.
    """
    from simulate.services.harness_usage import bill_builder_turn

    bill_builder_turn(
        conversation_id, payload, lease_scope=lease_scope, raise_on_error=True
    )
    return {"conversation_id": conversation_id, "billed": True}


def schedule_builder_turn_billing(
    conversation_id: str, payload: dict, *, lease_scope: str = ""
) -> bool:
    """Enqueue durable billing retry for one builder turn; duplicates coalesce by command."""
    command_id = payload.get("command_message_id")
    if not command_id:
        return False
    try:
        bill_hosted_harness_builder_turn.apply_async(
            args=[conversation_id, payload, lease_scope],
            task_id=f"hosted-harness-builder-turn-bill-{command_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=30,
        )
    except Exception:  # noqa: BLE001 - best-effort enqueue; replay also retries billing
        logger.error(
            "hosted_harness_builder_turn_bill_not_scheduled",
            conversation_id=conversation_id,
            command_message_id=str(command_id),
        )
        return False
    return True
