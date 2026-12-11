"""Change explanation workflow: read the series and where it changed, the
changes around then, compare and split them, decide, look at behaviour, and
save the snapshot."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from tfc.temporal.why.types import WhyFailInput, WhyRunInput

FAILED_MESSAGE = "The explanation could not be completed."
# The failures whose text is written for people: a licence refusal, an
# entitlement service that could not answer, a read that could not run, and
# a run stopped under the stage. Anything else shows FAILED_MESSAGE.
SHOWN_ERRORS = {
    "CapabilityDenied",
    "CapabilityUnavailable",
    "WhyReadError",
    "WhyStopped",
}
# The activities in run order; each reads what the ones before it kept.
STAGES = (
    "why_series",
    "why_events",
    "why_compare",
    "why_decompose",
    "why_explain",
    "why_behaviour",
    "why_save",
)
STAGE_ATTEMPTS = 3
STAGE_FIRST_WAIT = timedelta(seconds=5)
STAGE_RETRY = RetryPolicy(
    initial_interval=STAGE_FIRST_WAIT,
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=STAGE_ATTEMPTS,
    backoff_coefficient=2.0,
)
# A stage makes at most a handful of reads, each capped at 20 seconds.
STAGE_TIMEOUT = timedelta(minutes=3)
FAIL_TIMEOUT = timedelta(seconds=30)
# The longest a run can take when every attempt of every stage runs to its
# bound, with the waits between attempts (5 s, then 10 s) and the recorded
# failure. The run's time limit sits above it, so a failing stage reaches
# why_fail unless its activities waited on the shared queue for longer than
# the margin in all; time on the queue is not bounded here. Temporal then
# closes the run first and the lost-run sweep fails it with its own text.
STAGE_BUDGET = STAGE_TIMEOUT * STAGE_ATTEMPTS + sum(
    (STAGE_FIRST_WAIT * 2**attempt for attempt in range(STAGE_ATTEMPTS - 1)),
    timedelta(),
)
RUN_BUDGET = STAGE_BUDGET * len(STAGES) + FAIL_TIMEOUT


@workflow.defn
class WhyExplanationWorkflow:
    @workflow.run
    async def run(self, input: WhyRunInput) -> dict:
        try:
            for stage in STAGES:
                await workflow.execute_activity(
                    stage,
                    input,
                    start_to_close_timeout=STAGE_TIMEOUT,
                    retry_policy=STAGE_RETRY,
                )
        except ActivityError as exc:
            cause = getattr(exc, "cause", None)
            if isinstance(cause, ApplicationError) and cause.type in SHOWN_ERRORS:
                message = cause.message or FAILED_MESSAGE
                details = cause.details
            else:
                message = FAILED_MESSAGE
                details = ()
            await workflow.execute_activity(
                "why_fail",
                WhyFailInput(
                    explanation_id=input.explanation_id,
                    message=message,
                    code=str(details[0]) if details else "",
                ),
                start_to_close_timeout=FAIL_TIMEOUT,
            )
            raise
        return {"explanation_id": input.explanation_id}
