"""Tests for auto-created AgentVersion preflight status on reading_failed."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.agent_version_steps import check_failure
from simulate.services.harness_design_review import (
    READING,
    REVIEW_KEY,
    fail_design_reading,
    reopen_reading,
)


def _make_env_and_runtime(
    *, definition_owner: str = "environment", same_env: bool = True
):
    org = Organization.objects.create(name=f"org-{uuid.uuid4().hex[:6]}")
    user = User.objects.create_user(
        email=f"u-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password",
        organization=org,
    )
    ws = Workspace.objects.create(
        name="default",
        organization=org,
        is_default=True,
        created_by=user,
    )
    defn = AgentDefinition.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        agent_name=f"agent-{uuid.uuid4().hex[:6]}",
        inbound=True,
        description="",
    )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=defn,
        organization=org,
        workspace=ws,
        version_number=1,
        description="",
        commit_message="",
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        agent_version=version,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex[:8]}",
        request_digest="sha256:" + "0" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={
            "metadata": {
                REVIEW_KEY: {
                    "status": READING,
                    "agent_version_id": str(version.id),
                    "created_at": datetime.now(UTC).isoformat(),
                }
            }
        },
        state=HostedHarnessJob.State.RECEIVED,
        seed=42,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        deadline_at=datetime.now(UTC) + timedelta(hours=1),
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        agent_definition=defn,
        agent_version=version,
        hash="sha256:" + uuid.uuid4().hex * 2,
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        agent_payload={
            "definition_owner": definition_owner,
            "created_for_environment": str(job.id) if same_env else str(uuid.uuid4()),
        },
    )
    return job, runtime


@pytest.mark.django_db
def test_fail_design_reading_marks_auto_created_agent_version_failed():
    job, runtime = _make_env_and_runtime()
    with (
        patch(
            "simulate.services.hosted_harness_key_retirement."
            "schedule_job_sandbox_key_retirement"
        ),
        patch("simulate.services.hosted_harness.project_terminal_job_onto_run"),
        patch("simulate.utils.websocket_notifications.schedule_agent_runtime_update"),
    ):
        assert fail_design_reading(
            str(job.id),
            code="agent_unreadable",
            message="Could not read agent entrypoint.",
            retryable=True,
        )

    runtime.refresh_from_db()
    assert runtime.preflight_status == HarnessAgentVersionRuntime.PreflightStatus.FAILED
    failure = check_failure(runtime)
    assert failure is not None
    assert failure["code"] == "agent_unreadable"
    assert failure["message"] == "Could not read agent entrypoint."
    assert failure["retryable"] is True

    with patch("simulate.utils.websocket_notifications.schedule_agent_runtime_update"):
        reopen_reading(job)
    runtime.refresh_from_db()
    assert runtime.preflight_status == HarnessAgentVersionRuntime.PreflightStatus.PASSED
    assert check_failure(runtime) is None


@pytest.mark.django_db
def test_fail_design_reading_leaves_connected_or_foreign_agent_version_passed():
    for kwargs in (
        {"definition_owner": "connected", "same_env": True},
        {"definition_owner": "environment", "same_env": False},
    ):
        job, runtime = _make_env_and_runtime(**kwargs)
        with (
            patch(
                "simulate.services.hosted_harness_key_retirement."
                "schedule_job_sandbox_key_retirement"
            ),
            patch("simulate.services.hosted_harness.project_terminal_job_onto_run"),
            patch(
                "simulate.utils.websocket_notifications.schedule_agent_runtime_update"
            ),
        ):
            assert fail_design_reading(
                str(job.id),
                code="agent_unreadable",
                message="Reading failed.",
                retryable=False,
            )

        runtime.refresh_from_db()
        assert (
            runtime.preflight_status
            == HarnessAgentVersionRuntime.PreflightStatus.PASSED
        )
        assert check_failure(runtime) is None
