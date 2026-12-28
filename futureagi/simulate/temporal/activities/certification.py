"""Certification campaign activities (QUEUE_RUNNER / simulation_runner).

Every activity routes and delegates directly to ``simulate.services.certification``
so all domain logic, state transitions, and persistence live in the service layer
(§03) while Temporal handles retries, timeouts, and durable replay.
"""

from __future__ import annotations

from temporalio import activity
from temporalio.exceptions import ApplicationError

from simulate.temporal.activities.hosted_runner import _run_db
from simulate.temporal.types.certification import (
    ACTIVITY_MAX_ATTEMPTS,
    CertificationAdvanceOutput,
    CertificationCampaignInput,
    CertificationCaseInput,
    CertificationCasesOutput,
    CertificationFinalizeOutput,
    CertificationNotifyOutput,
    CertificationPollOutput,
    CertificationReconcileOutput,
    CertificationResultInput,
    CertificationSubmitOutput,
)


def _configuration_refusal(exc: Exception) -> ApplicationError | None:
    """The non-retryable refusal a submission failure is, or None to retry it."""
    from simulate.services.certification import CertificationError
    from simulate.services.harness_usage import usage_limit_error
    from simulate.services.hosted_harness import HostedHarnessError

    if isinstance(exc, CertificationError):
        code = exc.code
        status_code = exc.status_code
        message = exc.message
    else:
        refusal = exc if isinstance(exc, HostedHarnessError) else usage_limit_error(exc)
        if refusal is None or refusal.retryable:
            return None
        code = refusal.code
        status_code = refusal.status_code
        message = refusal.message
    return ApplicationError(
        message,
        {"code": code, "status_code": status_code},
        type="CertificationConfigurationError",
        non_retryable=True,
    )


@activity.defn(name="certification_load_cases")
async def certification_load_cases(
    input: CertificationCampaignInput,
) -> CertificationCasesOutput:
    """Snapshot the campaign's pending cases and mark it running (idempotent)."""
    from simulate.services.certification import load_campaign_cases

    def _load() -> CertificationCasesOutput:
        snap = load_campaign_cases(input.campaign_id)
        return CertificationCasesOutput(
            pending_cases=[CertificationCaseInput(**c) for c in snap["pending_cases"]],
            active_cases=[CertificationCaseInput(**c) for c in snap["active_cases"]],
            max_active_cases=snap["max_active_cases"],
            cancel_requested=snap["cancel_requested"],
        )

    return await _run_db(_load)


@activity.defn(name="certification_submit_case")
async def certification_submit_case(
    input: CertificationCaseInput,
) -> CertificationSubmitOutput:
    """Submit or execute one certification case through its registered runner."""
    from simulate.services.certification import submit_case

    def _submit() -> CertificationSubmitOutput:
        submission = submit_case(input.case_id)
        return CertificationSubmitOutput(
            hosted_harness_job_id=(
                str(submission.job.id) if submission.job is not None else ""
            ),
            settled=bool(submission.settled),
            run_after_build=bool(submission.run_after_build),
        )

    try:
        return await _run_db(_submit)
    except Exception as exc:
        refusal = _configuration_refusal(exc)
        if refusal is None:
            raise
        raise refusal from exc


@activity.defn(name="certification_advance_case")
async def certification_advance_case(
    input: CertificationCaseInput,
) -> CertificationAdvanceOutput:
    """Advance an interactive design or customization case when blocked on user input."""
    from simulate.services.certification import advance_case

    return await _run_db(
        lambda: CertificationAdvanceOutput(advanced=advance_case(input.case_id))
    )


@activity.defn(name="certification_submit_run")
async def certification_submit_run(
    input: CertificationCaseInput,
) -> CertificationSubmitOutput:
    """Freeze the authored scenarios into one idempotent selected child run."""
    from simulate.services.certification import submit_case_run

    def _submit() -> CertificationSubmitOutput:
        try:
            attempt_number = activity.info().attempt
        except RuntimeError:
            attempt_number = 1
        run = submit_case_run(
            input.case_id,
            attempt=attempt_number,
            max_attempts=ACTIVITY_MAX_ATTEMPTS,
        )
        return CertificationSubmitOutput(
            hosted_harness_job_id=str(run.id),
            settled=False,
            run_after_build=False,
        )

    try:
        return await _run_db(_submit)
    except Exception as exc:
        refusal = _configuration_refusal(exc)
        if refusal is None:
            raise
        raise refusal from exc


@activity.defn(name="certification_poll_case")
async def certification_poll_case(
    input: CertificationCaseInput,
) -> CertificationPollOutput:
    """Observe the linked HostedHarnessJob's terminal or parked state (read-only)."""
    from simulate.services.certification import poll_case_job

    def _poll() -> CertificationPollOutput:
        state = poll_case_job(input.case_id)
        return CertificationPollOutput(
            done=bool(state["done"]), job_state=str(state["job_state"])
        )

    return await _run_db(_poll)


@activity.defn(name="certification_reconcile_case")
async def certification_reconcile_case(
    input: CertificationCaseInput,
) -> CertificationReconcileOutput:
    """Run and persist the case's reconciliation checklist."""
    from simulate.services.certification import reconcile_and_persist_case

    def _reconcile() -> CertificationReconcileOutput:
        result = reconcile_and_persist_case(
            input.case_id, expected_terminal=input.expected_terminal
        )
        return CertificationReconcileOutput(
            ok=result["ok"],
            missing=result["missing"],
            failure_class=result["failure_class"],
        )

    return await _run_db(_reconcile)


@activity.defn(name="certification_record_case_result")
async def certification_record_case_result(
    input: CertificationResultInput,
) -> None:
    """Apply one replay-safe terminal case transition and derive counters."""
    from simulate.services.certification import record_case_result

    await _run_db(
        lambda: record_case_result(
            input.case_id,
            outcome=input.outcome,
            failure_class=input.failure_class,
            failure_detail=input.failure_detail,
        )
    )


@activity.defn(name="certification_deliver_notifications")
async def certification_deliver_notifications(
    input: CertificationCampaignInput,
) -> CertificationNotifyOutput:
    """Attempt delivery of pending outbox rows; retries transient webhook failures."""
    from simulate.services.certification import deliver_campaign_notifications

    def _deliver() -> CertificationNotifyOutput:
        counts = deliver_campaign_notifications(input.campaign_id)
        if counts.get("retryable_failed", 0) > 0:
            raise RuntimeError("transient_certification_slack_delivery_failure")
        return CertificationNotifyOutput(
            delivered=counts["delivered"],
            failed=counts["failed"],
            skipped=counts["skipped"],
        )

    return await _run_db(_deliver)


@activity.defn(name="certification_cancel_case")
async def certification_cancel_case(input: CertificationCaseInput) -> None:
    """Cancel a running or parked case's hosted job cleanly."""
    from simulate.services.certification import cancel_case_job

    await _run_db(lambda: cancel_case_job(input.case_id))


@activity.defn(name="certification_finalize_campaign")
async def certification_finalize_campaign(
    input: CertificationCampaignInput,
) -> CertificationFinalizeOutput:
    """Set terminal campaign state, summary result, final notification."""
    from simulate.services.certification import finalize_campaign

    def _finalize() -> CertificationFinalizeOutput:
        result = finalize_campaign(input.campaign_id)
        return CertificationFinalizeOutput(
            state=str(result["state"]),
            cases_completed=int(result["cases_completed"]),
            cases_failed=int(result["cases_failed"]),
        )

    return await _run_db(_finalize)
