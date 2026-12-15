"""Commit-hook WebSocket event tests for Simulate Environment status updates."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from django.db import transaction
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import (
    HarnessSourceReview,
    HarnessSourceScenarioGeneration,
    HostedHarnessConversation,
    HostedHarnessJob,
    RunTest,
    TestExecution,
)
from simulate.services.harness_fit import FitProgress
from simulate.services.harness_source_generation import process as process_generation
from simulate.services.hosted_harness import fail_unscheduled, fail_unscheduled_run
from sockets.org_scope import environment_updates_group

pytestmark = pytest.mark.django_db


def _group_calls(mock_layer: MagicMock) -> list[tuple[str, dict]]:
    return [
        (call.args[0], call.args[1]["payload"])
        for call in mock_layer.group_send.call_args_list
    ]


def _make_job(
    organization: Organization,
    workspace: Workspace | None,
    *,
    state: str = HostedHarnessJob.State.QUEUED,
    current_stage: str = "queued",
    environment: HostedHarnessJob | None = None,
    run_test: RunTest | None = None,
    test_execution: TestExecution | None = None,
) -> HostedHarnessJob:
    now = timezone.now()
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=environment,
        run_id=uuid4(),
        idempotency_key=f"ws-test-{uuid4().hex}",
        request_digest="sha256:" + "0" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {"secret_token": "must-not-leak"}},
        state=state,
        current_stage=current_stage,
        seed=42,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        run_test=run_test,
        test_execution=test_execution,
    )


class _ForcedRollbackError(RuntimeError):
    pass


def test_harness_job_status_change_publishes_to_workspace_group_only(
    organization, workspace, user, django_capture_on_commit_callbacks
):
    other_org = Organization.objects.create(name=f"Other Org {uuid4().hex[:8]}")
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Other WS {uuid4().hex[:8]}",
        organization=organization,
        created_by=user,
    )
    job = _make_job(organization, workspace)
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with pytest.raises(_ForcedRollbackError):
            with transaction.atomic():
                job.state = HostedHarnessJob.State.RUNNING
                job.current_stage = "authoring"
                job.save(update_fields=["state", "current_stage", "updated_at"])
                raise _ForcedRollbackError("rollback")

    assert _group_calls(layer) == []

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with transaction.atomic():
            job.state = HostedHarnessJob.State.RUNNING
            job.current_stage = "authoring"
            job.save(update_fields=["state", "current_stage", "updated_at"])

    calls = _group_calls(layer)
    assert len(calls) == 1
    group_name, payload = calls[0]
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert group_name == expected_group
    assert group_name != environment_updates_group(other_org.id, workspace.id)
    assert group_name != environment_updates_group(organization.id, other_workspace.id)
    assert payload["type"] == "environment_update"
    assert payload["data"]["resource"] == "harness_job"
    assert payload["data"]["job_id"] == str(job.id)
    assert payload["data"]["environment_id"] == str(job.id)
    assert payload["data"]["state"] == HostedHarnessJob.State.RUNNING
    assert payload["data"]["stage"] == "authoring"
    assert "must-not-leak" not in str(payload)
    assert "payload" not in payload["data"]


def test_queryset_update_fail_unscheduled_and_fail_unscheduled_run_publish(
    organization, workspace, django_capture_on_commit_callbacks
):
    env_job = _make_job(organization, workspace)
    run_test = RunTest.no_workspace_objects.create(
        name=f"RunTest {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.PENDING
    )
    run_job = _make_job(
        organization,
        workspace,
        environment=env_job,
        run_test=run_test,
        test_execution=execution,
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert fail_unscheduled(env_job, "scheduler unavailable") is not None
        assert fail_unscheduled_run(run_job) is True

    calls = _group_calls(layer)
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert all(group == expected_group for group, _ in calls)
    resources = [payload["data"]["resource"] for _, payload in calls]
    assert resources.count("harness_job") == 2
    assert resources.count("simulation_run") == 1
    sim_event = next(
        payload for _, payload in calls if payload["data"]["resource"] == "simulation_run"
    )
    assert sim_event["data"]["test_execution_id"] == str(execution.id)
    assert sim_event["data"]["state"] == TestExecution.ExecutionStatus.FAILED


def test_null_workspace_job_publishes_to_org_group_only(
    organization, workspace, django_capture_on_commit_callbacks
):
    job = _make_job(organization, None)
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        job.state = HostedHarnessJob.State.COMPLETED
        job.current_stage = "completed"
        job.save(update_fields=["state", "current_stage", "updated_at"])

    calls = _group_calls(layer)
    assert len(calls) == 1
    group_name, payload = calls[0]
    assert group_name == environment_updates_group(organization.id, None)
    assert group_name != environment_updates_group(organization.id, workspace.id)
    assert payload["data"]["workspace_id"] is None


def test_conversation_source_review_and_generation_publish_to_right_group(
    organization, workspace, django_capture_on_commit_callbacks
):
    job = _make_job(organization, workspace, state=HostedHarnessJob.State.COMPLETED)
    conversation = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        state=HostedHarnessConversation.State.WARM_IDLE,
    )
    review = HarnessSourceReview.objects.create(
        organization=organization,
        workspace=workspace,
        owner=job,
        owner_kind=HarnessSourceReview.Owner.ENVIRONMENT,
        state=HarnessSourceReview.State.READING,
        basis={"version": 1},
        expires_at=timezone.now() + timedelta(hours=1),
    )
    generation = HarnessSourceScenarioGeneration.objects.create(
        review=review,
        state=HarnessSourceScenarioGeneration.State.QUEUED,
        requested_count=5,
        source_digest="sha256:" + "b" * 64,
        basis={"version": 1},
    )
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        conversation.state = HostedHarnessConversation.State.RESPONDING
        conversation.save(update_fields=["state", "updated_at"])

        review.state = HarnessSourceReview.State.READY
        review.save(update_fields=["state"])

        with patch(
            "simulate.services.harness_source_generation._basis",
            return_value={"version": 2},
        ):
            process_generation(generation.id)

    calls = _group_calls(layer)
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert calls
    assert all(group == expected_group for group, _ in calls)
    resources = [payload["data"]["resource"] for _, payload in calls]
    assert "conversation" in resources
    assert "source_review" in resources
    assert "source_generation" in resources
    gen_states = [
        payload["data"]["state"]
        for _, payload in calls
        if payload["data"]["resource"] == "source_generation"
    ]
    assert HarnessSourceScenarioGeneration.State.RUNNING in gen_states
    assert HarnessSourceScenarioGeneration.State.STALE in gen_states


def test_fit_progress_publishes_release_fit_updates_to_workspace_group(
    organization, workspace
):
    layer = MagicMock(group_send=AsyncMock())
    with patch(
        "simulate.utils.websocket_notifications.get_channel_layer",
        return_value=layer,
    ):
        progress = FitProgress.for_request(
            organization, "prog-123", workspace=workspace
        )
        progress.start("agent")
        progress.done("agent")

    calls = _group_calls(layer)
    expected_group = environment_updates_group(organization.id, workspace.id)
    assert len(calls) == 3
    assert all(group == expected_group for group, _ in calls)
    assert all(payload["data"]["resource"] == "release_fit" for _, payload in calls)
    assert all(payload["data"]["progress_id"] == "prog-123" for _, payload in calls)
