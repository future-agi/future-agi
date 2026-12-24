from __future__ import annotations

from datetime import timedelta
from typing import cast

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.certification import (
    ACTIVITY_MAX_ATTEMPTS,
    CertificationAdvanceOutput,
    CertificationCaseInput,
    CertificationPollOutput,
    CertificationReconcileOutput,
    CertificationResultInput,
    CertificationSubmitOutput,
)

_CASE_POLL_SECONDS = 300
_CANCEL_POLL_SECONDS = 15

_ACTIVITY_RETRY = RetryPolicy(
    maximum_attempts=ACTIVITY_MAX_ATTEMPTS,
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=15),
)


@workflow.defn
class CertificationCaseWorkflow:
    """Run one certification case in its own bounded Temporal history."""

    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    async def _try_cancel_job(self, input: CertificationCaseInput) -> None:
        try:
            await workflow.execute_activity(
                "certification_cancel_case",
                input,
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=4),
                retry_policy=_ACTIVITY_RETRY,
            )
        except ActivityError as exc:
            workflow.logger.warning(
                "certification case %s cleanup cancel failed: %s", input.case_id, exc
            )

    async def _wait_for_terminal(
        self, input: CertificationCaseInput, *, deadline
    ) -> CertificationPollOutput | None:
        cancel_signaled = False
        cancel_polls = 0
        while True:
            deadline_exceeded = workflow.now() >= deadline
            poll = cast(
                CertificationPollOutput,
                await workflow.execute_activity(
                    "certification_poll_case",
                    input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_ACTIVITY_RETRY,
                    result_type=CertificationPollOutput,
                ),
            )
            if (
                input.allow_advance
                and not self.cancel_requested
                and not deadline_exceeded
                and poll.job_state not in {"completed", "failed", "canceled"}
            ):
                adv = cast(
                    CertificationAdvanceOutput,
                    await workflow.execute_activity(
                        "certification_advance_case",
                        input,
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=2),
                        retry_policy=_ACTIVITY_RETRY,
                        result_type=CertificationAdvanceOutput,
                    ),
                )
                if adv.advanced:
                    await workflow.sleep(timedelta(seconds=10))
                    continue

            if poll.done:
                return poll
            if (self.cancel_requested or deadline_exceeded) and not cancel_signaled:
                try:
                    await workflow.execute_activity(
                        "certification_cancel_case",
                        input,
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=4),
                        retry_policy=_ACTIVITY_RETRY,
                    )
                except ActivityError:
                    poll = cast(
                        CertificationPollOutput,
                        await workflow.execute_activity(
                            "certification_poll_case",
                            input,
                            task_queue=QUEUE_RUNNER,
                            start_to_close_timeout=timedelta(minutes=2),
                            retry_policy=_ACTIVITY_RETRY,
                            result_type=CertificationPollOutput,
                        ),
                    )
                    if not poll.done:
                        raise
                    return poll
                cancel_signaled = True
            if deadline_exceeded:
                outcome = "canceled" if self.cancel_requested else "failed"
                await workflow.execute_activity(
                    "certification_record_case_result",
                    CertificationResultInput(
                        case_id=input.case_id,
                        outcome=outcome,
                        failure_class="environment",
                        failure_detail={"reason": "case_deadline_exceeded"},
                    ),
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_ACTIVITY_RETRY,
                )
                return None
            if cancel_signaled:
                delay = min(
                    _CANCEL_POLL_SECONDS * (2 ** min(cancel_polls, 5)),
                    _CASE_POLL_SECONDS,
                )
                cancel_polls += 1
                await workflow.sleep(timedelta(seconds=delay))
            else:
                try:
                    await workflow.wait_condition(
                        lambda: self.cancel_requested,
                        timeout=timedelta(seconds=_CASE_POLL_SECONDS),
                    )
                except TimeoutError:
                    pass

    async def _submit(
        self, activity_name: str, input: CertificationCaseInput
    ) -> CertificationSubmitOutput | None:
        try:
            return cast(
                CertificationSubmitOutput,
                await workflow.execute_activity(
                    activity_name,
                    input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=_ACTIVITY_RETRY,
                    result_type=CertificationSubmitOutput,
                ),
            )
        except ActivityError as exc:
            if not (
                isinstance(exc.cause, ApplicationError)
                and exc.cause.type == "CertificationConfigurationError"
            ):
                raise
            detail: dict = {"reason": "submission_refused"}
            cause_details = list(exc.cause.details)
            if cause_details and isinstance(cause_details[0], dict):
                if cause_details[0].get("code"):
                    detail["code"] = cause_details[0]["code"]
                if cause_details[0].get("status_code") is not None:
                    detail["status_code"] = cause_details[0]["status_code"]
            await workflow.execute_activity(
                "certification_record_case_result",
                CertificationResultInput(
                    case_id=input.case_id,
                    outcome="failed",
                    failure_class="configuration",
                    failure_detail=detail,
                ),
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=_ACTIVITY_RETRY,
            )
            return None

    @workflow.run
    async def run(self, input: CertificationCaseInput) -> str:
        submission = await self._submit("certification_submit_case", input)
        if submission is None:
            return "failed"

        if submission.settled:
            expected_terminal = "completed"
        else:
            # Share one max_duration_seconds budget across build + run phases.
            deadline = workflow.now() + timedelta(seconds=input.max_duration_seconds)
            environment_poll = await self._wait_for_terminal(input, deadline=deadline)
            if environment_poll is None:
                return "canceled" if self.cancel_requested else "failed"

            poll = environment_poll
            if (
                environment_poll.job_state == "completed"
                and submission.run_after_build
                and self.cancel_requested
            ):
                await workflow.execute_activity(
                    "certification_record_case_result",
                    CertificationResultInput(
                        case_id=input.case_id,
                        outcome="canceled",
                        failure_detail={"reason": "canceled_before_run"},
                    ),
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_ACTIVITY_RETRY,
                )
                return "canceled"
            if environment_poll.job_state == "completed" and submission.run_after_build:
                run_submission = await self._submit("certification_submit_run", input)
                if run_submission is None:
                    return "failed"
                run_poll = await self._wait_for_terminal(input, deadline=deadline)
                if run_poll is None:
                    return "canceled" if self.cancel_requested else "failed"
                poll = run_poll

            expected_terminal = (
                "canceled" if poll.job_state == "canceled" else "completed"
            )
            if poll.job_state == "parked":
                # Reconcile parked expectation/failure first, then stop the parked job so it does not linger.
                reconcile = cast(
                    CertificationReconcileOutput,
                    await workflow.execute_activity(
                        "certification_reconcile_case",
                        CertificationCaseInput(
                            case_id=input.case_id,
                            expected_terminal=expected_terminal,
                            max_duration_seconds=input.max_duration_seconds,
                            allow_advance=input.allow_advance,
                        ),
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=_ACTIVITY_RETRY,
                        result_type=CertificationReconcileOutput,
                    ),
                )
                await self._try_cancel_job(input)
                await workflow.execute_activity(
                    "certification_record_case_result",
                    CertificationResultInput(
                        case_id=input.case_id,
                        outcome=("completed" if reconcile.ok else "failed"),
                        failure_class=reconcile.failure_class,
                        failure_detail={"missing": reconcile.missing},
                    ),
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=_ACTIVITY_RETRY,
                )
                return "completed" if reconcile.ok else "failed"

        reconcile = cast(
            CertificationReconcileOutput,
            await workflow.execute_activity(
                "certification_reconcile_case",
                CertificationCaseInput(
                    case_id=input.case_id,
                    expected_terminal=expected_terminal,
                    max_duration_seconds=input.max_duration_seconds,
                    allow_advance=input.allow_advance,
                ),
                task_queue=QUEUE_RUNNER,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=_ACTIVITY_RETRY,
                result_type=CertificationReconcileOutput,
            ),
        )
        await workflow.execute_activity(
            "certification_record_case_result",
            CertificationResultInput(
                case_id=input.case_id,
                outcome=(expected_terminal if reconcile.ok else "failed"),
                failure_class=reconcile.failure_class,
                failure_detail={"missing": reconcile.missing},
            ),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=_ACTIVITY_RETRY,
        )
        return expected_terminal if reconcile.ok else "failed"
