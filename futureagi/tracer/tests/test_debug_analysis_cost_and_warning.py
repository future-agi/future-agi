"""Tests for Debug failures read-only cost preview/spend (A2) and heuristic
tool-call check warning (A4)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import AgentVersion, HostedHarnessJob, Scenarios
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.test_hosted_harness_channels import _payload
from tracer.ee_boundary import TraceInvestigationUsagePricing
from tracer.models.project import Project, ProjectSourceChoices
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationAttempt,
    TraceInvestigationAttemptStatus,
    TraceInvestigationGroupingStatus,
    TraceInvestigationJob,
    TraceInvestigationJobState,
    TraceInvestigationReport,
    TraceInvestigationSource,
)
from tracer.services.simulation_diagnosis import build_diagnosis
from tracer.services.simulation_investigation import debug_analysis_state

pytestmark = pytest.mark.django_db

VOICE = CallExecution.SimulationCallType.VOICE
TEXT = CallExecution.SimulationCallType.TEXT
COMPLETED = CallExecution.CallStatus.COMPLETED
FAILED = CallExecution.CallStatus.FAILED
CANCELLED = CallExecution.CallStatus.CANCELLED


def _execution_with_calls(
    organization,
    workspace,
    calls,
    *,
    status=TestExecution.ExecutionStatus.COMPLETED,
    enable_tool_evaluation=False,
    agent_type=AgentDefinition.AgentTypeChoices.TEXT,
):
    agent_def = AgentDefinition.objects.create(
        agent_name="Rebooking Agent",
        agent_type=agent_type,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Debug Cost Run",
        organization=organization,
        workspace=workspace,
        enable_tool_evaluation=enable_tool_evaluation,
        agent_definition=agent_def,
    )
    execution = TestExecution.objects.create(run_test=run_test, status=status)
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    created_calls = []
    for call_type, call_status, duration in calls:
        created_calls.append(
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                simulation_call_type=call_type,
                status=call_status,
                duration_seconds=duration,
            )
        )
    return execution, created_calls


def _fake_cloud_pricing(raw_cost_usd: Decimal) -> TraceInvestigationUsagePricing:
    # Deterministic $0.01/credit (100 credits per $1) with 1x markup.
    return TraceInvestigationUsagePricing(
        applicable=True,
        credit_amount=raw_cost_usd * Decimal("100"),
        reason="",
    )


def _oss_pricing(_raw_cost_usd: Decimal) -> TraceInvestigationUsagePricing:
    return TraceInvestigationUsagePricing(False, None, "billing_unavailable")


def test_get_debug_analysis_is_read_only_and_estimates_from_readable_calls(
    auth_client, organization, workspace
):
    # 15 readable calls (14 completed + 1 failed), PLUS 2 cancelled calls that
    # never connected (must not be counted). Only 1 call failed: estimate must
    # multiply by 15 readable calls, never by 1 failing call.
    calls = [
        *[(VOICE, COMPLETED, 25)] * 14,
        (VOICE, FAILED, 25),
        (VOICE, CANCELLED, 0),
        (TEXT, CANCELLED, None),
    ]
    execution, _ = _execution_with_calls(organization, workspace, calls)
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"

    with patch(
        "tracer.services.simulation_investigation.price_trace_investigation_usage",
        side_effect=_fake_cloud_pricing,
    ):
        response = auth_client.get(url)

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["status"] == "not_requested"
    assert body["cost"] == {
        "status": "estimated",
        "credits": 7.5,
        "credits_max": 22.5,
        "calls_count": 15,
        "already_run": False,
    }
    # Pure read-only: no jobs or debug project created.
    assert not TraceInvestigationJob.objects.filter(test_execution=execution).exists()
    assert not Project.objects.filter(name=f"Simulation Debug {execution.id}").exists()


def _create_completed_report(
    organization,
    workspace,
    project,
    execution,
    call,
    *,
    usd: Decimal,
    outcome: str = "failure",
):
    now = timezone.now()
    job = TraceInvestigationJob.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
        test_execution=execution,
        call_execution=call,
        state=TraceInvestigationJobState.COMPLETED,
        not_before=now,
    )
    attempt = TraceInvestigationAttempt.objects.create(
        job=job,
        generation=1,
        worker_id="test-worker",
        engine_version="omega-v1",
        status=TraceInvestigationAttemptStatus.COMPLETED,
        lease_token_digest="a" * 64,
        lease_expires_at=now,
        read_cutoff=now,
        memory_snapshot_id="snap-1",
        memory_digest="sha256:" + "b" * 64,
        completed_at=now,
    )
    report = TraceInvestigationReport.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        source=TraceInvestigationSource.OMEGA,
        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
        test_execution=execution,
        job=job,
        attempt=attempt,
        idempotency_key=f"inv-{attempt.id}",
        result_digest="sha256:" + "c" * 64,
        contract_version="omega-v1",
        evidence_digest="sha256:" + "d" * 64,
        recorded_at=now,
        is_current=True,
        execution_status="completed",
        outcome=outcome,
        coverage_scope="full",
        observed_call_count=1,
        read_complete=True,
        model_calls=2,
        input_tokens=1000,
        output_tokens=200,
        cost_usd=usd,
        cost_status="exact",
        grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
    )
    job.current_report = report
    job.save(update_fields=["current_report"])
    return report


def test_get_debug_analysis_returns_actual_cost_from_reports_when_completed(
    auth_client, organization, workspace
):
    execution, calls = _execution_with_calls(
        organization,
        workspace,
        [(TEXT, COMPLETED, None), (TEXT, COMPLETED, None)],
    )
    project = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Simulation Debug {execution.id}",
        trace_type="experiment",
        model_type="Numeric",
        source=ProjectSourceChoices.SIMULATOR.value,
        metadata={"simulation_test_execution_id": str(execution.id)},
    )
    for call, usd in zip(calls, (Decimal("0.012"), Decimal("0.008")), strict=True):
        _create_completed_report(
            organization, workspace, project, execution, call, usd=usd
        )

    with patch(
        "tracer.services.simulation_investigation.price_trace_investigation_usage",
        side_effect=_fake_cloud_pricing,
    ):
        response = auth_client.get(
            f"/simulate/test-executions/{execution.id}/debug-analysis/"
        )

    assert response.status_code == 200, response.content
    assert response.json()["cost"] == {
        "status": "actual",
        "credits": 2.0,
        "credits_max": None,
        "calls_count": 2,
        "already_run": True,
    }


@pytest.mark.parametrize(
    ("held", "credits"),
    [(datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC), 2.0), (None, 3.0)],
    ids=["held", "current"],
)
def test_debug_analysis_shows_what_each_report_was_charged(
    organization, workspace, settings, held, credits
):
    """Gemini 3.7 Flash doubles on 1 January 2027 at the gateway. The page shows
    a report of each side of that day at the price PLATFORM_AI_PRICES_AT kept."""
    settings.PLATFORM_AI_PRICES_AT = held
    execution, calls = _execution_with_calls(
        organization, workspace, [(TEXT, COMPLETED, None)] * 2
    )
    project = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Simulation Debug {execution.id}",
        trace_type="experiment",
        model_type="Numeric",
        source=ProjectSourceChoices.SIMULATOR.value,
        metadata={"simulation_test_execution_id": str(execution.id)},
    )
    for call, usd, day in zip(
        calls,
        (Decimal("0.01"), Decimal("0.02")),
        (
            datetime(2026, 12, 24, tzinfo=UTC),
            datetime(2027, 1, 2, tzinfo=UTC),
        ),
        strict=True,
    ):
        report = _create_completed_report(
            organization, workspace, project, execution, call, usd=usd
        )
        report.gateway_calls.create(
            ordinal=0, model_used="vertex_ai/gemini-3.7-flash", cost_usd=usd
        )
        TraceInvestigationReport.no_workspace_objects.filter(id=report.id).update(
            created_at=day
        )

    with patch(
        "tracer.services.simulation_investigation.price_trace_investigation_usage",
        side_effect=_fake_cloud_pricing,
    ):
        state = debug_analysis_state(execution)

    assert state["cost"]["status"] == "actual"
    assert state["cost"]["credits"] == credits


@pytest.mark.parametrize(
    ("old_plan", "markup"), [(True, 1.2), (False, 1.0)], ids=["old-plan", "new-plan"]
)
def test_debug_analysis_shows_the_credits_the_plan_is_billed(
    organization, workspace, monkeypatch, old_plan, markup
):
    # A plan sold before Pricing V2 pays 20% on top of model cost, which only the
    # usage consumer adds: the price shown before, during and after must include it.
    consumer = pytest.importorskip("ee.cloud.billing.consumer")
    monkeypatch.setattr(consumer, "_org_uses_v2_first", lambda *_: not old_plan)
    monkeypatch.setattr(
        "tracer.services.simulation_investigation.price_trace_investigation_usage",
        _fake_cloud_pricing,
    )
    execution, calls = _execution_with_calls(
        organization, workspace, [(TEXT, COMPLETED, None)] * 2
    )

    def shown():
        cost = debug_analysis_state(execution)["cost"]
        return cost["status"], cost["already_run"], cost["credits"], cost["credits_max"]

    estimate = (pytest.approx(1.0 * markup), pytest.approx(3.0 * markup))
    assert shown() == ("estimated", False, *estimate)

    project = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Simulation Debug {execution.id}",
        trace_type="experiment",
        model_type="Numeric",
        source=ProjectSourceChoices.SIMULATOR.value,
        metadata={"simulation_test_execution_id": str(execution.id)},
    )
    costs = (Decimal("0.012"), Decimal("0.008"))
    for call, usd in zip(calls, costs, strict=True):
        _create_completed_report(
            organization, workspace, project, execution, call, usd=usd
        )
    jobs = TraceInvestigationJob.objects.filter(test_execution=execution)
    jobs.update(state=TraceInvestigationJobState.WAITING)
    assert shown() == ("estimated", True, *estimate)

    jobs.update(state=TraceInvestigationJobState.COMPLETED)
    # charge_trace_investigation sends one event for each report, at cost.
    booked = [
        consumer._legacy_plan_credits(
            float(usd * 100), "trace_error_analysis", {"raw_cost_usd": format(usd, "f")}
        )
        if old_plan
        else float(usd * 100)
        for usd in costs
    ]
    assert sum(booked) == pytest.approx(2.0 * markup)
    assert shown() == ("actual", True, pytest.approx(sum(booked)), None)


def test_get_debug_analysis_returns_unavailable_on_oss_and_on_pricing_error(
    auth_client, organization, workspace
):
    execution, _ = _execution_with_calls(
        organization, workspace, [(TEXT, COMPLETED, None)] * 3
    )
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"

    with patch(
        "tracer.services.simulation_investigation.price_trace_investigation_usage",
        side_effect=_oss_pricing,
    ):
        oss_resp = auth_client.get(url)

    assert oss_resp.status_code == 200
    assert oss_resp.json()["cost"] == {
        "status": "unavailable",
        "credits": None,
        "credits_max": None,
        "calls_count": 3,
        "already_run": False,
    }

    with patch(
        "tracer.services.simulation_investigation.price_trace_investigation_usage",
        side_effect=RuntimeError("billing config broken"),
    ):
        err_resp = auth_client.get(url)

    assert err_resp.status_code == 200
    assert err_resp.json()["cost"]["status"] == "unavailable"


def test_debug_analysis_cost_excludes_hidden_calls_and_handles_zero_usd(
    organization, workspace
):
    execution, calls = _execution_with_calls(
        organization, workspace, [(TEXT, COMPLETED, None)] * 4
    )
    with patch(
        "tracer.services.simulation_investigation.price_trace_investigation_usage",
        side_effect=_fake_cloud_pricing,
    ):
        state = debug_analysis_state(execution, hidden_calls=frozenset({calls[0].id}))

    assert state["cost"]["calls_count"] == 3
    assert state["cost"]["credits"] == 1.5
    assert state["cost"]["credits_max"] == 4.5

    # Zero-USD completed report must report 0.0 actual credits (never 1.0).
    project = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Simulation Debug {execution.id}",
        trace_type="experiment",
        model_type="Numeric",
        source=ProjectSourceChoices.SIMULATOR.value,
        metadata={"simulation_test_execution_id": str(execution.id)},
    )
    _create_completed_report(
        organization,
        workspace,
        project,
        execution,
        calls[1],
        usd=Decimal("0"),
        outcome="success",
    )

    with patch(
        "tracer.services.simulation_investigation.price_trace_investigation_usage",
        side_effect=_fake_cloud_pricing,
    ):
        completed_state = debug_analysis_state(execution)

    assert completed_state["cost"] == {
        "status": "actual",
        "credits": 0.0,
        "credits_max": None,
        "calls_count": 1,
        "already_run": True,
    }


def _attach_env_with_tools(organization, workspace, run_test, tools):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"tools-env-{run_test.id}",
        workspace=workspace,
    )
    job.run_test = run_test
    job.stage_outputs = [
        {
            "kind": "contract",
            "data": {"tools": tools},
        }
    ]
    job.save(update_fields=["run_test", "stage_outputs"])
    return job


def _finding_on(call_id, *, recovery="not_observed"):
    return SimpleNamespace(
        id="finding-1",
        kind="outcome",
        statement="Agent promised a refund without calling issue_refund.",
        recovery=recovery,
        cluster_id=None,
        report=SimpleNamespace(job=SimpleNamespace(call_execution_id=call_id)),
    )


def test_scoring_warning_emitted_when_tool_eval_off_and_env_has_tools(
    organization, workspace
):
    execution, [call] = _execution_with_calls(
        organization,
        workspace,
        [(TEXT, COMPLETED, None)],
        enable_tool_evaluation=False,
    )
    call.call_metadata = {
        "hosted_harness_receipt": {
            "status": "passed",
            "sub_goals": [{"name": "issue_refund", "held": True}],
        }
    }
    call.save(update_fields=["call_metadata"])
    _attach_env_with_tools(
        organization, workspace, execution.run_test, [{"name": "issue_refund"}]
    )

    finding = _finding_on(call.id)
    with patch(
        "simulate.services.harness_usage.is_cloud_billing_active", return_value=True
    ):
        result = build_diagnosis(
            execution,
            [finding],
            {"finding-1": "issue_refund"},
            {},
        )

    warning = result["scoring_warning"]
    assert warning is not None
    assert warning["kind"] == "tool_evaluation_disabled"
    assert warning["affected_call_ids"] == [str(call.id)]
    assert warning["affected_call_count"] == 1
    assert warning["affected_goals"] == ["issue_refund"]
    assert "may not have done the work" in warning["message"]
    assert "Omega" not in warning["message"]
    assert warning["regrade_call_count"] == 1
    # In the $1 credits the run's own cost is shown in.
    assert warning["estimated_regrade_credits"] == 0.02
    # The warning is the run-level action; the finding itself is listed once,
    # apart from the one-offs, as an issue Omega saw on a passing goal.
    assert result["one_offs"] == []
    assert result["eval_disagreements"] == [
        {
            "id": "finding-1",
            "title": "Agent promised a refund without calling issue_refund.",
            "phrase": "outcome",
            "call_ids": [str(call.id)],
        }
    ]


def test_scoring_warning_suppressed_when_tool_eval_on_or_no_tools_or_recovered(
    organization, workspace
):
    execution, [call] = _execution_with_calls(
        organization,
        workspace,
        [(TEXT, COMPLETED, None)],
        enable_tool_evaluation=False,
    )
    call.call_metadata = {
        "hosted_harness_receipt": {
            "status": "passed",
            "sub_goals": [{"name": "issue_refund", "held": True}],
        }
    }
    call.save(update_fields=["call_metadata"])
    env = _attach_env_with_tools(
        organization, workspace, execution.run_test, [{"name": "issue_refund"}]
    )

    # 1. Recovered finding does not warn.
    recovered = build_diagnosis(
        execution,
        [_finding_on(call.id, recovery="self_corrected")],
        {"finding-1": "issue_refund"},
        {},
    )
    assert recovered["scoring_warning"] is None
    # A recovered issue is neither a disagreement nor a one-off.
    assert recovered["eval_disagreements"] == []
    assert recovered["one_offs"] == []

    # 2. Environment with no declared tools does not warn.
    env.stage_outputs = [{"kind": "contract", "data": {"tools": []}}]
    env.save(update_fields=["stage_outputs"])
    no_tools = build_diagnosis(
        execution,
        [_finding_on(call.id)],
        {"finding-1": "issue_refund"},
        {},
    )
    assert no_tools["scoring_warning"] is None

    # 3. Tool-call evaluation already enabled does not warn.
    env.stage_outputs = [
        {"kind": "contract", "data": {"tools": [{"name": "issue_refund"}]}}
    ]
    env.save(update_fields=["stage_outputs"])
    execution.run_test.enable_tool_evaluation = True
    execution.run_test.save(update_fields=["enable_tool_evaluation"])
    already_on = build_diagnosis(
        execution,
        [_finding_on(call.id)],
        {"finding-1": "issue_refund"},
        {},
    )
    assert already_on["scoring_warning"] is None
    # The disagreement is listed whether or not the warning applies.
    assert [way["call_ids"] for way in already_on["eval_disagreements"]] == [
        [str(call.id)]
    ]


def test_scoring_warning_suppressed_for_voice_envs_and_missing_agent_definition(
    organization, workspace
):
    execution, [call] = _execution_with_calls(
        organization,
        workspace,
        [(VOICE, COMPLETED, 30)],
        enable_tool_evaluation=False,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
    )
    call.call_metadata = {
        "hosted_harness_receipt": {
            "status": "passed",
            "sub_goals": [{"name": "issue_refund", "held": True}],
        }
    }
    call.save(update_fields=["call_metadata"])
    _attach_env_with_tools(
        organization, workspace, execution.run_test, [{"name": "issue_refund"}]
    )
    assert HostedHarnessJob.no_workspace_objects.filter(
        run_test=execution.run_test
    ).exists()

    # 1. Hosted voice environment without version -> suppressed.
    result = build_diagnosis(
        execution,
        [_finding_on(call.id)],
        {"finding-1": "issue_refund"},
        {},
    )
    assert result["scoring_warning"] is None

    # 2. Hosted voice environment even WITH an AgentVersion -> suppressed (voice
    #    hosted harness calls do not carry provider call IDs for tool re-grading).
    version = AgentVersion.objects.create(
        agent_definition=execution.run_test.agent_definition,
        organization=organization,
        workspace=workspace,
        version_number=1,
        commit_message="v1",
    )
    execution.agent_version = version
    execution.save(update_fields=["agent_version"])
    versioned_voice = build_diagnosis(
        execution,
        [_finding_on(call.id)],
        {"finding-1": "issue_refund"},
        {},
    )
    assert versioned_voice["scoring_warning"] is None

    # 3. Missing agent_definition -> suppressed (never crash in _run_tool_evaluation).
    execution.run_test.agent_definition = None
    execution.run_test.save(update_fields=["agent_definition"])
    execution.run_test.refresh_from_db()
    no_agent = build_diagnosis(
        execution,
        [_finding_on(call.id)],
        {"finding-1": "issue_refund"},
        {},
    )
    assert no_agent["scoring_warning"] is None
