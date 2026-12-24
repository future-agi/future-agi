from __future__ import annotations

import math
from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

from simulate.temporal.constants import (
    HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES,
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
    DeferredHostedHarnessCancelInput,
    HostedHarnessAttemptInput,
    HostedHarnessCancelWaitingInput,
    HostedHarnessGatewayCheckpoint,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryInput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessOfflineRecoveryInput,
    HostedHarnessOfflineRecoveryOutput,
    HostedHarnessPollOutput,
    HostedHarnessSlotAcquireInput,
    HostedHarnessSlotAcquireOutput,
)

# At roughly 11 history events per poll, leave room below Temporal's 51,200 limit.
_MAX_POLL_TURNS = 2_000
_MAX_WAIT_TURNS = 500
_SANDBOX_ADMISSION_PATCH = "hosted-harness-sandbox-admission-v1"
_ADMISSION_LAUNCH_HEARTBEAT_PATCH = "hosted-harness-admission-launch-heartbeat-v1"
_ACQUIRE_NON_RETRYABLE = [
    "OrgSandboxLimitDisabled",
    "HostedHarnessNonRetryableError",
]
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

    def _is_cancel_requested(self) -> bool:
        return self.cancel_requested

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

    async def _wait_or_cancel(self, seconds: float) -> None:
        try:
            await workflow.wait_condition(
                lambda: self.cancel_requested,
                timeout=timedelta(seconds=max(0.1, float(seconds))),
            )
        except TimeoutError:
            pass

    @staticmethod
    def _extract_failure_cause(exc: ActivityError) -> tuple[dict, bool]:
        cause: dict = {}
        non_retryable = False
        if isinstance(exc.cause, ApplicationError):
            non_retryable = bool(exc.cause.non_retryable)
            if exc.cause.details:
                named = exc.cause.details[0]
                if isinstance(named, dict):
                    cause = named
                    if cause.get("retryable") is False:
                        non_retryable = True
        return cause, non_retryable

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
        wait_turns = 0
        attempt_id: str | None = None
        backoff = input.initial_backoff_seconds
        rate_limit_retries = 0
        pre_attempt_failures = 0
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
            rate_limit_retries = input.checkpoint.rate_limit_retries
            pre_attempt_failures = input.checkpoint.pre_attempt_failures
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

        use_admission = workflow.patched(_SANDBOX_ADMISSION_PATCH)

        while True:
            if attempt_id is None:
                if use_admission:
                    while attempt_id is None:
                        if wait_turns > 0 and (
                            wait_turns >= min(_MAX_WAIT_TURNS, _MAX_POLL_TURNS)
                            or workflow.info().is_continue_as_new_suggested()
                        ):
                            workflow.continue_as_new(
                                replace(
                                    input,
                                    checkpoint=HostedHarnessGatewayCheckpoint(
                                        attempt_id=None,
                                        backoff_seconds=backoff,
                                        cancel_requested=self.cancel_requested,
                                        rate_limit_retries=rate_limit_retries,
                                        pre_attempt_failures=pre_attempt_failures,
                                        poll_interval_seconds=poll_interval,
                                        quiet_polls=quiet_polls,
                                        last_event_watermark=last_event_watermark,
                                        last_state=last_state,
                                    ),
                                )
                            )
                        if self._is_cancel_requested():
                            canceled_output: HostedHarnessGatewayOutput = (
                                await workflow.execute_activity(
                                    "cancel_waiting_hosted_harness_job",
                                    HostedHarnessCancelWaitingInput(
                                        job_id=input.job_id
                                    ),
                                    task_queue=poll_queue,
                                    start_to_close_timeout=timedelta(minutes=2),
                                    retry_policy=RetryPolicy(maximum_attempts=3),
                                    result_type=HostedHarnessGatewayOutput,
                                )
                            )
                            return canceled_output
                        try:
                            acquired = await workflow.execute_activity(
                                "acquire_hosted_harness_slot",
                                HostedHarnessSlotAcquireInput(job_id=input.job_id),
                                task_queue=poll_queue,
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=RetryPolicy(
                                    maximum_attempts=0,
                                    initial_interval=timedelta(seconds=2),
                                    maximum_interval=timedelta(seconds=30),
                                    non_retryable_error_types=_ACQUIRE_NON_RETRYABLE,
                                ),
                                result_type=HostedHarnessSlotAcquireOutput,
                            )
                        except ActivityError as exc:
                            if isinstance(exc.cause, CancelledError):
                                raise
                            cause, _ = self._extract_failure_cause(exc)
                            recovery = await workflow.execute_activity(
                                "record_hosted_harness_launch_failure",
                                HostedHarnessLaunchFailureInput(
                                    job_id=input.job_id,
                                    code=str(cause.get("code") or ""),
                                    message=str(cause.get("message") or ""),
                                    domain=str(cause.get("domain") or ""),
                                    retryable=False,
                                    cycle_start=input.cycle_start,
                                ),
                                task_queue=poll_queue,
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=RetryPolicy(maximum_attempts=3),
                                result_type=HostedHarnessLaunchRecoveryOutput,
                            )
                            return HostedHarnessGatewayOutput(
                                job_id=input.job_id, state=recovery.state
                            )

                        if acquired.canceled:
                            return HostedHarnessGatewayOutput(
                                job_id=input.job_id, state="canceled"
                            )
                        if acquired.settled:
                            return HostedHarnessGatewayOutput(
                                job_id=input.job_id, state="completed"
                            )
                        if not acquired.admitted:
                            wait_turns += 1
                            await self._wait_or_cancel(
                                acquired.retry_after_seconds or 5.0
                            )
                            continue

                        if self._is_cancel_requested():
                            await workflow.execute_activity(
                                "recover_or_release_hosted_harness_launch",
                                HostedHarnessLaunchRecoveryInput(
                                    job_id=input.job_id, slot_id=acquired.slot_id
                                ),
                                task_queue=poll_queue,
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=RetryPolicy(maximum_attempts=3),
                                result_type=HostedHarnessLaunchRecoveryOutput,
                            )
                            canceled_after_admit: HostedHarnessGatewayOutput = (
                                await workflow.execute_activity(
                                    "cancel_waiting_hosted_harness_job",
                                    HostedHarnessCancelWaitingInput(
                                        job_id=input.job_id
                                    ),
                                    task_queue=poll_queue,
                                    start_to_close_timeout=timedelta(minutes=2),
                                    retry_policy=RetryPolicy(maximum_attempts=3),
                                    result_type=HostedHarnessGatewayOutput,
                                )
                            )
                            return canceled_after_admit

                        try:
                            launch_heartbeat_timeout = (
                                timedelta(
                                    seconds=HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS
                                )
                                if workflow.patched(_ADMISSION_LAUNCH_HEARTBEAT_PATCH)
                                else None
                            )
                            launched = await workflow.execute_activity(
                                "launch_hosted_harness_job",
                                replace(
                                    input,
                                    supports_capacity_deferral=True,
                                    slot_id=acquired.slot_id,
                                ),
                                task_queue=launch_queue,
                                start_to_close_timeout=timedelta(
                                    seconds=HOSTED_HARNESS_LAUNCH_TIMEOUT_SECONDS
                                ),
                                heartbeat_timeout=launch_heartbeat_timeout,
                                retry_policy=RetryPolicy(maximum_attempts=1),
                                result_type=HostedHarnessLaunchOutput,
                            )
                            if launched.capacity_deferred:
                                rate_limit_retries += 1
                                wait_turns += 1
                                floor = max(
                                    min(5.0 * (2 ** (rate_limit_retries - 1)), 60.0),
                                    float(launched.retry_after_seconds or 5.0),
                                )
                                delay = workflow.random().uniform(floor * 0.5, floor)
                                await self._wait_or_cancel(delay)
                                continue
                            if launched.attempt_id is None:
                                wait_seconds = (
                                    launched.wait_seconds
                                    if launched.wait_seconds is not None
                                    else 5.0
                                )
                                await self._wait_or_cancel(
                                    max(1.0, float(wait_seconds))
                                )
                                if self._is_cancel_requested():
                                    recovery = await workflow.execute_activity(
                                        "record_hosted_harness_launch_failure",
                                        HostedHarnessLaunchFailureInput(
                                            job_id=input.job_id,
                                            code="launch_stopped",
                                            message="canceled while waiting for bundle certification",
                                            domain="environment",
                                            retryable=False,
                                            slot_id=acquired.slot_id,
                                            cycle_start=input.cycle_start,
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
                                    break
                                wait_turns += 1
                                continue
                            attempt_id = launched.attempt_id
                        except ActivityError as exc:
                            if isinstance(exc.cause, CancelledError):
                                raise
                            if (
                                isinstance(exc.cause, ApplicationError)
                                and exc.cause.type == "launch_cycle_superseded"
                                # A history recorded before this return replays its recovery.
                                and workflow.patched("hosted-harness-launch-superseded")
                            ):
                                # Never project an old worker's outcome onto an explicit rerun.
                                return HostedHarnessGatewayOutput(
                                    job_id=input.job_id, state="superseded"
                                )
                            cause, non_retryable = self._extract_failure_cause(exc)
                            if non_retryable:
                                recovery = await workflow.execute_activity(
                                    "record_hosted_harness_launch_failure",
                                    HostedHarnessLaunchFailureInput(
                                        job_id=input.job_id,
                                        code=str(cause.get("code") or ""),
                                        message=str(cause.get("message") or ""),
                                        domain=str(cause.get("domain") or ""),
                                        retryable=False,
                                        source_ref_kind=str(
                                            cause.get("source_ref_kind") or ""
                                        ),
                                        slot_id=acquired.slot_id,
                                        cycle_start=input.cycle_start,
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
                                break

                            pre_attempt_failures += 1
                            recovered = await workflow.execute_activity(
                                "recover_or_release_hosted_harness_launch",
                                HostedHarnessLaunchRecoveryInput(
                                    job_id=input.job_id, slot_id=acquired.slot_id
                                ),
                                task_queue=poll_queue,
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=RetryPolicy(maximum_attempts=3),
                                result_type=HostedHarnessLaunchRecoveryOutput,
                            )
                            if recovered.attempt_id is not None:
                                attempt_id = recovered.attempt_id
                                break
                            if recovered.state in {"completed", "failed", "canceled"}:
                                return HostedHarnessGatewayOutput(
                                    job_id=input.job_id, state=recovered.state
                                )
                            if pre_attempt_failures >= max(
                                1, input.max_infrastructure_attempts
                            ):
                                recovery = await workflow.execute_activity(
                                    "record_hosted_harness_launch_failure",
                                    HostedHarnessLaunchFailureInput(
                                        job_id=input.job_id,
                                        code=str(cause.get("code") or ""),
                                        message=str(cause.get("message") or ""),
                                        domain=str(cause.get("domain") or ""),
                                        retryable=cause.get("retryable") is not False,
                                        slot_id=acquired.slot_id,
                                        cycle_start=input.cycle_start,
                                    ),
                                    task_queue=poll_queue,
                                    start_to_close_timeout=timedelta(minutes=1),
                                    retry_policy=RetryPolicy(maximum_attempts=3),
                                    result_type=HostedHarnessLaunchRecoveryOutput,
                                )
                                workflow.logger.error(
                                    "Hosted harness launch exhausted retries for job %s",
                                    input.job_id,
                                )
                                if recovery.attempt_id is None:
                                    return HostedHarnessGatewayOutput(
                                        job_id=input.job_id, state=recovery.state
                                    )
                                attempt_id = recovery.attempt_id
                                break
                            wait_turns += 1
                            await self._wait_or_cancel(
                                min(15.0, float(2**pre_attempt_failures))
                            )
                else:
                    try:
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
                            await self._wait_or_cancel(max(1.0, float(wait_seconds)))
                            if self.cancel_requested:
                                recovery = await workflow.execute_activity(
                                    "record_hosted_harness_launch_failure",
                                    HostedHarnessLaunchFailureInput(
                                        job_id=input.job_id,
                                        code="launch_stopped",
                                        message="canceled while waiting for bundle certification",
                                        domain="environment",
                                        retryable=False,
                                        cycle_start=input.cycle_start,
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
                        if (
                            isinstance(exc.cause, ApplicationError)
                            and exc.cause.type == "launch_cycle_superseded"
                            # A history recorded before this return replays its recovery.
                            and workflow.patched("hosted-harness-launch-superseded")
                        ):
                            # Never project an old worker's outcome onto an explicit rerun.
                            return HostedHarnessGatewayOutput(
                                job_id=input.job_id, state="superseded"
                            )
                        cause, _ = self._extract_failure_cause(exc)
                        recovery = await workflow.execute_activity(
                            "record_hosted_harness_launch_failure",
                            HostedHarnessLaunchFailureInput(
                                job_id=input.job_id,
                                code=str(cause.get("code") or ""),
                                message=str(cause.get("message") or ""),
                                domain=str(cause.get("domain") or ""),
                                retryable=cause.get("retryable") is not False,
                                cycle_start=input.cycle_start,
                            ),
                            task_queue=poll_queue,
                            start_to_close_timeout=timedelta(minutes=1),
                            retry_policy=RetryPolicy(maximum_attempts=3),
                            result_type=HostedHarnessLaunchRecoveryOutput,
                        )
                        workflow.logger.error(
                            "Hosted harness launch exhausted retries for job %s",
                            input.job_id,
                        )
                        if recovery.attempt_id is None:
                            return HostedHarnessGatewayOutput(
                                job_id=input.job_id, state=recovery.state
                            )
                        attempt_id = recovery.attempt_id

            assert attempt_id is not None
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
            pre_attempt_failures = 0
            rate_limit_retries = 0
            poll_interval = float(HOSTED_HARNESS_POLL_MIN_INTERVAL_SECONDS)
            quiet_polls = 0
            last_event_watermark = 0
            last_state = ""


@workflow.defn
class DeferredHostedHarnessCancelWorkflow:
    @workflow.run
    async def run(
        self, input: DeferredHostedHarnessCancelInput
    ) -> HostedHarnessGatewayOutput:
        started_at = workflow.now()
        retry_window = timedelta(minutes=HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES)
        last_state = "cleaning_up"
        while True:
            try:
                outcome = await workflow.execute_activity(
                    "deferred_cancel_hosted_harness_attempt",
                    input,
                    task_queue=workflow.info().task_queue,
                    start_to_close_timeout=timedelta(minutes=4),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    result_type=HostedHarnessPollOutput,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                workflow.logger.warning(
                    "hosted_harness_deferred_cleanup_activity_error job_id=%s error=%s",
                    input.job_id,
                    exc,
                )
                outcome = HostedHarnessPollOutput(done=False, state=last_state)
            last_state = outcome.state
            if outcome.done:
                return HostedHarnessGatewayOutput(
                    job_id=input.job_id, state=outcome.state
                )
            elapsed = workflow.now() - started_at
            if elapsed >= retry_window:
                workflow.logger.warning(
                    "hosted_harness_cleanup_retry_exhausted alert=true job_id=%s attempt_id=%s elapsed_seconds=%s",
                    input.job_id,
                    "",
                    int(elapsed.total_seconds()),
                )
                return HostedHarnessGatewayOutput(
                    job_id=input.job_id, state=outcome.state
                )
            await workflow.sleep(timedelta(seconds=15))
