"""Regression tests for debug-analysis usage checks and CI/CD workspace scoping."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from accounts.models import Organization, Workspace
from sdk.serializers.eval_ci_cd import CICDEvaluationRunsQuerySerializer
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.views.debug_analysis import TestExecutionDebugAnalysisView
from tracer.models.eval_ci_cd import EvaluationRun
from tracer.models.project import Project
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationJob,
    TraceInvestigationJobState,
)
from tracer.services import simulation_investigation as sim_inv
from tracer.services.simulation_investigation import ensure_simulation_investigation

pytestmark = pytest.mark.django_db


def _make_finished_execution(user, workspace, call_count=16):
    from simulate.models import Scenarios

    scenario = Scenarios.objects.create(
        name="Debug usage scenario",
        organization=user.organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Debug usage run",
        organization=user.organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    for idx in range(call_count):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=(
                CallExecution.CallStatus.FAILED
                if idx == 0
                else CallExecution.CallStatus.COMPLETED
            ),
        )
    return execution


def test_debug_analysis_refuses_when_credits_exhausted_and_creates_no_jobs(
    user, workspace
):
    execution = _make_finished_execution(user, workspace, call_count=16)
    denied = SimpleNamespace(allowed=False, reason="Insufficient AI credits")
    usage_denied_cls = getattr(
        sim_inv, "SimulationInvestigationUsageDenied", RuntimeError
    )

    with (
        patch("tracer.ee_boundary.check_usage", return_value=denied) as mock_check,
        patch(
            "tracer.services.simulation_investigation.debug_failures_refusal",
            return_value=None,
        ),
    ):
        with pytest.raises(usage_denied_cls) as exc_info:
            ensure_simulation_investigation(execution)

    assert exc_info.value.status_code == 402
    assert mock_check.call_count == 1
    assert TraceInvestigationJob.objects.filter(test_execution=execution).count() == 0

    view = TestExecutionDebugAnalysisView()
    req = SimpleNamespace(
        user=user,
        organization=user.organization,
        workspace=workspace,
        validated_data={},
    )
    with (
        patch.object(view, "_execution", return_value=execution),
        patch("tracer.ee_boundary.check_usage", return_value=denied),
        patch(
            "tracer.services.simulation_investigation.debug_failures_refusal",
            return_value=None,
        ),
    ):
        response = view.post.__wrapped__(view, req, str(execution.id))

    assert response.status_code == 402
    assert TraceInvestigationJob.objects.filter(test_execution=execution).count() == 0


def test_debug_analysis_refuses_rearm_when_budget_paused(user, workspace):
    execution = _make_finished_execution(user, workspace, call_count=16)
    project = Project.objects.create(
        organization=user.organization,
        workspace=workspace,
        name=f"Simulation Debug {execution.id}",
        trace_type="experiment",
        model_type="Numeric",
        source="simulator",
        metadata={"simulation_test_execution_id": str(execution.id)},
    )
    first_call = CallExecution.objects.filter(test_execution=execution).first()
    failed_job = TraceInvestigationJob.objects.create(
        project=project,
        test_execution=execution,
        call_execution=first_call,
        organization=user.organization,
        workspace=workspace,
        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
        state=TraceInvestigationJobState.CANCELLED,
        not_before=timezone.now(),
    )
    paused = SimpleNamespace(
        allowed=False, reason="AI credit budget paused", http_status=429
    )
    usage_denied_cls = getattr(
        sim_inv, "SimulationInvestigationUsageDenied", RuntimeError
    )

    with (
        patch("tracer.ee_boundary.check_usage", return_value=paused),
        patch(
            "tracer.services.simulation_investigation.debug_failures_refusal",
            return_value=None,
        ),
    ):
        with pytest.raises(usage_denied_cls) as exc_info:
            ensure_simulation_investigation(execution)

    assert exc_info.value.status_code == 429
    failed_job.refresh_from_db()
    assert failed_job.state == TraceInvestigationJobState.CANCELLED
    assert TraceInvestigationJob.objects.filter(test_execution=execution).count() == 1


def test_cicd_eval_runs_query_enforces_org_and_workspace_scope(user, workspace):
    project = Project.objects.create(
        name="checkout",
        organization=user.organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    run = EvaluationRun.objects.create(
        project=project,
        organization=user.organization,
        workspace=workspace,
        version="v1",
    )

    ok_req = SimpleNamespace(
        user=user,
        organization=user.organization,
        workspace=workspace,
        no_workspace_access=False,
    )
    with patch.object(user, "can_access_workspace", return_value=True):
        s_ok = CICDEvaluationRunsQuerySerializer(
            data={"project_name": "checkout", "versions": "v1"},
            context={"request": ok_req},
        )
        assert s_ok.is_valid(), s_ok.errors
        assert [r.id for r in s_ok.validated_data["evaluation_runs"]] == [run.id]

    no_ws_req = SimpleNamespace(
        user=user,
        organization=user.organization,
        workspace=None,
        no_workspace_access=True,
    )
    s_no_ws = CICDEvaluationRunsQuerySerializer(
        data={"project_name": "checkout", "versions": "v1"},
        context={"request": no_ws_req},
    )
    with pytest.raises(PermissionDenied):
        s_no_ws.is_valid(raise_exception=True)

    other_org = Organization.objects.create(name="Org B")
    other_org_req = SimpleNamespace(
        user=user,
        organization=other_org,
        workspace=None,
        no_workspace_access=True,
    )
    s_other_org = CICDEvaluationRunsQuerySerializer(
        data={"project_name": "checkout", "versions": "v1"},
        context={"request": other_org_req},
    )
    with pytest.raises(PermissionDenied):
        s_other_org.is_valid(raise_exception=True)

    other_ws = Workspace.objects.create(name="WS2", organization=user.organization)
    other_ws_req = SimpleNamespace(
        user=user,
        organization=user.organization,
        workspace=other_ws,
        no_workspace_access=False,
    )
    with patch.object(user, "can_access_workspace", return_value=True):
        s_other_ws = CICDEvaluationRunsQuerySerializer(
            data={"project_name": "checkout", "versions": "v1"},
            context={"request": other_ws_req},
        )
        assert s_other_ws.is_valid(), s_other_ws.errors
        assert s_other_ws.validated_data["evaluation_runs"] == []
        assert s_other_ws.validated_data["missing_versions"] == ["v1"]
