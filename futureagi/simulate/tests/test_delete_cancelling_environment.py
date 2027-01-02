"""Tests for deleting cancelling environments and Cancelling vs Finalizing row stage parity."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.constants.harness_environment import STAGE_CANCELLING
from simulate.constants.hosted_harness import DELETE_CANCEL_REASON, USER_CANCELED
from simulate.models import (
    AgentDefinition,
    HostedHarnessJob,
    RunStopRecord,
    RunTest,
)
from simulate.selectors.agent_environments import (
    environment_jobs,
    listed_environment_jobs,
)
from simulate.services.agent_overview import version_list_context
from simulate.services.harness_environment import environment_row, row_stage_for
from simulate.services.hosted_harness import (
    delete_environment,
    finish_deferred_delete,
    record_cleanup,
    register_attempt,
    request_cancellation,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.hosted_job_payloads import hosted_job_payload

CANCEL_WORKFLOW = "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"
DEFERRED_CANCEL = (
    "simulate.tasks.hosted_harness_cancel.schedule_deferred_harness_cancel"
)
ENVIRONMENTS_URL = "/simulate/api/harness-environments/"


def _fake_row_job(
    *,
    state: str,
    current_stage: str,
    cancel_requested_at: datetime | None = None,
    payload: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        state=state,
        current_stage=current_stage,
        cancel_requested_at=cancel_requested_at,
        payload=payload or {},
    )


@pytest.mark.parametrize(
    ("state", "current_stage"),
    [
        (HostedHarnessJob.State.CLEANING_UP, "cleaning_up"),
        (HostedHarnessJob.State.RUNNING, "running"),
        (HostedHarnessJob.State.PROVISIONING, "generating_scenarios"),
        (HostedHarnessJob.State.PARKED, "awaiting_user_input"),
    ],
)
def test_row_stage_for_reports_cancelling_when_non_terminal_cancel_requested(
    state: str, current_stage: str
) -> None:
    job = _fake_row_job(
        state=state,
        current_stage=current_stage,
        cancel_requested_at=datetime(2026, 12, 29, 8, 0, 0, tzinfo=UTC),
        payload={"metadata": {"design_review": {"status": "reading"}}},
    )

    assert row_stage_for(job, source_review=None) == STAGE_CANCELLING


def test_row_stage_for_keeps_cleaning_up_for_normal_post_manifest_finalization() -> (
    None
):
    job = _fake_row_job(
        state=HostedHarnessJob.State.CLEANING_UP,
        current_stage="cleaning_up",
        cancel_requested_at=None,
    )

    assert row_stage_for(job, source_review=None) == "cleaning_up"


@pytest.mark.parametrize(
    ("state", "current_stage"),
    [
        (HostedHarnessJob.State.CANCELED, "canceled"),
        (HostedHarnessJob.State.COMPLETED, "completed"),
        (HostedHarnessJob.State.FAILED, "failed"),
    ],
)
def test_row_stage_for_preserves_terminal_stage_even_with_cancel_requested_at(
    state: str, current_stage: str
) -> None:
    job = _fake_row_job(
        state=state,
        current_stage=current_stage,
        cancel_requested_at=datetime(2026, 12, 29, 8, 0, 0, tzinfo=UTC),
    )

    assert row_stage_for(job, source_review=None) == current_stage


def _create_env_job(
    organization,
    workspace,
    *,
    run_test=None,
    state=None,
    current_stage=None,
    payload=None,
    **fields,
):
    resolved_state = state or HostedHarnessJob.State.RUNNING
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=f"cancel-delete-{uuid4()}",
        request_digest=f"sha256:{'0' * 64}",
        schema_version="1.4",
        payload=payload or hosted_job_payload(),
        state=resolved_state,
        current_stage=current_stage or resolved_state,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=run_test,
        **fields,
    )


@pytest.mark.django_db
def test_environment_jobs_leaves_out_only_the_environment_being_deleted(
    organization, workspace
) -> None:
    running = _create_env_job(organization, workspace)
    stopped = _create_env_job(organization, workspace, cancel_reason=USER_CANCELED)
    _create_env_job(organization, workspace, cancel_reason=DELETE_CANCEL_REASON)

    listed = environment_jobs().filter(organization=organization)

    assert set(listed.values_list("id", flat=True)) == {running.id, stopped.id}


@pytest.mark.django_db
def test_version_list_does_not_count_an_environment_being_deleted(
    organization, workspace
) -> None:
    agent = AgentDefinition.objects.create(
        agent_name="Version Count Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(
        description="v1", commit_message="v1", status="active"
    )
    run_test = RunTest.objects.create(
        name="Version Count Run Test",
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        agent_version=version,
    )
    _create_env_job(organization, workspace, agent_version=version)
    _create_env_job(
        organization,
        workspace,
        agent_version=version,
        cancel_reason=DELETE_CANCEL_REASON,
    )
    _create_env_job(
        organization,
        workspace,
        run_test=run_test,
        cancel_reason=DELETE_CANCEL_REASON,
    )

    counts = version_list_context([version])["environments_count"]

    assert counts == {version.id: 1}


@pytest.mark.django_db
def test_deleting_a_cancelling_environment_sends_an_update(
    organization, workspace
) -> None:
    env_job = _create_env_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.CLEANING_UP,
        cancel_requested_at=timezone.now(),
        cancel_reason=USER_CANCELED,
    )

    with patch("simulate.signals.schedule_environment_update") as send_update:
        request_cancellation(env_job, DELETE_CANCEL_REASON)

    send_update.assert_called_once()
    assert send_update.call_args.kwargs["environment_id"] == env_job.id


@pytest.mark.django_db
def test_deleting_cancelling_environment_hides_immediately_and_soft_deletes_on_cleanup(
    auth_client, organization, workspace
) -> None:
    agent = AgentDefinition.objects.create(
        agent_name="Cancel Delete Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    run_test = RunTest.objects.create(
        name="Cancel Delete Run Test",
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    env_job = _create_env_job(
        organization,
        workspace,
        run_test=run_test,
        state=HostedHarnessJob.State.RUNNING,
    )
    attempt = register_attempt(
        env_job.id,
        endpoint_base_url="https://example.test",
        provider_ref="sbx-cancel-delete",
    ).attempt

    env_job = request_cancellation(env_job, USER_CANCELED)
    assert env_job.state == HostedHarnessJob.State.CLEANING_UP
    assert env_job.cancel_reason == USER_CANCELED
    assert environment_row(env_job)["stage"] == STAGE_CANCELLING
    assert listed_environment_jobs().filter(id=env_job.id).exists()

    with patch(CANCEL_WORKFLOW):
        response = auth_client.delete(
            f"{ENVIRONMENTS_URL}{env_job.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 204
    env_job.refresh_from_db()
    assert env_job.cancel_reason == DELETE_CANCEL_REASON
    assert env_job.deleted is False
    assert not environment_jobs().filter(id=env_job.id).exists()
    assert not listed_environment_jobs().filter(id=env_job.id).exists()

    listed_response = auth_client.get(
        ENVIRONMENTS_URL, HTTP_X_WORKSPACE_ID=str(workspace.id)
    )
    assert listed_response.status_code == 200
    assert str(env_job.id) not in {
        row["id"] for row in listed_response.json()["results"]
    }
    assert (
        auth_client.get(
            f"{ENVIRONMENTS_URL}{env_job.id}/", HTTP_X_WORKSPACE_ID=str(workspace.id)
        ).status_code
        == 404
    )

    record_cleanup(
        attempt.id,
        provider_ref="sbx-cancel-delete",
        verified_absent=True,
    )
    settled = HostedHarnessJob._base_manager.get(id=env_job.id)
    assert settled.state == HostedHarnessJob.State.CANCELED
    assert settled.deleted is True
    assert settled.deleted_at is not None
    assert RunTest.all_objects.get(id=run_test.id).deleted is True


@pytest.mark.django_db
def test_deleting_environment_upgrades_cancelling_child_run_reason(
    organization, workspace
) -> None:
    env_job = _create_env_job(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
    )
    child_run = _create_env_job(
        organization,
        workspace,
        environment=env_job,
        state=HostedHarnessJob.State.RUNNING,
    )
    child_run = request_cancellation(child_run, USER_CANCELED)
    assert child_run.state == HostedHarnessJob.State.CLEANING_UP
    assert child_run.cancel_reason == USER_CANCELED

    with patch(CANCEL_WORKFLOW):
        delete_environment(env_job)

    child_run.refresh_from_db()
    assert child_run.cancel_reason == DELETE_CANCEL_REASON
    child_run.state = HostedHarnessJob.State.CANCELED
    fields = finish_deferred_delete(child_run)
    assert fields == ["deleted", "deleted_at"]
    assert child_run.deleted is True


def _sandbox_environment(
    organization, workspace, *, cancelling: bool, registered: bool = False
) -> HostedHarnessJob:
    run_test = RunTest.objects.create(
        name="Direct Cancel Run Test",
        organization=organization,
        workspace=workspace,
    )
    env_job = _create_env_job(
        organization,
        workspace,
        run_test=run_test,
        payload={
            **hosted_job_payload(),
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        },
    )
    if registered:
        register_attempt(env_job.id, endpoint_base_url="https://example.test")
    if cancelling:
        env_job = request_cancellation(env_job, USER_CANCELED)
    return env_job


@pytest.mark.django_db
@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("cancelling", [False, True])
def test_deleting_an_environment_without_a_workflow_answers_and_confirms_the_stop(
    auth_client, organization, workspace, cancelling, registered
) -> None:
    env_job = _sandbox_environment(
        organization, workspace, cancelling=cancelling, registered=registered
    )

    with (
        patch(CANCEL_WORKFLOW, side_effect=RuntimeError("workflow not found")),
        patch(DEFERRED_CANCEL, return_value=False),
    ):
        response = auth_client.delete(
            f"{ENVIRONMENTS_URL}{env_job.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 204
    ended = HostedHarnessJob._base_manager.get(id=env_job.id)
    assert ended.deleted is True
    assert ended.state == HostedHarnessJob.State.CANCELED
    assert ended.cancel_reason == DELETE_CANCEL_REASON
    assert (
        ended.cancel_confirmed_by == HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT
    )
    assert ended.cancel_confirmed_at is not None
    stop = RunStopRecord.no_workspace_objects.get(job_id=env_job.id)
    assert stop.status == RunStopRecord.Status.CONFIRMED
    assert RunTest.all_objects.get(id=env_job.run_test_id).deleted is True


@pytest.mark.django_db
@pytest.mark.parametrize("hidden_first", [False, True])
@pytest.mark.parametrize("cancelling", [False, True])
def test_a_failed_direct_cancel_is_logged_and_still_hides_the_environment(
    auth_client, organization, workspace, cancelling, hidden_first
) -> None:
    env_job = _sandbox_environment(organization, workspace, cancelling=cancelling)

    def fail(_gateway, job, **_kwargs):
        if hidden_first:
            HostedHarnessJob._base_manager.filter(id=job.id).update(deleted=True)
        raise RuntimeError("sandbox provider unreachable")

    with (
        patch(CANCEL_WORKFLOW, side_effect=RuntimeError("workflow not found")),
        patch(DEFERRED_CANCEL, return_value=False),
        patch.object(HostedHarnessGateway, "cancel", fail),
        patch("simulate.services.hosted_harness.logger") as log,
    ):
        response = auth_client.delete(
            f"{ENVIRONMENTS_URL}{env_job.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 204
    assert HostedHarnessJob._base_manager.get(id=env_job.id).deleted is True
    log.exception.assert_called_with(
        "hosted_harness_delete_direct_cancel_failed", job_id=str(env_job.id)
    )
