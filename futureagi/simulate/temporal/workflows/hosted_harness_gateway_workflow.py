from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

from simulate.temporal.constants import (
    HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS,
    HOSTED_HARNESS_LAUNCH_TIMEOUT_SECONDS,
    HOSTED_HARNESS_POLL_MAX_INTERVAL_SECONDS,
    HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS,
    HOSTED_HARNESS_POLL_QUIET_THRESHOLD,
    QUEUE_RUNNER,
)
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessGatewayCheckpoint,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryOutput,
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

    async def _wait_poll_interval(self, seconds: float) -> None:
        if workflow.patched("hosted-harness-poll-backoff-v1"):
            try:
                await workflow.wait_condition(
                    lambda: self.cancel_requested,
                    timeout=timedelta(seconds=seconds),
                )
            except TimeoutError:
                pass
            return
        await workflow.sleep(
            timedelta(seconds=HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
        )

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        launch_queue = input.launch_task_queue or QUEUE_RUNNER
        poll_queue = input.poll_task_queue or QUEUE_RUNNER
        turns = 0
        attempt_id = None
        backoff = input.initial_backoff_seconds
        poll_interval = float(HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
        quiet_polls = 0
        last_event_watermark = 0
        last_state = ""
        if input.checkpoint is not None:
            attempt_id = input.checkpoint.attempt_id
            backoff = input.checkpoint.backoff_seconds
            poll_interval = input.checkpoint.poll_interval_seconds
            quiet_polls = input.checkpoint.quiet_polls
            last_event_watermark = input.checkpoint.last_event_watermark
            last_state = input.checkpoint.last_state
            # A cancel signal can also arrive before run() starts.
            if input.checkpoint.cancel_requested:
                self.cancel_requested = True
            input = replace(input, checkpoint=None)

        while True:
            try:
                if attempt_id is None:
                    launch_kwargs: dict[str, object] = {}
                    if workflow.patched("hosted-harness-launch-heartbeat-v1"):
                        launch_kwargs["heartbeat_timeout"] = timedelta(
                            seconds=HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
                        )
                    launched = await workflow.execute_activity(
                        "launch_hosted_harness_job",
                        input,
                        task_queue=launch_queue,
                        # A cold build can exceed twenty minutes; a short timeout
                        # would cancel it and restart the build.
                        start_to_close_timeout=timedelta(
                            seconds=HOSTED_HARNESS_LAUNCH_TIMEOUT_SECONDS
                        ),
                        retry_policy=RetryPolicy(
                            maximum_attempts=input.max_infrastructure_attempts,
                            initial_interval=timedelta(seconds=1),
                            maximum_interval=timedelta(seconds=15),
                        ),
                        result_type=HostedHarnessLaunchOutput,
                        **launch_kwargs,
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
                                task_queue=poll_queue,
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
                                            poll_interval_seconds=poll_interval,
                                            quiet_polls=quiet_polls,
                                            last_event_watermark=last_event_watermark,
                                            last_state=last_state,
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
                    task_queue=poll_queue,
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
                                poll_interval_seconds=poll_interval,
                                quiet_polls=quiet_polls,
                                last_event_watermark=last_event_watermark,
                                last_state=last_state,
                            ),
                        )
                    )
                turns += 1
                if self.cancel_requested:
                    outcome = await workflow.execute_activity(
                        "cancel_hosted_harness_attempt",
                        attempt_input,
                        task_queue=poll_queue,
                        start_to_close_timeout=timedelta(minutes=4),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                        result_type=HostedHarnessPollOutput,
                    )
                    if outcome.done:
                        return HostedHarnessGatewayOutput(
                            job_id=input.job_id, state=outcome.state
                        )
                    # Keep plain sleep here: cancel_requested is already True, so wait_condition would spin.
                    await workflow.sleep(
                        timedelta(seconds=HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
                    )
                    continue
                try:
                    outcome = await workflow.execute_activity(
                        "poll_hosted_harness_attempt",
                        attempt_input,
                        task_queue=poll_queue,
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
                    quiet_polls = 0
                    poll_interval = float(HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
                    await self._wait_poll_interval(poll_interval)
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
                if (
                    outcome.active
                    or outcome.event_watermark > last_event_watermark
                    or (last_state and outcome.state != last_state)
                ):
                    quiet_polls = 0
                    poll_interval = float(HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
                else:
                    quiet_polls += 1
                    if quiet_polls > HOSTED_HARNESS_POLL_QUIET_THRESHOLD:
                        poll_interval = min(
                            poll_interval * 2,
                            float(HOSTED_HARNESS_POLL_MAX_INTERVAL_SECONDS),
                        )
                last_event_watermark = max(
                    last_event_watermark, outcome.event_watermark
                )
                last_state = outcome.state
                await self._wait_poll_interval(poll_interval)
            await workflow.sleep(timedelta(seconds=backoff))
            backoff = min(backoff * 2, input.max_backoff_seconds)
            attempt_id = None
            poll_interval = float(HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
            quiet_polls = 0
            last_event_watermark = 0
            last_state = ""
