from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

from simulate.temporal.constants import QUEUE_RUNNER
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessGatewayCheckpoint,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessOfflineRecoveryInput,
    HostedHarnessOfflineRecoveryOutput,
    HostedHarnessPollOutput,
)

# At roughly 11 history events per poll, leave room below Temporal's 51,200 limit.
_MAX_POLL_TURNS = 2_000


@workflow.defn
class HostedHarnessGatewayWorkflow:
    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        turns = 0
        attempt_id = None
        backoff = input.initial_backoff_seconds
        if input.checkpoint is not None:
            attempt_id = input.checkpoint.attempt_id
            backoff = input.checkpoint.backoff_seconds
            # A cancel signal can also arrive before run() starts.
            if input.checkpoint.cancel_requested:
                self.cancel_requested = True
            input = replace(input, checkpoint=None)

        while True:
            try:
                if attempt_id is None:
                    launched = await workflow.execute_activity(
                        "launch_hosted_harness_job",
                        input,
                        task_queue=QUEUE_RUNNER,
                        # A cold build can exceed twenty minutes; a short timeout
                        # would cancel it and restart the build.
                        start_to_close_timeout=timedelta(minutes=45),
                        retry_policy=RetryPolicy(
                            maximum_attempts=input.max_infrastructure_attempts,
                            initial_interval=timedelta(seconds=1),
                            maximum_interval=timedelta(seconds=15),
                        ),
                        result_type=HostedHarnessLaunchOutput,
                    )
                    if launched.attempt_id is None:
                        wait_seconds = (
                            launched.wait_seconds
                            if launched.wait_seconds is not None
                            else 5.0
                        )
                        try:
                            await workflow.wait_condition(
                                lambda: self.cancel_requested,
                                timeout=timedelta(seconds=max(1.0, wait_seconds)),
                            )
                        except TimeoutError:
                            pass
                        if self.cancel_requested:
                            recovery = await workflow.execute_activity(
                                "record_hosted_harness_launch_failure",
                                HostedHarnessLaunchFailureInput(
                                    job_id=input.job_id,
                                    code="launch_stopped",
                                    message="canceled while waiting for bundle certification",
                                    domain="environment",
                                    retryable=False,
                                ),
                                task_queue=QUEUE_RUNNER,
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=RetryPolicy(maximum_attempts=3),
                                result_type=HostedHarnessLaunchRecoveryOutput,
                            )
                            if recovery.attempt_id is None:
                                return HostedHarnessGatewayOutput(
                                    job_id=input.job_id, state=recovery.state
                                )
                            attempt_id = recovery.attempt_id
                        else:
                            turns += 1
                            if (
                                turns >= _MAX_POLL_TURNS
                                or workflow.info().is_continue_as_new_suggested()
                            ):
                                workflow.continue_as_new(
                                    replace(
                                        input,
                                        checkpoint=HostedHarnessGatewayCheckpoint(
                                            attempt_id=None,
                                            backoff_seconds=backoff,
                                            cancel_requested=self.cancel_requested,
                                        ),
                                    )
                                )
                            continue
                    else:
                        attempt_id = launched.attempt_id
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                # The launch's last failure, when it named its cause.
                cause = {}
                if isinstance(exc.cause, ApplicationError) and exc.cause.details:
                    named = exc.cause.details[0]
                    cause = named if isinstance(named, dict) else {}
                recovery = await workflow.execute_activity(
                    "record_hosted_harness_launch_failure",
                    HostedHarnessLaunchFailureInput(
                        job_id=input.job_id,
                        code=str(cause.get("code") or ""),
                        message=str(cause.get("message") or ""),
                        domain=str(cause.get("domain") or ""),
                        retryable=cause.get("retryable") is not False,
                    ),
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    result_type=HostedHarnessLaunchRecoveryOutput,
                )
                workflow.logger.error(
                    "Hosted harness launch exhausted retries for job %s", input.job_id
                )
                if recovery.attempt_id is None:
                    return HostedHarnessGatewayOutput(
                        job_id=input.job_id, state=recovery.state
                    )
                # The activity response may have been lost after the sandbox
                # and attempt were recorded. Resume polling that same attempt
                # rather than creating a second sandbox or abandoning a live call.
                attempt_id = recovery.attempt_id
            attempt_input = HostedHarnessAttemptInput(attempt_id=attempt_id)
            use_deferred_recovery = workflow.patched(
                "hosted-harness-offline-recovery-activity-v1"
            )
            offline_recovery_attempted = False
            while True:
                # No outstanding activity or timer. A per-turn patch lets old
                # histories replay past the threshold, then rotate on the first
                # eligible live turn instead of changing a recorded poll command.
                if (
                    turns > 0
                    and (
                        turns >= _MAX_POLL_TURNS
                        or workflow.info().is_continue_as_new_suggested()
                    )
                    and workflow.patched(f"hosted-harness-poll-rollover-{turns}")
                ):
                    workflow.continue_as_new(
                        replace(
                            input,
                            checkpoint=HostedHarnessGatewayCheckpoint(
                                attempt_id=attempt_id,
                                backoff_seconds=backoff,
                                cancel_requested=self.cancel_requested,
                            ),
                        )
                    )
                turns += 1
                if self.cancel_requested:
                    try:
                        outcome = await workflow.execute_activity(
                            "cancel_hosted_harness_attempt",
                            attempt_input,
                            task_queue=QUEUE_RUNNER,
                            # Fits the guest's 120 s shutdown window and the delete; see
                            # the budget above _CANCEL_SEAL_CAP_SECONDS.
                            start_to_close_timeout=timedelta(minutes=6),
                            retry_policy=RetryPolicy(maximum_attempts=3),
                            result_type=HostedHarnessPollOutput,
                        )
                    except ActivityError as exc:
                        if isinstance(exc.cause, CancelledError):
                            raise
                        workflow.logger.warning(
                            "Hosted harness cancel temporarily unavailable for attempt %s: %s",
                            attempt_id,
                            exc,
                        )
                        await workflow.sleep(timedelta(seconds=15))
                        continue
                    if outcome.done:
                        return HostedHarnessGatewayOutput(
                            job_id=input.job_id, state=outcome.state
                        )
                    await workflow.sleep(timedelta(seconds=15))
                    continue
                poll_input = (
                    HostedHarnessAttemptInput(
                        attempt_id=attempt_id,
                        defer_offline_recovery=True,
                        skip_offline_recovery=offline_recovery_attempted,
                    )
                    if use_deferred_recovery
                    else attempt_input
                )
                try:
                    outcome = await workflow.execute_activity(
                        "poll_hosted_harness_attempt",
                        poll_input,
                        task_queue=QUEUE_RUNNER,
                        # Reconciliation can include a managed sandbox deletion whose own timeout
                        # is two minutes. Keep the activity envelope comfortably outside that
                        # provider deadline.
                        start_to_close_timeout=timedelta(minutes=5),
                        retry_policy=RetryPolicy(
                            maximum_attempts=3,
                            initial_interval=timedelta(seconds=1),
                            maximum_interval=timedelta(seconds=15),
                        ),
                        result_type=HostedHarnessPollOutput,
                    )
                except ActivityError as exc:
                    # Polling only observes/reconciles durable provider state.
                    # A temporarily slow sandbox API must not kill the workflow
                    # while the guest is still running. Temporal already applied
                    # the bounded activity retry policy; wait, then observe again.
                    # Cancellation remains terminal and is handled by Temporal.
                    if isinstance(exc.cause, CancelledError):
                        raise
                    workflow.logger.warning(
                        "Hosted harness poll temporarily unavailable for attempt %s: %s",
                        attempt_id,
                        exc,
                    )
                    await workflow.sleep(timedelta(seconds=15))
                    continue
                if outcome.done:
                    return HostedHarnessGatewayOutput(
                        job_id=input.job_id, state=outcome.state
                    )
                if use_deferred_recovery and outcome.needs_offline_recovery:
                    while not self.cancel_requested:
                        if (
                            turns > 0
                            and (
                                turns >= _MAX_POLL_TURNS
                                or workflow.info().is_continue_as_new_suggested()
                            )
                            and workflow.patched(
                                f"hosted-harness-poll-rollover-{turns}"
                            )
                        ):
                            workflow.continue_as_new(
                                replace(
                                    input,
                                    checkpoint=HostedHarnessGatewayCheckpoint(
                                        attempt_id=attempt_id,
                                        backoff_seconds=backoff,
                                        cancel_requested=self.cancel_requested,
                                    ),
                                )
                            )
                        turns += 1
                        try:
                            recovered = await workflow.execute_activity(
                                "recover_hosted_harness_offline_delivery",
                                HostedHarnessOfflineRecoveryInput(
                                    attempt_id=attempt_id
                                ),
                                task_queue=QUEUE_RUNNER,
                                start_to_close_timeout=timedelta(minutes=30),
                                heartbeat_timeout=timedelta(minutes=2),
                                retry_policy=RetryPolicy(
                                    maximum_attempts=5,
                                    initial_interval=timedelta(seconds=2),
                                    maximum_interval=timedelta(seconds=30),
                                ),
                                result_type=HostedHarnessOfflineRecoveryOutput,
                            )
                        except ActivityError as exc:
                            if isinstance(exc.cause, CancelledError):
                                raise
                            workflow.logger.warning(
                                "Hosted harness offline recovery failed for attempt %s: %s",
                                attempt_id,
                                exc,
                            )
                            offline_recovery_attempted = True
                            break
                        if recovered.completed or not recovered.has_more:
                            offline_recovery_attempted = True
                            break
                    continue
                if outcome.retryable:
                    # Guest hit a retryable infrastructure failure and the
                    # gateway parked the job in RETRY_WAIT. Back off, then
                    # relaunch a fresh attempt (new sandbox + capability token).
                    break
                await workflow.sleep(timedelta(seconds=15))
            await workflow.sleep(timedelta(seconds=backoff))
            backoff = min(backoff * 2, input.max_backoff_seconds)
            attempt_id = None
