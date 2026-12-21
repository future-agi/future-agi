"""The Topics setup workflow's preview stage, run on Temporal's test server
with stub activities: a preview that finds topics ends there, and one that
fails records its reason code (or none, for a failure the setup page can't
explain) before the workflow fails."""

from __future__ import annotations

import os
import uuid

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.topics.types import TopicSetupFailInput, TopicSetupInput
from tfc.temporal.topics.workflows import TopicSetupWorkflow

QUEUE = "topics-setup-test"


class Stages:
    def __init__(self, error=None):
        self.error = error
        self.previewed = []
        self.failed = []

    @activity.defn(name="topics_setup_preview")
    async def preview(self, input: TopicSetupInput) -> dict:
        self.previewed.append(input)
        if self.error is not None:
            raise self.error
        return {"status": "done", "topics": 3}

    @activity.defn(name="topics_setup_preview_fail")
    async def fail(self, input: TopicSetupFailInput) -> None:
        self.failed.append(input)


async def _run(stages):
    options = {}
    if os.environ.get("TEMPORAL_TEST_SERVER"):
        options["test_server_existing_path"] = os.environ["TEMPORAL_TEST_SERVER"]
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[TopicSetupWorkflow],
            activities=[stages.preview, stages.fail],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            return await env.client.execute_workflow(
                TopicSetupWorkflow.run,
                TopicSetupInput(
                    preview_id="preview-1",
                    organization_id="org-1",
                    project_id="project-1",
                ),
                id=f"topics-setup-test-{uuid.uuid4()}",
                task_queue=QUEUE,
            )


@pytest.mark.asyncio
async def test_a_preview_that_finds_topics_is_not_failed():
    stages = Stages()

    result = await _run(stages)

    assert result == {"status": "done", "topics": 3}
    assert len(stages.previewed) == 1
    assert stages.failed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (
            ApplicationError(
                "embeddings_unavailable",
                "embeddings_unavailable",
                type="TopicsPreviewError",
                non_retryable=True,
            ),
            "embeddings_unavailable",
        ),
        (
            ApplicationError(
                "Topics isn't available to this organization.",
                "license",
                type="CapabilityDenied",
                non_retryable=True,
            ),
            "license",
        ),
        # Anything else reads as a failed preview, without its text.
        (
            ApplicationError("db at 10.0.0.7 refused", "secret", non_retryable=True),
            "",
        ),
    ],
    ids=["named", "licence", "other"],
)
async def test_a_failed_preview_records_its_code_and_fails(error, code):
    stages = Stages(error=error)

    with pytest.raises(WorkflowFailureError):
        await _run(stages)

    assert len(stages.previewed) == 1
    assert stages.failed == [TopicSetupFailInput(preview_id="preview-1", code=code)]


@pytest.mark.asyncio
async def test_a_failure_the_worker_can_retry_is_tried_once_more():
    stages = Stages(error=RuntimeError("worker lost"))

    with pytest.raises(WorkflowFailureError):
        await _run(stages)

    assert len(stages.previewed) == 2
    assert stages.failed == [TopicSetupFailInput(preview_id="preview-1", code="")]
