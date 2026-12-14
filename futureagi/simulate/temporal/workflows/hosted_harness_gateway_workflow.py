from __future__ import annotations

import math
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
    DEFAULT_POLL_INTERVAL_SECONDS as _DEFAULT_POLL_INTERVAL_SECONDS,
)
from simulate.temporal.types.hosted_harness_gateway import (
    DEFAULT_STEADY_POLL_MAX_SECONDS as _DEFAULT_STEADY_POLL_MAX_SECONDS,
)
from simulate.temporal.types.hosted_harness_gateway import (
    MAX_POLL_CAP_SECONDS as _MAX_POLL_CAP_SECONDS,
)
from simulate.temporal.types.hosted_harness_gateway import (
    MAX_POLL_INITIAL_SECONDS as _MAX_POLL_INITIAL_SECONDS,
)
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
# Bounds 2**step well below float overflow while exceeding any allowed cap.
_MAX_STEADY_POLL_STEP = 10
# Post-terminal fast-poll schedule for backed-off steady-state runs when HTTP terminal
# lands slightly before the guest exits; caps back at 15s if the guest hangs on exit.
_TERMINAL_POLL_SCHEDULE_SECONDS = (3.0, 5.0, 15.0)
# Workflows started before terminal signaling + steady-state backoff replay with fixed 15s sleeps.
_TERMINAL_SIGNAL_PATCH = "hosted-harness-terminal-signal-v1"


def _clamp_poll_seconds(
    value: float | None, default: float, *, low: float, high: float
) -> float:
    if value is None or not math.isfinite(value):
        return default
    return min(max(value, low), high)


@workflow.defn
class HostedHarnessGatewayWorkflow:
    def __init__(self) -> None:
        self.cancel_requested = False
        self.terminal_signaled_any = False
        self.terminal_signaled_attempts: set[str] = set()

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.signal
    def terminal_received(self, attempt_id: str | None = None) -> None:
        if attempt_id is None:
            self.terminal_signaled_any = True
        else:
            self.terminal_signaled_attempts.add(str(attempt_id))

    def _has_terminal_signal(self, attempt_id: str) -> bool:
        return (
            self.terminal_signaled_any or attempt_id in self.terminal_signaled_attempts
        )

    def _consume_terminal_signal(self, attempt_id: str) -> None:
        self.terminal_signaled_any = False
        self.terminal_signaled_attempts.discard(attempt_id)

    async def _wait_poll(self, attempt_id: str, wait_seconds: float) -> bool:
        """Sleep up to ``wait_seconds``, waking immediately on cancel or attempt terminal signal.

        Returns True when woken by a terminal signal for ``attempt_id``.
        """
        if self.cancel_requested:
            return False
        if self._has_terminal_signal(attempt_id):
            self._consume_terminal_signal(attempt_id)
            return True
        bounded_wait = _clamp_poll_seconds(
            wait_seconds,
            _DEFAULT_POLL_INTERVAL_SECONDS,
            low=1.0,
            high=_MAX_POLL_CAP_SECONDS,
        )
        try:
            await workflow.wait_condition(
                lambda: self.cancel_requested or self._has_terminal_signal(attempt_id),
                timeout=timedelta(seconds=bounded_wait),
            )
        except TimeoutError:
            return False
        if self._has_terminal_signal(attempt_id):
            self._consume_terminal_signal(attempt_id)
            return True
        return False

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        launch_queue = input.launch_task_queue or QUEUE_RUNNER
        poll_queue = input.poll_task_queue or QUEUE_RUNNER
        turns = 0
        attempt_id: str | None = None
        backoff = input.initial_backoff_seconds
        poll_interval = float(HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
        quiet_polls = 0
        last_event_watermark = 0
        last_state = ""
        steady_poll_step = 0
        terminal_seen = False
        terminal_poll_step = 0
        terminal_signal_enabled = False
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
            steady_poll_step = max(
                0, min(input.checkpoint.steady_poll_step, _MAX_STEADY_POLL_STEP)
            )
            terminal_seen = input.checkpoint.terminal_seen
            terminal_poll_step = max(
                0,
                min(
                    input.checkpoint.terminal_poll_step,
                    len(_TERMINAL_POLL_SCHEDULE_SECONDS) - 1,
                ),
            )
            if input.checkpoint.terminal_signaled and attempt_id is not None:
                self.terminal_signaled_attempts.add(attempt_id)
            input = replace(input, checkpoint=None)

        while True:
            try:
                if attempt_id is None:
                    heartbeat_timeout = (
                        timedelta(
                            seconds=HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
                        )
                        if workflow.patched("hosted-harness-launch-heartbeat-v1")
                        else None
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
                        heartbeat_timeout=heartbeat_timeout,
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
                    checkpoint = (
                        HostedHarnessGatewayCheckpoint(
                            attempt_id=attempt_id,
                            backoff_seconds=backoff,
                            cancel_requested=self.cancel_requested,
                            poll_interval_seconds=poll_interval,
                            quiet_polls=quiet_polls,
                            last_event_watermark=last_event_watermark,
                            last_state=last_state,
                            steady_poll_step=steady_poll_step,
                            terminal_seen=terminal_seen,
                            terminal_poll_step=terminal_poll_step,
                            terminal_signaled=self._has_terminal_signal(attempt_id),
                        )
                        if terminal_signal_enabled
                        else HostedHarnessGatewayCheckpoint(
                            attempt_id=attempt_id,
                            backoff_seconds=backoff,
                            cancel_requested=self.cancel_requested,
                        )
                    )
                    workflow.continue_as_new(replace(input, checkpoint=checkpoint))
                turns += 1
                if self.cancel_requested:
                    try:
                        outcome = await workflow.execute_activity(
                            "cancel_hosted_harness_attempt",
                            attempt_input,
                            task_queue=poll_queue,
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
                    # Keep plain sleep here: cancel_requested is already True, so wait_condition would spin.
                    await workflow.sleep(
                        timedelta(seconds=HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
                    )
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
                    if workflow.patched(_TERMINAL_SIGNAL_PATCH):
                        terminal_signal_enabled = True
                        if await self._wait_poll(
                            attempt_id, _DEFAULT_POLL_INTERVAL_SECONDS
                        ):
                            terminal_seen = True
                    else:
                        await workflow.sleep(
                            timedelta(seconds=_DEFAULT_POLL_INTERVAL_SECONDS)
                        )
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
                if workflow.patched(_TERMINAL_SIGNAL_PATCH):
                    terminal_signal_enabled = True
                    if outcome.terminal_pending:
                        terminal_seen = True
                    if terminal_seen and outcome.steady_state:
                        idx = min(
                            terminal_poll_step,
                            len(_TERMINAL_POLL_SCHEDULE_SECONDS) - 1,
                        )
                        wait_seconds = _TERMINAL_POLL_SCHEDULE_SECONDS[idx]
                        terminal_poll_step = min(
                            terminal_poll_step + 1,
                            len(_TERMINAL_POLL_SCHEDULE_SECONDS) - 1,
                        )
                    elif outcome.steady_state:
                        initial = _clamp_poll_seconds(
                            outcome.poll_initial_seconds,
                            _DEFAULT_POLL_INTERVAL_SECONDS,
                            low=1.0,
                            high=_MAX_POLL_INITIAL_SECONDS,
                        )
                        cap = _clamp_poll_seconds(
                            outcome.poll_max_seconds,
                            max(initial, _DEFAULT_STEADY_POLL_MAX_SECONDS),
                            low=initial,
                            high=_MAX_POLL_CAP_SECONDS,
                        )
                        step = min(steady_poll_step, _MAX_STEADY_POLL_STEP)
                        wait_seconds = min(initial * (2**step), cap)
                        steady_poll_step = min(
                            steady_poll_step + 1, _MAX_STEADY_POLL_STEP
                        )
                    else:
                        steady_poll_step = 0
                        if (
                            outcome.active
                            or outcome.event_watermark > last_event_watermark
                            or (last_state and outcome.state != last_state)
                        ):
                            quiet_polls = 0
                            poll_interval = float(
                                HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS
                            )
                        else:
                            quiet_polls += 1
                            if quiet_polls > HOSTED_HARNESS_POLL_QUIET_THRESHOLD:
                                poll_interval = min(
                                    poll_interval * 2,
                                    float(HOSTED_HARNESS_POLL_MAX_INTERVAL_SECONDS),
                                )
                        wait_seconds = poll_interval
                    last_event_watermark = max(
                        last_event_watermark, outcome.event_watermark
                    )
                    last_state = outcome.state
                    if await self._wait_poll(attempt_id, wait_seconds):
                        terminal_seen = True
                else:
                    await workflow.sleep(
                        timedelta(seconds=_DEFAULT_POLL_INTERVAL_SECONDS)
                    )
            await workflow.sleep(timedelta(seconds=backoff))
            backoff = min(backoff * 2, input.max_backoff_seconds)
            # Clear terminal wake state before relaunching so a retry attempt never
            # consumes a prior attempt's signal or fast-poll schedule.
            self.terminal_signaled_any = False
            self.terminal_signaled_attempts.clear()
            steady_poll_step = 0
            terminal_seen = False
            terminal_poll_step = 0
            attempt_id = None
            poll_interval = float(HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
            quiet_polls = 0
            last_event_watermark = 0
            last_state = ""
