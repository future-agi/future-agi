"""Start Topics setup workflows."""

from datetime import timedelta

from tfc.temporal.common.client import start_workflow_sync
from tfc.temporal.topics.types import TopicSetupInput
from tfc.temporal.topics.workflows import TopicSetupWorkflow

# The longest a preview may run, both attempts and recording a failure
# included; Temporal closes it then.
PREVIEW_RUN_TIMEOUT = timedelta(hours=2, minutes=10)


def preview_workflow_id(preview_id) -> str:
    return f"topics-setup-preview-{preview_id}"


def start_setup_preview(input: TopicSetupInput, task_queue: str = "tasks_xl") -> str:
    workflow_id = preview_workflow_id(input.preview_id)
    start_workflow_sync(
        TopicSetupWorkflow,
        input,
        workflow_id=workflow_id,
        task_queue=task_queue,
        cancel_existing=False,
        execution_timeout=PREVIEW_RUN_TIMEOUT,
    )
    return workflow_id
