"""Start change explanation workflows, and ask whether one still runs."""

from datetime import timedelta

from tfc.temporal.common.client import start_workflow_sync
from tfc.temporal.why.types import QUEUE, WhyRunInput
from tfc.temporal.why.workflows import WhyExplanationWorkflow

# Each stage makes a few reads that ClickHouse caps at 20 seconds, so a run
# takes minutes. Temporal closes one still going at this limit, which sits
# above every stage's retries in a row (workflows.RUN_BUDGET) but does not
# count time the activities wait on the queue; the lost-run sweep then fails
# the explanation. The view stops joining an open run after
# explanations.ACTIVE_RUN_WINDOW, which is no shorter.
RUN_TIMEOUT = timedelta(minutes=75)


def workflow_id_for(explanation_id) -> str:
    return f"why-explanation-{explanation_id}"


def start_why_explanation(explanation_id: str) -> str:
    workflow_id = workflow_id_for(explanation_id)
    start_workflow_sync(
        WhyExplanationWorkflow,
        WhyRunInput(explanation_id=str(explanation_id)),
        workflow_id=workflow_id,
        task_queue=QUEUE,
        cancel_existing=False,
        execution_timeout=RUN_TIMEOUT,
    )
    return workflow_id


def describe_why_explanation_sync(workflow_id: str) -> str:
    """``WF_PROGRESSING`` while an explanation's workflow runs, else
    ``WF_CLOSED`` or ``WF_ABSENT``, as for an Insights report. An unreachable
    Temporal raises."""
    from tfc.temporal.insights.client import describe_insight_run_sync

    return describe_insight_run_sync(workflow_id)
