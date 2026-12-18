from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, CancelledError

from simulate.temporal.constants import AGENT_FIX_ISSUE_TICK_SECONDS, QUEUE_RUNNER
from simulate.temporal.types.agent_fix import AgentFixIssueInput, AgentFixIssueLook

_LOOK_RETRY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(seconds=30),
)
_OUTAGE_PAUSE = timedelta(seconds=30)
_MAX_OUTAGE_ERRORS = 10
_MAX_POLL_TURNS = 500
_BOUNDED_HISTORY_PATCH = "agent-fix-issue-bounded-history-v1"


@workflow.defn
class AgentFixIssueWorkflow:
    """Waits for a Run Epoch from an issue to finish its baseline run, then lets
    simulate.services.agent_fix_issue launch the epoch from it. Each look is one
    activity; the job ends itself when it takes too long to start its epoch, whatever
    holds it up."""

    @workflow.run
    async def run(self, input: AgentFixIssueInput) -> None:
        use_bounded_history = workflow.patched(_BOUNDED_HISTORY_PATCH)
        consecutive_errors = 0
        poll_turns = 0
        while True:
            if (
                use_bounded_history
                and poll_turns > 0
                and consecutive_errors == 0
                and (
                    poll_turns >= _MAX_POLL_TURNS
                    or workflow.info().is_continue_as_new_suggested()
                )
            ):
                workflow.continue_as_new(input)
            try:
                look = await workflow.execute_activity(
                    "advance_agent_fix_issue",
                    input,
                    task_queue=QUEUE_RUNNER,
                    # A launch reads the run's spans and starts the epoch's workflow.
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=_LOOK_RETRY,
                    result_type=AgentFixIssueLook,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                consecutive_errors += 1
                # An outage: the job's own patience still ends it once the database answers.
                workflow.logger.warning(
                    "Agent fix issue job %s unavailable (%d/%d): %s",
                    input.job_id,
                    consecutive_errors,
                    _MAX_OUTAGE_ERRORS,
                    exc,
                )
                if use_bounded_history and consecutive_errors >= _MAX_OUTAGE_ERRORS:
                    workflow.logger.error(
                        "Agent fix issue job %s ending after %d consecutive errors",
                        input.job_id,
                        consecutive_errors,
                    )
                    return
                await workflow.sleep(_OUTAGE_PAUSE)
                continue
            consecutive_errors = 0
            if look.done:
                return
            poll_turns += 1
            await workflow.sleep(timedelta(seconds=AGENT_FIX_ISSUE_TICK_SECONDS))
