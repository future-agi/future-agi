"""Tests for forced re-runs of Debug failures analysis after eval changes."""

from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from simulate.models import Scenarios
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationAttempt,
    TraceInvestigationAttemptStatus,
    TraceInvestigationGroupingStatus,
    TraceInvestigationJobState,
    TraceInvestigationReport,
    TraceInvestigationSource,
)
from tracer.services.simulation_investigation import ensure_simulation_investigation

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("_debug_failures_readable"),
]


def _completed_execution(organization, workspace, name: str):
    scenario = Scenarios.objects.create(
        name=f"{name}-scenario",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    run = RunTest.objects.create(
        name=name, organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run, status=TestExecution.ExecutionStatus.COMPLETED
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        call_summary=f"{name} summary",
    )
    return execution, call


def test_force_rerun_retires_reports_rearms_jobs_and_meters_usage(
    organization, workspace
):
    execution, _ = _completed_execution(organization, workspace, "rerun-completed")

    jobs = ensure_simulation_investigation(execution)
    assert len(jobs) == 1
    job = jobs[0]
    now = timezone.now()
    attempt = TraceInvestigationAttempt.objects.create(
        job=job,
        generation=job.generation,
        worker_id="test-worker",
        engine_version="1",
        status=TraceInvestigationAttemptStatus.COMPLETED,
        lease_token_digest="0" * 64,
        lease_expires_at=now,
        read_cutoff=now,
        memory_snapshot_id="snap-1",
        memory_digest="sha256:" + "0" * 64,
        completed_at=now,
    )
    report = TraceInvestigationReport.objects.create(
        organization=organization,
        workspace=workspace,
        project=job.project,
        source=TraceInvestigationSource.OMEGA,
        test_execution=execution,
        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
        job=job,
        attempt=attempt,
        idempotency_key=f"rerun-test-{job.id}",
        result_digest="sha256:" + "1" * 64,
        contract_version="1",
        evidence_digest="sha256:" + "2" * 64,
        execution_status="completed",
        outcome="failure",
        coverage_scope="full",
        observed_call_count=1,
        read_complete=True,
        model_calls=1,
        input_tokens=10,
        output_tokens=10,
        cost_status="known",
        grouping_status=TraceInvestigationGroupingStatus.NOT_REQUIRED,
        is_current=True,
        recorded_at=now,
    )
    job.state = TraceInvestigationJobState.COMPLETED
    job.current_report = report
    job.save(update_fields=["state", "current_report"])

    with patch(
        "tracer.services.simulation_investigation._check_simulation_investigation_usage"
    ) as mock_usage:
        rerun_jobs = ensure_simulation_investigation(execution, force=True)

    mock_usage.assert_called_once_with(execution.run_test.organization_id, 1)
    assert len(rerun_jobs) == 1
    job.refresh_from_db()
    report.refresh_from_db()
    assert job.state == TraceInvestigationJobState.WAITING
    assert job.current_report_id is None
    assert report.is_current is False


def test_force_rerun_skips_when_analysis_is_already_in_flight(organization, workspace):
    execution, _ = _completed_execution(organization, workspace, "rerun-inflight")

    jobs = ensure_simulation_investigation(execution)
    job = jobs[0]
    assert job.state == TraceInvestigationJobState.WAITING
    initial_generation = job.generation

    with patch(
        "tracer.services.simulation_investigation._check_simulation_investigation_usage"
    ) as mock_usage:
        rerun_jobs = ensure_simulation_investigation(execution, force=True)

    mock_usage.assert_not_called()
    assert len(rerun_jobs) == 1
    job.refresh_from_db()
    assert job.generation == initial_generation
    assert job.state == TraceInvestigationJobState.WAITING


def test_debug_analysis_post_forwards_force_query_param(
    auth_client, organization, workspace
):
    execution, _ = _completed_execution(organization, workspace, "rerun-endpoint")
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"

    with patch(
        "simulate.views.debug_analysis.ensure_simulation_investigation"
    ) as mock_ensure:
        resp_default = auth_client.post(url, {}, format="json")
        resp_force = auth_client.post(f"{url}?force=true", {}, format="json")

    assert resp_default.status_code == status.HTTP_202_ACCEPTED
    assert resp_force.status_code == status.HTTP_202_ACCEPTED
    assert mock_ensure.call_args_list[0].kwargs == {"force": False}
    assert mock_ensure.call_args_list[1].kwargs == {"force": True}
