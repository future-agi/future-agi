"""Topics setup workflow. Only its preview stage exists: find topics on a
sample of a project's sessions and keep what was found for the setup page.
Turning Topics on is a later stage."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from tfc.temporal.topics.types import TopicSetupFailInput, TopicSetupInput

# The failures whose detail is a code the setup page explains. Anything else,
# a timeout or an error the SDK raises itself, reads as a failed preview.
SHOWN_ERRORS = {"CapabilityDenied", "TopicsPreviewError"}
# A preview reads up to 500 sessions on the fast model and names its topics
# on the thinking model; a provider that hangs makes each call wait out its
# timeouts. Heartbeats notice a lost worker sooner.
PREVIEW_TIMEOUT = timedelta(minutes=60)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
# Every attempt reads the sample again, so a failure the worker can name is
# not retried; one more attempt covers a lost worker or a passing fault.
PREVIEW_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=2,
    backoff_coefficient=2.0,
)


@workflow.defn
class TopicSetupWorkflow:
    @workflow.run
    async def run(self, input: TopicSetupInput) -> dict:
        try:
            result: dict = await workflow.execute_activity(
                "topics_setup_preview",
                input,
                start_to_close_timeout=PREVIEW_TIMEOUT,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=PREVIEW_RETRY,
            )
            return result
        except ActivityError as exc:
            cause = getattr(exc, "cause", None)
            shown = isinstance(cause, ApplicationError) and cause.type in SHOWN_ERRORS
            details = cause.details if shown and cause is not None else ()
            await workflow.execute_activity(
                "topics_setup_preview_fail",
                TopicSetupFailInput(
                    preview_id=input.preview_id,
                    code=str(details[0]) if details else "",
                ),
                start_to_close_timeout=timedelta(seconds=30),
            )
            raise
