from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

from simulate.temporal.constants import (
    HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES,
    HOSTED_HARNESS_LAUNCH_HEARTBEAT_TIMEOUT_SECONDS,
    QUEUE_RUNNER,
)
from simulate.temporal.types.hosted_harness_gateway import (
    DeferredHostedHarnessCancelInput,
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
_LIVE_VIEW_CANCEL_PATCH = "hosted-harness-live-view-cancel"


@workflow.defn
class HostedHarnessGatewayWorkflow:
    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    @workflow.query
    def is_cancel_requested(self) -> bool:
        return self.cancel_requested

    def _is_cancel_requested(self) -> bool:
        return self.cancel_requested

    async def _wait(self, pause: timedelta, *, interruptible: bool = True) -> None:
        if not interruptible:
            await workflow.sleep(pause)
            return
        try:
            await workflow.wait_condition(self._is_cancel_requested, timeout=pause)
        except TimeoutError:
            pass

    def _maybe_continue_as_new(
        self,
        *,
        input: HostedHarnessGatewayInput,
        turns: int,
        attempt_id: str,
        backoff: float,
        cancel_started_at: datetime | None = None,
    ) -> None:
        # No outstanding activity or timer. A per-turn patch lets old histories
        # replay past the threshold, then rotate on the first eligible live turn
        # instead of changing a recorded poll command.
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
                        cancel_started_at_iso=(
                            cancel_started_at.isoformat()
                            if cancel_started_at is not None
                            else None
                        ),
                    ),
                )
            )

    async def _run_cancel_loop(
        self,
        input: HostedHarnessGatewayInput,
        attempt_input: HostedHarnessAttemptInput,
        *,
        backoff: float,
        turns: int = 0,
        cancel_started_at: datetime | None = None,
        live_view_cancel: bool = True,
    ) -> HostedHarnessGatewayOutput:
        started_at = cancel_started_at or workflow.now()
        retry_window = timedelta(minutes=HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES)
        last_state = "cleaning_up"
        while True:
            self._maybe_continue_as_new(
                input=input,
                turns=turns,
                attempt_id=attempt_input.attempt_id,
                backoff=backoff,
                cancel_started_at=started_at if live_view_cancel else None,
            )
            turns += 1
            if live_view_cancel:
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
                        input.job_id,
                        attempt_input.attempt_id,
                        exc,
                    )
                    outcome = HostedHarnessPollOutput(done=False, state=last_state)
            else:
                outcome = await workflow.execute_activity(
                    "cancel_hosted_harness_attempt",
                    attempt_input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=4),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    result_type=HostedHarnessPollOutput,
                )
            last_state = outcome.state
            if outcome.done:
                return HostedHarnessGatewayOutput(
                    job_id=input.job_id, state=outcome.state
                )
            if live_view_cancel:
                elapsed = workflow.now() - started_at
                if elapsed >= retry_window:
                    workflow.logger.warning(
                        "hosted_harness_cleanup_retry_exhausted alert=true job_id=%s attempt_id=%s elapsed_seconds=%s",
                        input.job_id,
                        attempt_input.attempt_id,
                        int(elapsed.total_seconds()),
                    )
                    return HostedHarnessGatewayOutput(
                        job_id=input.job_id, state=outcome.state
                    )
            await workflow.sleep(timedelta(seconds=15))

    @workflow.run
    async def run(self, input: HostedHarnessGatewayInput) -> HostedHarnessGatewayOutput:
        live_view_cancel = workflow.patched(_LIVE_VIEW_CANCEL_PATCH)
        turns = 0
        attempt_id: str | None = None
        backoff = input.initial_backoff_seconds
        cancel_started_at: datetime | None = None
        if input.checkpoint is not None:
            attempt_id = input.checkpoint.attempt_id
            backoff = input.checkpoint.backoff_seconds
            # A cancel signal can also arrive before run() starts.
            if input.checkpoint.cancel_requested:
                self.cancel_requested = True
            if input.checkpoint.cancel_started_at_iso:
                cancel_started_at = datetime.fromisoformat(
                    input.checkpoint.cancel_started_at_iso
                )
            input = replace(input, checkpoint=None)

        while True:
            if live_view_cancel and self._is_cancel_requested():
                return await self._run_cancel_loop(
                    input,
                    HostedHarnessAttemptInput(
                        attempt_id=attempt_id or "", job_id=input.job_id
                    ),
                    backoff=backoff,
                    turns=turns,
                    cancel_started_at=cancel_started_at,
                    live_view_cancel=True,
                )
            launch_canceled = False
            cancel_waiter: asyncio.Task[None] | None = None
            try:
                if attempt_id is None:
                    if live_view_cancel:
                        launch_handle = workflow.start_activity(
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
                        cancel_waiter = asyncio.create_task(
                            workflow.wait_condition(self._is_cancel_requested)
                        )
                        waitables: set[asyncio.Task[Any]] = {
                            launch_handle,
                            cancel_waiter,
                        }
                        done, _ = await asyncio.wait(
                            waitables, return_when=asyncio.FIRST_COMPLETED
                        )
                        if launch_handle not in done:
                            launch_handle.cancel()
                        launched = await launch_handle
                        launch_canceled = launched.canceled
                    else:
                        launched = await workflow.execute_activity(
                            "launch_hosted_harness_job",
                            input,
                            task_queue=QUEUE_RUNNER,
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
                        await self._wait(
                            timedelta(seconds=max(1.0, wait_seconds)),
                            interruptible=True,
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
                                            cancel_started_at_iso=(
                                                cancel_started_at.isoformat()
                                                if cancel_started_at is not None
                                                else None
                                            ),
                                        ),
                                    )
                                )
                            continue
                    else:
                        attempt_id = launched.attempt_id
            except ActivityError as exc:
                if live_view_cancel and self._is_cancel_requested():
                    return await self._run_cancel_loop(
                        input,
                        HostedHarnessAttemptInput(attempt_id="", job_id=input.job_id),
                        backoff=backoff,
                        turns=turns,
                        cancel_started_at=cancel_started_at,
                        live_view_cancel=True,
                    )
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
            finally:
                if cancel_waiter is not None and not cancel_waiter.done():
                    cancel_waiter.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await cancel_waiter

            assert attempt_id is not None
            attempt_input = HostedHarnessAttemptInput(
                attempt_id=attempt_id, job_id=input.job_id
            )
            if launch_canceled or (live_view_cancel and self._is_cancel_requested()):
                self.cancel_requested = True
                return await self._run_cancel_loop(
                    input,
                    attempt_input,
                    backoff=backoff,
                    turns=turns,
                    cancel_started_at=cancel_started_at,
                    live_view_cancel=live_view_cancel,
                )
            while True:
                self._maybe_continue_as_new(
                    input=input,
                    turns=turns,
                    attempt_id=attempt_id,
                    backoff=backoff,
                )
                if self._is_cancel_requested():
                    return await self._run_cancel_loop(
                        input,
                        attempt_input,
                        backoff=backoff,
                        turns=turns,
                        cancel_started_at=cancel_started_at,
                        live_view_cancel=live_view_cancel,
                    )
                turns += 1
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
                        attempt_id,
                        exc,
                    )
                    await self._wait(
                        timedelta(seconds=15), interruptible=live_view_cancel
                    )
                    continue
                if live_view_cancel and outcome.cancel_requested:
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
                await self._wait(timedelta(seconds=15), interruptible=live_view_cancel)
            await self._wait(timedelta(seconds=backoff), interruptible=live_view_cancel)
            backoff = min(backoff * 2, input.max_backoff_seconds)
            attempt_id = None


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
