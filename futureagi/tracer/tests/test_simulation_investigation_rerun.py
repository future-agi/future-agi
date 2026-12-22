"""Tests for forced re-runs of Debug failures analysis after eval changes."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import Scenarios, SimulateEvalConfig
from simulate.models.eval_result_store import SimulateEvalResult
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.views.run_results_v3 import _evals_updated_at
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationAttempt,
    TraceInvestigationAttemptStatus,
    TraceInvestigationGroupingStatus,
    TraceInvestigationJobState,
    TraceInvestigationReport,
    TraceInvestigationSource,
)
from tracer.services.simulation_investigation import (
    debug_analysis_state,
    ensure_simulation_investigation,
)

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


def test_force_rerun_preserves_completed_report_while_rearming_and_meters_usage(
    organization, workspace
):
    execution, _ = _completed_execution(organization, workspace, "rerun-completed")

    jobs = ensure_simulation_investigation(execution)
    assert len(jobs) == 1
    job = jobs[0]
    initial_generation = job.generation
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
    assert job.generation == initial_generation + 1
    assert job.current_report_id == report.id
    assert report.is_current is True

    state = debug_analysis_state(execution)
    assert state["status"] == "pending"
    assert state["report"] is not None
    assert state["report"]["id"] == str(report.id)
    assert state["report"]["execution_status"] == "completed"


def test_evals_updated_at_tracks_eval_and_verdict_changes_not_execution_saves(
    organization, workspace
):
    execution, call = _completed_execution(organization, workspace, "evals-ts")
    assert _evals_updated_at(execution) is None

    # Saving the execution row itself must not move evals_updated_at.
    execution.save(update_fields=["updated_at"])
    assert _evals_updated_at(execution) is None

    template = EvalTemplate.objects.create(
        name="Refund check",
        organization=organization,
        workspace=workspace,
    )
    cfg = SimulateEvalConfig.objects.create(
        run_test=execution.run_test,
        eval_template=template,
        name="Refund check",
    )
    first_ts = _evals_updated_at(execution)
    assert first_ts is not None
    assert first_ts >= cfg.updated_at

    # A replaced verdict on a call advances evals_updated_at beyond config edit.
    later = first_ts + timedelta(minutes=5)
    SimulateEvalResult.objects.create(
        organization=organization,
        workspace=workspace,
        origin=SimulateEvalResult.Origin.REPLACED_OWN_SCORE,
        call_execution=call,
        question_key=str(cfg.id),
        state=SimulateEvalResult.State.ANSWERED,
        replacement_id=cfg.id,
        replaced_at=later,
    )
    assert _evals_updated_at(execution) == later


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
