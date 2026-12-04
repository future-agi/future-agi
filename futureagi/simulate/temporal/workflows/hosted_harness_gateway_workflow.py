from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

from simulate.temporal.constants import (
    HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES,
    HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS,
    QUEUE_RUNNER,
)
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessPollOutput,
)


@workflow.defn
class HostedHarnessGatewayWorkflow:
    def __init__(self) -> None:
        self.cancel_requested = False
        self._launch_handle: (
            workflow.ActivityHandle[HostedHarnessLaunchOutput] | None
        ) = None

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True
        if self._launch_handle is not None and not self._launch_handle.done():
            self._launch_handle.cancel()

    @workflow.query
    def is_cancel_requested(self) -> bool:
        return self.cancel_requested

    def _is_cancel_requested(self) -> bool:
        return self.cancel_requested

    async def _wait(self, pause: timedelta) -> None:
        try:
            await workflow.wait_condition(self._is_cancel_requested, timeout=pause)
        except TimeoutError:
            pass

    async def _run_cancel_loop(
        self, job_id: str, attempt_input: HostedHarnessAttemptInput
    ) -> HostedHarnessGatewayOutput:
        cancel_started_at = workflow.now()
        retry_window = timedelta(minutes=HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES)
        last_state = "cleaning_up"
        while True:
            try:
                outcome = await workflow.execute_activity(
                    "cancel_hosted_harness_attempt",
                    attempt_input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=4),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    result_type=HostedHarnessPollOutput,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                workflow.logger.warning(
                    "hosted_harness_cleanup_activity_error job_id=%s attempt_id=%s error=%s",
                    job_id,
                    attempt_input.attempt_id,
                    exc,
                )
                outcome = HostedHarnessPollOutput(done=False, state=last_state)
            last_state = outcome.state
            if outcome.done:
                return HostedHarnessGatewayOutput(job_id=job_id, state=outcome.state)
            elapsed = workflow.now() - cancel_started_at
            if elapsed >= retry_window:
                workflow.logger.warning(
                    "hosted_harness_cleanup_retry_exhausted alert=true job_id=%s attempt_id=%s elapsed_seconds=%s",
                    job_id,
                    attempt_input.attempt_id,
                    int(elapsed.total_seconds()),
                )
                return HostedHarnessGatewayOutput(job_id=job_id, state=outcome.state)
            await workflow.sleep(timedelta(seconds=15))

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        backoff = input.initial_backoff_seconds
        while True:
            if self._is_cancel_requested():
                return await self._run_cancel_loop(
                    input.job_id,
                    HostedHarnessAttemptInput(attempt_id="", job_id=input.job_id),
                )
            try:
                self._launch_handle = workflow.start_activity(
                    "launch_hosted_harness_job",
                    input,
                    task_queue=QUEUE_RUNNER,
                    # A cold runtime build can exceed twenty minutes; a short bound cancels and restarts it.
                    start_to_close_timeout=timedelta(minutes=45),
                    heartbeat_timeout=timedelta(
                        seconds=HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
                    ),
                    cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                    retry_policy=RetryPolicy(
                        maximum_attempts=input.max_infrastructure_attempts,
                        initial_interval=timedelta(seconds=1),
                        maximum_interval=timedelta(seconds=15),
                    ),
                    result_type=HostedHarnessLaunchOutput,
                )
                launched = await self._launch_handle
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    if self._is_cancel_requested():
                        return await self._run_cancel_loop(
                            input.job_id,
                            HostedHarnessAttemptInput(
                                attempt_id="", job_id=input.job_id
                            ),
                        )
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
                launched = HostedHarnessLaunchOutput(attempt_id=recovery.attempt_id)
            finally:
                self._launch_handle = None

            attempt_input = HostedHarnessAttemptInput(
                attempt_id=launched.attempt_id, job_id=input.job_id
            )
            if launched.canceled or self._is_cancel_requested():
                self.cancel_requested = True
                return await self._run_cancel_loop(input.job_id, attempt_input)
            while True:
                if self._is_cancel_requested():
                    return await self._run_cancel_loop(input.job_id, attempt_input)
                try:
                    outcome = await workflow.execute_activity(
                        "poll_hosted_harness_attempt",
                        attempt_input,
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
                        launched.attempt_id,
                        exc,
                    )
                    await self._wait(timedelta(seconds=15))
                    continue
                if outcome.cancel_requested:
                    self.cancel_requested = True
                    continue
                if outcome.done:
                    return HostedHarnessGatewayOutput(
                        job_id=input.job_id, state=outcome.state
                    )
                if outcome.retryable:
                    # Guest hit a retryable infrastructure failure and the
                    # gateway parked the job in RETRY_WAIT. Back off, then
                    # relaunch a fresh attempt (new sandbox + capability token).
                    break
                await self._wait(timedelta(seconds=15))
            await self._wait(timedelta(seconds=backoff))
            backoff = min(backoff * 2, input.max_backoff_seconds)
