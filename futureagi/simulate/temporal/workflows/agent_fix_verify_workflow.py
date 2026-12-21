from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, CancelledError

from simulate.temporal.constants import AGENT_FIX_VERIFY_TICK_SECONDS, QUEUE_RUNNER
from simulate.temporal.types.agent_fix import (
    AgentFixCloseInput,
    AgentFixVerifyInput,
    AgentFixVerifyLook,
)

_LOOK_RETRY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(seconds=30),
)
_OUTAGE_PAUSE = timedelta(seconds=30)
_MAX_OUTAGE_ERRORS = 10
_MAX_POLL_TURNS = 500
_BOUNDED_HISTORY_PATCH = "agent-fix-verify-bounded-history-v1"


@workflow.defn
class AgentFixVerifyWorkflow:
    """Drives a sandbox-free verify-change run: starts its check run, polls until
    completion, scores the candidate verdict, and wakes immediately on cancel."""

    def __init__(self) -> None:
        self.cancel_requested = False

    @workflow.signal
    def cancel(self) -> None:
        self.cancel_requested = True

    async def _wait(self, pause: timedelta) -> None:
        """Sleep without holding a worker slot; a cancel signal wakes immediately."""
        try:
            await workflow.wait_condition(lambda: self.cancel_requested, timeout=pause)
        except TimeoutError:
            pass

    @workflow.run
    async def run(self, input: AgentFixVerifyInput) -> None:
        if input.needs_recheck_prepare and not self.cancel_requested:
            try:
                prep = await workflow.execute_activity(
                    "prepare_agent_fix_recheck",
                    input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=_LOOK_RETRY,
                    result_type=AgentFixVerifyLook,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                await workflow.execute_activity(
                    "close_agent_fix_run",
                    AgentFixCloseInput(
                        fix_run_id=input.fix_run_id,
                        state="failed",
                        code="fix_recheck_prepare_failed",
                        message="Could not prepare the saved change on the current agent version.",
                    ),
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=1),
                    schedule_to_close_timeout=timedelta(hours=1),
                    retry_policy=RetryPolicy(maximum_interval=timedelta(minutes=1)),
                )
                return
            if prep.done:
                return
        use_bounded_history = workflow.patched(_BOUNDED_HISTORY_PATCH)
        consecutive_errors = 0
        poll_turns = 0
        while not self.cancel_requested:
            if (
                use_bounded_history
                and poll_turns > 0
                and consecutive_errors == 0
                and (
                    poll_turns >= _MAX_POLL_TURNS
                    or workflow.info().is_continue_as_new_suggested()
                )
            ):
                workflow.continue_as_new(replace(input, needs_recheck_prepare=False))
            try:
                look = await workflow.execute_activity(
                    "advance_agent_fix_verify",
                    input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=_LOOK_RETRY,
                    result_type=AgentFixVerifyLook,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                consecutive_errors += 1
                workflow.logger.warning(
                    "Agent fix verify %s unavailable (%d/%d): %s",
                    input.fix_run_id,
                    consecutive_errors,
                    _MAX_OUTAGE_ERRORS,
                    exc,
                )
                if consecutive_errors >= _MAX_OUTAGE_ERRORS:
                    await workflow.execute_activity(
                        "close_agent_fix_run",
                        AgentFixCloseInput(
                            fix_run_id=input.fix_run_id,
                            state="failed",
                            code="fix_verify_unavailable",
                            message="Verification could not be advanced after repeated errors.",
                        ),
                        task_queue=QUEUE_RUNNER,
                        start_to_close_timeout=timedelta(minutes=1),
                        schedule_to_close_timeout=timedelta(hours=1),
                        retry_policy=RetryPolicy(maximum_interval=timedelta(minutes=1)),
                    )
                    return
                await self._wait(_OUTAGE_PAUSE)
                continue
            consecutive_errors = 0
            if look.done:
                return
            poll_turns += 1
            await self._wait(timedelta(seconds=AGENT_FIX_VERIFY_TICK_SECONDS))
        await workflow.execute_activity(
            "close_agent_fix_run",
            AgentFixCloseInput(fix_run_id=input.fix_run_id, state="stopped"),
            task_queue=QUEUE_RUNNER,
            start_to_close_timeout=timedelta(minutes=1),
            schedule_to_close_timeout=timedelta(hours=1),
            retry_policy=RetryPolicy(maximum_interval=timedelta(minutes=1)),
        )
