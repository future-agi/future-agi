"""Honest submit outcomes, compensating cleanup, and queued-run orphan recovery."""

from __future__ import annotations

import socket
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.db import transaction
from django.utils import timezone
from temporalio.exceptions import (
    TimeoutError as TemporalTimeoutError,
)
from temporalio.exceptions import (
    WorkflowAlreadyStartedError,
)
from temporalio.service import RPCError, RPCStatusCode

from simulate.constants.live_view import RunSubmitOutcomeCode
from simulate.models import HostedHarnessJob

logger = structlog.get_logger(__name__)

RUN_NOT_CREATED_DETAIL = (
    "The scheduler was unavailable before your run started. Nothing was charged."
)
ORPHAN_QUEUED_RUN_GRACE = timedelta(minutes=2)
ORPHAN_SWEEP_BATCH_LIMIT = 100

_REFUSED_RPC_STATUS_CODES = frozenset(
    {
        RPCStatusCode.UNAVAILABLE,
        RPCStatusCode.PERMISSION_DENIED,
        RPCStatusCode.UNAUTHENTICATED,
        RPCStatusCode.UNIMPLEMENTED,
        RPCStatusCode.FAILED_PRECONDITION,
        RPCStatusCode.INVALID_ARGUMENT,
        RPCStatusCode.OUT_OF_RANGE,
        RPCStatusCode.NOT_FOUND,
        RPCStatusCode.RESOURCE_EXHAUSTED,
    }
)

_PRE_START_RUNTIME_MARKERS = (
    "failed client connect",
    "temporal sync bridge",
    "connection refused",
    "scheduler unavailable",
    "scheduler is unavailable",
)


def _classify_single_error(exc: BaseException) -> RunSubmitOutcomeCode | None:
    if isinstance(
        exc,
        (
            TimeoutError,
            TemporalTimeoutError,
            WorkflowAlreadyStartedError,
            ConnectionResetError,
            BrokenPipeError,
            ConnectionAbortedError,
        ),
    ):
        return RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED
    if isinstance(exc, RPCError):
        if exc.status in _REFUSED_RPC_STATUS_CODES:
            return RunSubmitOutcomeCode.RUN_NOT_CREATED
        return RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED
    if isinstance(exc, (ConnectionRefusedError, socket.gaierror)):
        return RunSubmitOutcomeCode.RUN_NOT_CREATED
    if isinstance(exc, RuntimeError):
        message = str(exc).lower()
        if any(marker in message for marker in _PRE_START_RUNTIME_MARKERS):
            return RunSubmitOutcomeCode.RUN_NOT_CREATED
    return None


def classify_dispatch_error(exc: BaseException) -> RunSubmitOutcomeCode:
    """Classify a workflow dispatch failure as definite refusal vs unconfirmed outcome.

    Fail safe: any ambiguous or timeout error returns RUN_SUBMIT_UNCONFIRMED so
    committed rows are never deleted when a workflow may already be running.
    """
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        classified = _classify_single_error(current)
        if classified is not None:
            return classified
        current = current.__cause__
    return RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED


def delete_unstarted_run(run: HostedHarnessJob) -> bool:
    """Hard-delete rows created for an unstarted run and release its idempotency key.

    Returns True only when the job remained queued with zero attempts/receipts and was
    removed. Returns False if the run already started or changed state, preserving rows.
    """
    from simulate.models import (
        CallExecution,
        HarnessRunManifest,
        HostedHarnessAttempt,
        HostedHarnessExecution,
        HostedHarnessReceipt,
        TestExecution,
    )
    from simulate.services.harness_agent_versions import advisory_xact_lock
    from simulate.services.hosted_harness import idempotency_lock_name

    with transaction.atomic():
        advisory_xact_lock(idempotency_lock_name(run.organization, run.idempotency_key))
        locked = (
            HostedHarnessJob._base_manager.select_for_update().filter(id=run.id).first()
        )
        if locked is None:
            return True
        if (
            locked.environment_id is None
            or locked.state != HostedHarnessJob.State.QUEUED
            or locked.cancel_requested_at is not None
            or HostedHarnessAttempt._base_manager.filter(job_id=locked.id).exists()
            or HostedHarnessReceipt._base_manager.filter(job_id=locked.id).exists()
        ):
            return False

        test_execution_id = locked.test_execution_id
        HarnessRunManifest._base_manager.filter(job_id=locked.id).delete()
        HostedHarnessExecution._base_manager.filter(job_id=locked.id).delete()
        HostedHarnessJob._base_manager.filter(id=locked.id).delete()
        if test_execution_id is not None:
            CallExecution._base_manager.filter(
                test_execution_id=test_execution_id
            ).delete()
            TestExecution._base_manager.filter(id=test_execution_id).delete()
        return True


def sweep_orphaned_queued_runs(
    *,
    now: datetime | None = None,
    batch_limit: int = ORPHAN_SWEEP_BATCH_LIMIT,
) -> dict[str, int]:
    """Re-dispatch queued simulation runs older than 2 minutes without a workflow."""
    from django.conf import settings

    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_ingress import _public_base_url
    from simulate.services.live_view_flag import live_view_enabled
    from simulate.temporal.client import (
        hosted_harness_gateway_workflow_running,
        start_hosted_harness_gateway_workflow,
    )

    counts = {
        "checked": 0,
        "dispatched": 0,
        "already_running": 0,
        "skipped": 0,
        "errors": 0,
    }
    global_enabled = bool(getattr(settings, "SIMULATE_LIVE_VIEW_ENABLED", False))
    allowed_org_ids: frozenset[str] = getattr(
        settings, "SIMULATE_LIVE_VIEW_ORG_IDS", frozenset()
    )
    if not global_enabled and not allowed_org_ids:
        return counts

    current_time = now if now is not None else timezone.now()
    cutoff = current_time - ORPHAN_QUEUED_RUN_GRACE
    candidate_qs = HostedHarnessJob.no_workspace_objects.filter(
        state=HostedHarnessJob.State.QUEUED,
        environment_id__isnull=False,
        test_execution_id__isnull=False,
        cancel_requested_at__isnull=True,
        updated_at__lte=cutoff,
    )
    if not global_enabled:
        candidate_qs = candidate_qs.filter(organization_id__in=allowed_org_ids)
    candidate_ids = list(
        candidate_qs.order_by("updated_at", "id").values_list("id", flat=True)[
            :batch_limit
        ]
    )
    if not candidate_ids:
        return counts

    try:
        base_url = _public_base_url(None)
    except HostedHarnessError:
        logger.warning(
            "queued_harness_run_sweep_skipped_no_public_base_url",
            candidates=len(candidate_ids),
        )
        return counts

    for job_id in candidate_ids:
        counts["checked"] += 1
        try:
            if hosted_harness_gateway_workflow_running(str(job_id)):
                counts["already_running"] += 1
                continue

            retry_cfg: dict[str, Any] | None = None
            with transaction.atomic():
                locked = (
                    HostedHarnessJob.no_workspace_objects.select_for_update(
                        skip_locked=True
                    )
                    .filter(
                        id=job_id,
                        state=HostedHarnessJob.State.QUEUED,
                        environment_id__isnull=False,
                        test_execution_id__isnull=False,
                        cancel_requested_at__isnull=True,
                        updated_at__lte=cutoff,
                    )
                    .first()
                )
                if locked is not None and live_view_enabled(org=locked.organization_id):
                    payload_retry = (locked.payload or {}).get("retry")
                    if isinstance(payload_retry, dict):
                        retry_cfg = dict(payload_retry)

            if retry_cfg is None:
                counts["skipped"] += 1
                continue

            start_hosted_harness_gateway_workflow(
                str(job_id),
                base_url,
                retry_cfg["max_infrastructure_attempts"],
                retry_cfg["initial_backoff_seconds"],
                retry_cfg["max_backoff_seconds"],
            )
            counts["dispatched"] += 1
            logger.warning(
                "queued_harness_run_orphan_redispatched",
                job_id=str(job_id),
            )
        except Exception:
            counts["errors"] += 1
            logger.exception(
                "queued_harness_run_sweep_failed",
                job_id=str(job_id),
            )

    return counts
