from __future__ import annotations

import structlog
from temporalio.common import WorkflowIDConflictPolicy

from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=150, max_retries=30, retry_delay=15, queue="default")
def confirm_hosted_harness_provider_cancel(job_id: str) -> dict:
    from django.utils import timezone

    from simulate.models import HostedHarnessJob
    from simulate.services.harness_cancel import (
        PROVIDER_CHECK_WINDOW,
        Confirmation,
        ProviderCalls,
        ProviderCallsActive,
        check_memory,
        forget_check,
        provider_calls,
        record_confirmation,
        remember_check,
        stop_pending,
        unchecked_confirmation,
    )

    job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
    if job.cancel_confirmed_by in (
        Confirmation.SANDBOX_ABSENT,
        Confirmation.PROVIDER_CALL_ENDED,
    ):
        return {"job_id": job_id, "confirmed": True}
    if not stop_pending(job):
        logger.info("hosted_harness_cancel_check_skipped", job_id=job_id)
        return {"job_id": job_id, "confirmed": False}
    outcome = provider_calls(job)
    if outcome is ProviderCalls.ENDED:
        record_confirmation(job.id, Confirmation.PROVIDER_CALL_ENDED)
        forget_check(job)
        return {"job_id": job_id, "confirmed": True}
    if outcome is ProviderCalls.ACTIVE:
        remember_check(job, answered=str(outcome))
    if outcome in (
        ProviderCalls.ACTIVE,
        ProviderCalls.UNREACHABLE,
        ProviderCalls.RATE_LIMITED,
    ):
        requested = job.cancel_requested_at
        if requested and timezone.now() - requested < PROVIDER_CHECK_WINDOW:
            raise ProviderCallsActive(job_id)
        open_call = (
            outcome is ProviderCalls.ACTIVE
            or check_memory(job).get("answered") == ProviderCalls.ACTIVE
        )
        record_confirmation(
            job.id,
            Confirmation.PROVIDER_CALL_OPEN
            if open_call
            else Confirmation.PROVIDER_UNCHECKED,
        )
    else:
        record_confirmation(job.id, unchecked_confirmation(outcome))
    forget_check(job)
    logger.info(
        "hosted_harness_cancel_provider_unconfirmed", job_id=job_id, outcome=outcome
    )
    return {"job_id": job_id, "confirmed": False}


def schedule_provider_call_check(job_id: str) -> bool:
    try:
        confirm_hosted_harness_provider_cancel.apply_async(
            args=[job_id],
            task_id=f"hosted-harness-cancel-confirm-{job_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=30,
        )
    except Exception:
        logger.error(
            "hosted_harness_cancel_confirm_not_scheduled", job_id=job_id, exc_info=True
        )
        return False
    return True


def run_deferred_cancel_hosted_harness_job(
    job_id: str, reason: str = "user_canceled"
) -> dict:
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_cancel import (
        cleanup_retry_exhausted_for_job,
        record_overdue_cleanup_failure_for_job,
    )
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

    job = HostedHarnessJob.no_workspace_objects.select_related("organization").get(
        id=job_id
    )
    if job.state in (
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    ):
        return {"job_id": job_id, "state": job.state, "deferred": False, "done": True}
    if job.cancel_requested_at is None:
        return {"job_id": job_id, "state": job.state, "deferred": False, "done": True}
    try:
        cancel_hosted_harness_gateway_workflow(job_id)
        return {"job_id": job_id, "state": job.state, "signaled": True, "done": True}
    except Exception:
        logger.warning(
            "hosted_harness_deferred_cancel_signal_failed",
            job_id=job_id,
            exc_info=True,
        )
    try:
        canceled = HostedHarnessGateway(require_provider=False).cancel(
            job, reason=reason, await_seal=True
        )
        return {
            "job_id": job_id,
            "state": canceled.state,
            "signaled": False,
            "done": True,
        }
    except Exception:
        logger.warning(
            "hosted_harness_deferred_cancel_cleanup_pending",
            job_id=job_id,
            exc_info=True,
        )
        record_overdue_cleanup_failure_for_job(job_id)
        exhausted = cleanup_retry_exhausted_for_job(job_id)
        return {
            "job_id": job_id,
            "state": (
                HostedHarnessJob.State.CANCELED
                if exhausted
                else HostedHarnessJob.State.CLEANING_UP
            ),
            "signaled": False,
            "done": exhausted,
            "exhausted": exhausted,
        }


@temporal_activity(
    time_limit=240, max_retries=0, retry_delay=15, queue="simulation_runner"
)
def deferred_cancel_hosted_harness_job(
    job_id: str, reason: str = "user_canceled"
) -> dict:
    return run_deferred_cancel_hosted_harness_job(job_id, reason=reason)


def schedule_deferred_harness_cancel(
    job_id: str, reason: str = "user_canceled"
) -> bool:
    from simulate.temporal.client import start_deferred_hosted_harness_cancel_workflow

    try:
        start_deferred_hosted_harness_cancel_workflow(job_id, reason=reason)
    except Exception:
        logger.error(
            "hosted_harness_deferred_cancel_not_scheduled",
            job_id=job_id,
            exc_info=True,
        )
        return False
    return True


@temporal_activity(time_limit=60, max_retries=10, retry_delay=15, queue="default")
def retry_hosted_harness_phone_hangup(job_id: str) -> dict:
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_cancel import (
        Confirmation,
        confirm_cancel,
        stop_pending,
    )
    from simulate.services.phone_telephony import cleanup_hosted_phone_rooms

    job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
    if job.cancel_confirmed_by in (
        Confirmation.SANDBOX_ABSENT,
        Confirmation.PROVIDER_CALL_ENDED,
    ):
        return {"job_id": job_id, "confirmed": True}
    if not stop_pending(job):
        logger.info("hosted_harness_phone_hangup_retry_skipped", job_id=job_id)
        return {"job_id": job_id, "confirmed": False}
    cleanup_hosted_phone_rooms(job)
    confirm_cancel(job)
    return {"job_id": job_id, "confirmed": True}


def schedule_phone_hangup_retry(job_id: str) -> bool:
    try:
        retry_hosted_harness_phone_hangup.apply_async(
            args=[job_id],
            task_id=f"hosted-harness-phone-hangup-{job_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=30,
        )
    except Exception:
        logger.error(
            "hosted_harness_phone_hangup_retry_not_scheduled",
            job_id=job_id,
            exc_info=True,
        )
        return False
    return True
