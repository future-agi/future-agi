"""Regression tests for HostedHarnessJob-linked execution ownership guards."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import CallExecution, HostedHarnessJob, RunTest, Scenarios
from simulate.models.test_execution import TestExecution as SimulationTestExecution
from simulate.services.alk_simulate_ingestion import (
    is_sdk_owned_execution,
    mark_alk_sim_call_ongoing,
    sdk_writable_calls,
)
from simulate.views.chat_simulation import (
    _is_platform_owned_execution,
    exclude_platform_owned_calls,
)


def _make_pre_marker_execution_and_call(
    organization, workspace, *, link_harness_job: bool, deleted_job: bool = False
):
    """Create a TEXT CallExecution on a pre-marker TestExecution (no result_sink
    or legacy harness metadata keys, no CreateCallExecution row)."""
    scenario = Scenarios.objects.create(
        name="Harness ownership scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Harness ownership run",
        organization=organization,
        workspace=workspace,
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
    )
    execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.PENDING,
        execution_metadata={},
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={"external_runner": "alk"},
    )
    job = None
    if link_harness_job:
        job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid4(),
            idempotency_key=f"ownership-{uuid4().hex}",
            request_digest=f"sha256:{'a' * 64}",
            schema_version="1",
            payload={},
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            run_test=run_test,
            test_execution=execution,
            deleted=deleted_job,
            deleted_at=timezone.now() if deleted_job else None,
        )
    return execution, call, job


@pytest.mark.django_db
def test_pre_marker_harness_execution_refused_on_send_message_and_status_patch(
    auth_client, organization, workspace
):
    """Pre-marker HostedHarnessJob-linked executions are refused on both
    send-message (lookup/claim) and status PATCH ownership checks."""
    execution, call, _job = _make_pre_marker_execution_and_call(
        organization, workspace, link_harness_job=True
    )

    assert _is_platform_owned_execution(execution) is True
    assert not exclude_platform_owned_calls(
        CallExecution.objects.filter(id=call.id)
    ).exists()
    assert is_sdk_owned_execution(execution) is False
    assert not sdk_writable_calls(CallExecution.objects.filter(id=call.id)).exists()

    # Send-message initiate/claim path refuses the harness-owned call as 404.
    send_resp = auth_client.post(
        f"/simulate/call-executions/{call.id}/chat/send-message/",
        {"initiate_chat": True},
        format="json",
    )
    assert send_resp.status_code == 404

    # Status PATCH ownership path refuses the harness-owned call as 404 and leaves it PENDING.
    status_resp = auth_client.patch(
        f"/simulate/api/alk-simulate/call-executions/{call.id}/status/",
        {"status": "ongoing"},
        format="json",
    )
    assert status_resp.status_code == 404
    assert mark_alk_sim_call_ongoing(call, sdk_caller=True) is False
    call.refresh_from_db()
    assert call.status == CallExecution.CallStatus.PENDING


@pytest.mark.django_db
def test_soft_deleted_harness_job_still_marks_execution_platform_owned(
    organization, workspace
):
    """A soft-deleted HostedHarnessJob still owns its linked TestExecution."""
    execution, call, _job = _make_pre_marker_execution_and_call(
        organization, workspace, link_harness_job=True, deleted_job=True
    )

    assert _is_platform_owned_execution(execution) is True
    assert not exclude_platform_owned_calls(
        CallExecution.objects.filter(id=call.id)
    ).exists()
    assert is_sdk_owned_execution(execution) is False
    assert not sdk_writable_calls(CallExecution.objects.filter(id=call.id)).exists()
    assert mark_alk_sim_call_ongoing(call, sdk_caller=True) is False


@pytest.mark.django_db
def test_unlinked_pre_marker_sdk_execution_remains_sdk_writable(
    auth_client, organization, workspace
):
    """An ordinary pre-marker SDK execution without a HostedHarnessJob remains writable."""
    execution, call, _job = _make_pre_marker_execution_and_call(
        organization, workspace, link_harness_job=False
    )

    assert _is_platform_owned_execution(execution) is False
    assert exclude_platform_owned_calls(
        CallExecution.objects.filter(id=call.id)
    ).exists()
    assert is_sdk_owned_execution(execution) is True
    assert sdk_writable_calls(CallExecution.objects.filter(id=call.id)).exists()

    status_resp = auth_client.patch(
        f"/simulate/api/alk-simulate/call-executions/{call.id}/status/",
        {"status": "ongoing"},
        format="json",
    )
    assert status_resp.status_code == 200
    call.refresh_from_db()
    assert call.status == CallExecution.CallStatus.ONGOING
