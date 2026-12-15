"""Tests for direct gateway cancellation fallback when a check run cancel signal fails."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from simulate.models.hosted_harness import HostedHarnessJob
from simulate.services import agent_fix_runs
from simulate.services import hosted_harness_gateway


def test_cancel_check_run_workflow_falls_back_to_gateway_cancel_when_signal_raises():
    fake_job = MagicMock(id="run-123")
    mock_qs = MagicMock()
    mock_qs.exclude.return_value.first.return_value = fake_job
    mock_gw = MagicMock()

    with (
        patch.object(
            agent_fix_runs,
            "cancel_hosted_harness_gateway_workflow",
            side_effect=RuntimeError("temporal unavailable"),
        ),
        patch.object(
            agent_fix_runs.HostedHarnessJob.no_workspace_objects,
            "filter",
            return_value=mock_qs,
        ),
        patch.object(
            agent_fix_runs,
            "HostedHarnessGateway",
            return_value=mock_gw,
        ),
    ):
        agent_fix_runs.cancel_check_run_workflow("run-123")

    mock_gw.cancel.assert_called_once_with(fake_job, reason="fix_ended")


@pytest.mark.django_db
def test_cancel_check_run_workflow_real_gateway_cancel_marks_job_canceled(
    organization, workspace
):
    job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        seed=0,
        scenario_count=1,
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(minutes=10),
        organization=organization,
        workspace=workspace,
        state=HostedHarnessJob.State.QUEUED,
        payload={},
    )

    with (
        patch.object(
            agent_fix_runs,
            "cancel_hosted_harness_gateway_workflow",
            side_effect=RuntimeError("temporal unavailable"),
        ),
        patch.object(
            hosted_harness_gateway,
            "get_sandbox_provider",
            return_value=MagicMock(),
        ),
    ):
        agent_fix_runs.cancel_check_run_workflow(job.id)

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CANCELED
