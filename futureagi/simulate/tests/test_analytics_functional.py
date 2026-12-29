"""Populated-fixture functional tests for analytics + eval-summary read endpoints."""

import csv
import io
import json
import os
import uuid
from collections import Counter
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    Scenarios,
    SimulateEvalConfig,
)
from simulate.models.agent_optimiser import AgentOptimiser
from simulate.models.agent_optimiser_run import AgentOptimiserRun
from simulate.models.hosted_harness import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import (
    CallExecution,
    CallExecutionSnapshot,
    TestExecution,
)
from simulate.selectors.debug_failures import connected_call_count
from simulate.services.run_dashboard_v3 import CHART_BUCKETS
from simulate.services.run_results_v3_page import CALL_VALUE_FIELDS, group_call_values
from simulate.services.run_results_v3_queries import run_calls_queryset


def _call_row(call_id, **values):
    row = dict.fromkeys(CALL_VALUE_FIELDS)
    row.update(id=str(call_id), result_outcome="passed", scores={})
    row.update(values)
    return row


# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Analytics Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1230001111",
        inbound=True,
        description="Agent for analytics tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Analytics Simulator Agent",
        prompt="You are a test simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def dataset_for_scenario(db, organization, user, workspace):
    dataset = Dataset.no_workspace_objects.create(
        name="Analytics Test Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save()
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="Test situation")
    return dataset


@pytest.fixture
def scenario(db, organization, workspace, dataset_for_scenario, agent_definition):
    return Scenarios.objects.create(
        name="Analytics Test Scenario",
        description="Scenario for analytics tests",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset_for_scenario,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    rt = RunTest.objects.create(
        name="Analytics Run Test",
        description="Run for analytics tests",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def test_execution(db, run_test, simulator_agent, agent_definition):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=4,
        completed_calls=3,
        failed_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )


@pytest.fixture
def test_execution_2(db, run_test, simulator_agent, agent_definition):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=2,
        completed_calls=2,
        failed_calls=0,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )


@pytest.fixture
def analytics_call_executions(db, test_execution, scenario):
    """Seed 4 calls: 3 completed with known overall_score values, 1 failed."""
    completed = [
        (0.9, "+9100000001"),
        (0.6, "+9100000002"),
        (0.3, "+9100000003"),
    ]
    calls = []
    for score, phone in completed:
        calls.append(
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=phone,
                status="completed",
                overall_score=score,
                duration_seconds=60,
            )
        )
    calls.append(
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+9100000004",
            status="failed",
            duration_seconds=0,
        )
    )
    return calls


def _latency_calls(test_execution, scenario, rows):
    """One completed call per (latency_ms, duration_seconds, offset_seconds)."""
    base = timezone.now().replace(microsecond=0) - timedelta(hours=1)
    return [
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number=f"+92{index:08d}",
            status="completed",
            avg_agent_latency_ms=latency_ms,
            duration_seconds=duration_seconds,
            started_at=(
                None
                if offset_seconds is None
                else base + timedelta(seconds=offset_seconds)
            ),
        )
        for index, (latency_ms, duration_seconds, offset_seconds) in enumerate(rows)
    ]


@pytest.fixture
def run_test_second_execution_calls(db, test_execution_2, scenario):
    """Seed calls on a second TestExecution for run-test aggregate tests."""
    return [
        CallExecution.objects.create(
            test_execution=test_execution_2,
            scenario=scenario,
            phone_number="+9200000001",
            status="completed",
            overall_score=0.8,
            duration_seconds=45,
        ),
        CallExecution.objects.create(
            test_execution=test_execution_2,
            scenario=scenario,
            phone_number="+9200000002",
            status="completed",
            overall_score=0.4,
            duration_seconds=30,
        ),
    ]


@pytest.fixture
def pass_fail_template(db, organization):
    return EvalTemplate.objects.create(
        name="Quality Gate",
        config={"output": "Pass/Fail"},
        organization=organization,
        output_type_normalized="pass_fail",
    )


@pytest.fixture
def score_template(db, organization):
    return EvalTemplate.objects.create(
        name="Accuracy Score",
        config={"output": "score"},
        organization=organization,
        output_type_normalized="percentage",
    )


@pytest.fixture
def pass_fail_eval_config(db, run_test, pass_fail_template):
    return SimulateEvalConfig.objects.create(
        name="Quality Gate", eval_template=pass_fail_template, run_test=run_test
    )


@pytest.fixture
def score_eval_config(db, run_test, score_template):
    return SimulateEvalConfig.objects.create(
        name="Accuracy Score", eval_template=score_template, run_test=run_test
    )


@pytest.fixture
def eval_summary_te1_calls(
    db, test_execution, scenario, pass_fail_eval_config, score_eval_config
):
    """Seed test_execution with mix of pass/fail + score evals.

    Pass/Fail: 2 Passed + 1 Failed -> pass_rate 66.67, fail_rate 33.33
    Score: 0.8 + 0.6 + 0.4 (scaled x100) -> avg 60.0
    """
    pf_id = str(pass_fail_eval_config.id)
    score_id = str(score_eval_config.id)

    outputs = [
        ("Passed", 0.8),
        ("Passed", 0.6),
        ("Failed", 0.4),
    ]
    calls = []
    for i, (verdict, score) in enumerate(outputs):
        calls.append(
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+930000000{i}",
                status="completed",
                eval_outputs={
                    pf_id: {
                        "name": "Quality Gate",
                        "output": verdict,
                        "output_type": "Pass/Fail",
                    },
                    score_id: {
                        "name": "Accuracy Score",
                        "output": score,
                        "output_type": "score",
                    },
                },
            )
        )
    return calls


@pytest.fixture
def eval_summary_te2_calls(
    db, test_execution_2, scenario, pass_fail_eval_config, score_eval_config
):
    """Second execution with different mix so comparison shows deltas.

    Pass/Fail: 2 Passed -> pass_rate 100.0
    Score: 1.0 + 0.9 -> avg 95.0
    """
    pf_id = str(pass_fail_eval_config.id)
    score_id = str(score_eval_config.id)

    outputs = [
        ("Passed", 1.0),
        ("Passed", 0.9),
    ]
    calls = []
    for i, (verdict, score) in enumerate(outputs):
        calls.append(
            CallExecution.objects.create(
                test_execution=test_execution_2,
                scenario=scenario,
                phone_number=f"+940000000{i}",
                status="completed",
                eval_outputs={
                    pf_id: {
                        "name": "Quality Gate",
                        "output": verdict,
                        "output_type": "Pass/Fail",
                    },
                    score_id: {
                        "name": "Accuracy Score",
                        "output": score,
                        "output_type": "score",
                    },
                },
            )
        )
    return calls


def _make_other_workspace_test_execution(
    organization, user, agent_definition, simulator_agent
):
    """Create a RunTest + TestExecution in a non-default workspace of the
    same org so cross-workspace scoping is triggered by the default manager
    (which drops non-default workspaces from the current context)."""
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Analytics Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden_run_test = RunTest.no_workspace_objects.create(
        name="Hidden Analytics Run Test",
        description="Run test in another workspace",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=other_workspace,
    )
    hidden_test_execution = TestExecution.no_workspace_objects.create(
        run_test=hidden_run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )
    return hidden_run_test, hidden_test_execution


@pytest.mark.integration
@pytest.mark.api
class TestCallReporting:
    def test_deleting_a_failed_call_updates_run_reports(
        self, auth_client, run_test, scenario, pass_fail_eval_config
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_calls=3,
            completed_calls=2,
            failed_calls=1,
        )
        first, second, failed = [
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status=call_status,
                duration_seconds=duration,
                avg_agent_latency_ms=latency,
                eval_outputs={
                    str(pass_fail_eval_config.id): {
                        "name": pass_fail_eval_config.name,
                        "output_type": "Pass/Fail",
                        "output": verdict,
                    }
                },
            )
            for call_status, verdict, duration, latency in (
                ("completed", "Passed", 10, 100),
                ("completed", "Passed", 20, 200),
                ("failed", "Failed", 100, 1000),
            )
        ]
        CallExecutionSnapshot.objects.create(
            call_execution=failed,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            status=failed.status,
        )
        kpis_url = f"/simulate/test-executions/{test_execution.id}/kpis/"
        before = auth_client.get(kpis_url)
        assert before.status_code == status.HTTP_200_OK
        assert (before.data["total_calls"], before.data["failed_calls"]) == (3, 1)

        deleted = auth_client.delete(f"/simulate/call-executions/{failed.id}/delete/")
        assert deleted.status_code == status.HTTP_204_NO_CONTENT

        after = auth_client.get(kpis_url)
        assert after.status_code == status.HTTP_200_OK
        assert (after.data["total_calls"], after.data["failed_calls"]) == (2, 0)
        assert after.data["total_duration"] == 30
        assert after.data["avg_quality_gate"] == 100

        params = {"execution_id": str(test_execution.id)}
        analytics = auth_client.get("/sdk/api/v1/simulation/analytics/", params)
        assert analytics.status_code == status.HTTP_200_OK
        result = analytics.json()["result"]
        assert result["system_summary"]["total_calls"] == 2
        (summary,) = result["eval_results"]
        assert summary["total_pass_rate"] == 100
        assert result["eval_averages"]["avg_quality_gate"] == summary["total_pass_rate"]

        metrics = auth_client.get("/sdk/api/v1/simulation/metrics/", params)
        assert metrics.status_code == status.HTTP_200_OK
        live_metrics = metrics.json()["result"]["metrics"]
        calls = live_metrics["calls"]
        assert (calls["total"], calls["completed"], calls["failed"]) == (2, 2, 0)
        percentiles = live_metrics["latency"]["percentiles"]
        assert percentiles == {"p50": 150, "p95": 195, "p99": 199}

        url = f"/simulate/run-tests/{test_execution.run_test_id}/call-executions/"
        expected_ids = {str(first.id), str(second.id)}
        # The smaller page would come back short if the deleted call used a slot.
        for limit in (10, 2):
            response = auth_client.get(url, {"limit": limit})
            assert response.status_code == status.HTTP_200_OK
            page = response.json()
            assert page["count"] == len(page["results"]) == 2
            assert {row["id"] for row in page["results"]} == expected_ids
            assert page["next"] is None

    def test_run_call_list_excludes_deleted_snapshots(
        self, auth_client, test_execution, scenario
    ):
        call = CallExecution.objects.create(
            test_execution=test_execution, scenario=scenario, status="completed"
        )
        live_snapshot = CallExecutionSnapshot.objects.create(
            call_execution=call,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            status=call.status,
        )
        # The newest snapshot would occupy a page slot if filtered after pagination.
        CallExecutionSnapshot.objects.create(
            call_execution=call,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            status=call.status,
            deleted=True,
        )

        url = f"/simulate/run-tests/{test_execution.run_test_id}/call-executions/"
        expected_ids = {str(call.id), str(live_snapshot.id)}
        response = auth_client.get(url, {"limit": len(expected_ids)})
        assert response.status_code == status.HTTP_200_OK
        page = response.json()
        assert page["count"] == len(page["results"]) == len(expected_ids)
        assert {row["id"] for row in page["results"]} == expected_ids
        assert page["next"] is None

    def test_cancelled_call_keeps_its_execution_failure_count(
        self, auth_client, run_test, scenario
    ):
        from simulate.services.alk_simulate_ingestion import _roll_up_external_execution

        execution = TestExecution.objects.create(
            run_test=run_test, status=TestExecution.ExecutionStatus.RUNNING
        )
        for call_status in (
            CallExecution.CallStatus.CANCELLED,
            CallExecution.CallStatus.FAILED,
        ):
            CallExecution.objects.create(
                test_execution=execution, scenario=scenario, status=call_status
            )
        _roll_up_external_execution(execution.id)

        response = auth_client.get(
            "/sdk/api/v1/simulation/metrics/", {"execution_id": str(execution.id)}
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        calls = result["metrics"]["calls"]
        assert result["total_calls"] == calls["total"] == 2
        assert result["completed_calls"] == calls["completed"] == 0
        # Only the status-specific KPI excludes cancellations from its failed count.
        assert result["failed_calls"] == 2
        assert calls["failed"] == 1


# ============================================================================
# TestExecutionAnalyticsView
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionAnalyticsView:
    """GET /simulate/test-executions/<uuid>/analytics/"""

    URL_TEMPLATE = "/simulate/test-executions/{}/analytics/"

    def test_analytics_populated_response_shape_and_values(
        self, auth_client, test_execution, analytics_call_executions
    ):
        response = auth_client.get(self.URL_TEMPLATE.format(test_execution.id))

        assert response.status_code == status.HTTP_200_OK
        body = response.json()

        assert set(body.keys()) == {
            "fail_rate_over_test_runs",
            "evaluation_categories_over_test_runs",
            "metadata",
        }

        fail_rate_chart = body["fail_rate_over_test_runs"]
        assert fail_rate_chart["title"] == "Fail Rate Over Test Runs"
        assert fail_rate_chart["x_axis_label"] == "Test Runs"
        assert fail_rate_chart["y_axis_label"] == "Fail Rate (%)"
        assert fail_rate_chart["chart_type"] == "scatter"
        assert isinstance(fail_rate_chart["data"], list)
        assert fail_rate_chart["data"], "expected at least one fail-rate point"

        total_failed = sum(p["failed_calls"] for p in fail_rate_chart["data"])
        total_across_batches = sum(p["total_calls"] for p in fail_rate_chart["data"])
        assert total_failed == 1
        assert total_across_batches == 4

        eval_chart = body["evaluation_categories_over_test_runs"]
        assert eval_chart["chart_type"] == "line"
        total_scored = sum(p["scored_calls"] for p in eval_chart["data"])
        assert total_scored == 3

        metadata = body["metadata"]
        assert metadata["total_calls"] == 4
        assert metadata["test_execution_id"] == str(test_execution.id)
        assert metadata["test_execution_name"] == test_execution.run_test.name
        assert metadata["total_test_runs"] == len(fail_rate_chart["data"])

    def test_analytics_empty_execution_returns_empty_series(
        self, auth_client, test_execution
    ):
        """No calls -> zero total_calls and empty data lists."""
        response = auth_client.get(self.URL_TEMPLATE.format(test_execution.id))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["metadata"]["total_calls"] == 0
        assert body["fail_rate_over_test_runs"]["data"] == []
        assert body["evaluation_categories_over_test_runs"]["data"] == []

    def test_analytics_other_workspace_returns_404(
        self, auth_client, organization, user, agent_definition, simulator_agent
    ):
        _, hidden_te = _make_other_workspace_test_execution(
            organization, user, agent_definition, simulator_agent
        )
        response = auth_client.get(self.URL_TEMPLATE.format(hidden_te.id))
        # TestExecutionAnalyticsView does not apply run_test_workspace_filter,
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_analytics_unknown_uuid_returns_404(self, auth_client):
        response = auth_client.get(self.URL_TEMPLATE.format(uuid.uuid4()))
        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestRunResultsV3Views:
    """The v3 run-results surface remains independent from legacy contracts."""

    @pytest.mark.parametrize("source", ["hosted_harness_receipt", "metadata"])
    def test_sub_goal_verdicts_are_exposed_in_list_and_detail(
        self, auth_client, test_execution, scenario, source
    ):
        goals = [
            {"name": "Verify identity", "held": True},
            {"name": "Create refund", "held": False},
            {
                "name": "Lookup stayed read-only",
                "held": False,
                "subject": "worker:order_lookup",
            },
            {"name": "Send confirmation", "held": None},
            {
                "name": "Offer upgrade",
                "held": True,
                "verdict": "not_applicable",
                "reason": "Not applicable: x",
            },
            "Unmeasured goal",
        ]
        metadata = (
            {"hosted_harness_receipt": {"sub_goals": goals}}
            if source == "hosted_harness_receipt"
            else {"sub_goals": goals}
        )
        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="completed",
            call_metadata=metadata,
        )
        expected = [
            {
                "name": "Verify identity",
                "passed": True,
                "verdict": "passed",
                "subject_kind": "task",
                "display_name": "Verify identity",
            },
            {
                "name": "Create refund",
                "passed": False,
                "verdict": "failed",
                "subject_kind": "task",
                "display_name": "Create refund",
            },
            {
                "name": "Lookup stayed read-only",
                "passed": False,
                "verdict": "failed",
                "subject": "worker:order_lookup",
                "subject_kind": "worker",
                "worker_id": "order_lookup",
                "display_name": "Lookup stayed read-only (order_lookup)",
            },
            {
                "name": "Send confirmation",
                "passed": None,
                "verdict": "skipped",
                "subject_kind": "task",
                "display_name": "Send confirmation",
            },
            {
                "name": "Offer upgrade",
                "passed": None,
                "verdict": "skipped",
                "result": "not_applicable",
                "reason": "Not applicable: x",
                "subject_kind": "task",
                "display_name": "Offer upgrade",
            },
            {
                "name": "Unmeasured goal",
                "passed": None,
                "verdict": "skipped",
                "subject_kind": "task",
                "display_name": "Unmeasured goal",
            },
        ]
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )
        assert response.status_code == 200
        result = response.json()["results"][0]
        assert result["sub_goal_results"] == expected
        assert result["sub_goals"] == [goal["name"] for goal in expected]
        detail = auth_client.get(f"/simulate/v3/call-executions/{call.id}/")
        assert detail.status_code == 200
        assert detail.json()["sub_goal_results"] == expected
        assert detail.json()["sub_goals"] == [goal["name"] for goal in expected]

    def test_sub_goal_verdict_reason_and_cited_turn_in_calls_scenarios_and_detail(
        self, auth_client, test_execution, scenario
    ):
        long_reason = "R" * 600
        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={
                "harness_scenario_key": "due-date-case",
                "harness_trial_index": 1,
                "hosted_harness_receipt": {
                    "scenario_key": "due-date-case",
                    "status": "failed",
                    "sub_goals": [
                        {
                            "name": "resolves_due_dates",
                            "held": False,
                            "reason": "Agent quoted Friday instead of Tuesday.",
                            "evidence": ["transcript"],
                            "cited_turn": 4,
                        },
                        {
                            "name": "assigns_team",
                            "held": True,
                            "reason": "",
                            "evidence": ["world_state"],
                        },
                        {
                            "name": "applies_waiver",
                            "held": None,
                            "verdict": "not_applicable",
                            "reason": "No waiver was requested.",
                        },
                    ],
                },
            },
            eval_outputs={
                "sg-due-dates": {
                    "name": "resolves_due_dates",
                    "output": "Failed",
                    "output_type": "Pass/Fail",
                    "reason": "Agent quoted Friday instead of Tuesday.",
                    "status": "completed",
                    "source": "harness",
                },
                "sg-assigns-team": {
                    "name": "assigns_team",
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                    "reason": "Assigned the ticket to Support.",
                    "status": "completed",
                    "source": "harness",
                },
                "eval-tone": {
                    "name": "Tone",
                    "output": "Failed",
                    "output_type": "Pass/Fail",
                    "reason": long_reason,
                    "status": "completed",
                    "source": "harness",
                },
            },
        )
        live_call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=CallExecution.CallStatus.ANALYZING,
            call_metadata={
                "harness_scenario_key": "live-case",
                "harness_trial_index": 1,
                "sub_goals": ["resolves_due_dates"],
            },
        )

        calls_body = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        ).json()
        by_id = {row["id"]: row for row in calls_body["results"]}
        finished_row = by_id[str(call.id)]
        assert finished_row["sub_goal_results"] == [
            {
                "name": "resolves_due_dates",
                "passed": False,
                "verdict": "failed",
                "reason": "Agent quoted Friday instead of Tuesday.",
                "evidence": ["transcript"],
                "cited_turn": 4,
                "subject_kind": "task",
                "display_name": "resolves_due_dates",
            },
            {
                "name": "assigns_team",
                "passed": True,
                "verdict": "passed",
                "reason": "Assigned the ticket to Support.",
                "evidence": ["world_state"],
                "subject_kind": "task",
                "display_name": "assigns_team",
            },
            {
                "name": "applies_waiver",
                "passed": None,
                "verdict": "skipped",
                "result": "not_applicable",
                "reason": "No waiver was requested.",
                "subject_kind": "task",
                "display_name": "applies_waiver",
            },
        ]
        evals_by_name = {
            evaluation["name"]: evaluation for evaluation in finished_row["evaluations"]
        }
        assert evals_by_name["resolves_due_dates"]["reason"] == ""
        assert evals_by_name["assigns_team"]["reason"] == ""
        assert by_id[str(live_call.id)]["sub_goal_results"] == [
            {
                "name": "resolves_due_dates",
                "passed": None,
                "verdict": "pending",
                "subject_kind": "task",
                "display_name": "resolves_due_dates",
            }
        ]

        scenarios_body = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"rows": "scenarios"},
        ).json()
        scenario_row = next(
            row
            for row in scenarios_body["scenarios"]
            if row["scenario_key"] == "due-date-case"
        )
        scenario_evals = {
            evaluation["name"]: evaluation for evaluation in scenario_row["evaluations"]
        }
        assert scenario_evals["resolves_due_dates"]["reason"] == ""
        assert scenario_evals["assigns_team"]["reason"] == ""
        assert scenario_evals["Tone"]["reason"] == "R" * 500

        detail_body = auth_client.get(f"/simulate/v3/call-executions/{call.id}/").json()
        assert detail_body["sub_goal_results"] == finished_row["sub_goal_results"]

    def test_worker_and_task_evaluation_rows_carry_subject_kind(
        self, auth_client, test_execution, scenario
    ):
        from simulate.views.run_results_v3 import (
            EvaluationColumnSerializer,
            EvaluationResultSerializer,
            ScenarioEvaluationSerializer,
        )

        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={
                "harness_scenario_key": "worker-read-only-case",
                "harness_trial_index": 1,
                "hosted_harness_receipt": {
                    "scenario_key": "worker-read-only-case",
                    "status": "failed",
                    "sub_goals": [
                        {
                            "name": "read_only",
                            "held": True,
                            "reason": "Task stayed read-only.",
                            "cited_turn": 5,
                        },
                        {
                            "name": "read_only",
                            "held": False,
                            "subject": "worker:order_lookup",
                            "reason": "Worker mutated state.",
                            "cited_turn": 2,
                        },
                    ],
                },
            },
            eval_outputs={
                "sg-task-read-only": {
                    "name": "read_only",
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                    "reason": "Task stayed read-only.",
                    "status": "completed",
                    "source": "harness",
                },
                "sg-worker-read-only": {
                    "name": "read_only",
                    "output": "Failed",
                    "output_type": "Pass/Fail",
                    "subject": "worker:order_lookup",
                    "reason": "Worker mutated state.",
                    "status": "completed",
                    "source": "harness",
                },
            },
        )

        calls_body = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        ).json()
        columns_by_id = {
            column["id"]: column for column in calls_body["evaluation_columns"]
        }
        assert columns_by_id["sg-worker-read-only"] == {
            "id": "sg-worker-read-only",
            "name": "read_only",
            "kind": "sub_goal",
            "subject_kind": "worker",
            "subject": "worker:order_lookup",
            "worker_id": "order_lookup",
        }
        assert columns_by_id["sg-task-read-only"] == {
            "id": "sg-task-read-only",
            "name": "read_only",
            "kind": "sub_goal",
        }
        for column in calls_body["evaluation_columns"]:
            assert EvaluationColumnSerializer(data=column).is_valid()

        row = next(item for item in calls_body["results"] if item["id"] == str(call.id))
        evals_by_id = {entry["id"]: entry for entry in row["evaluations"]}
        assert evals_by_id["sg-task-read-only"]["subject_kind"] == "task"
        assert "subject" not in evals_by_id["sg-task-read-only"]
        assert "worker_id" not in evals_by_id["sg-task-read-only"]
        worker_eval = evals_by_id["sg-worker-read-only"]
        assert worker_eval["subject_kind"] == "worker"
        assert worker_eval["subject"] == "worker:order_lookup"
        assert worker_eval["worker_id"] == "order_lookup"
        assert worker_eval["reason"] == ""
        for entry in row["evaluations"]:
            assert EvaluationResultSerializer(data=entry).is_valid()

        scenarios_body = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"rows": "scenarios"},
        ).json()
        scenario_row = next(
            item
            for item in scenarios_body["scenarios"]
            if item["scenario_key"] == "worker-read-only-case"
        )
        scenario_evals = {entry["id"]: entry for entry in scenario_row["evaluations"]}
        assert scenario_evals["sg-task-read-only"]["subject_kind"] == "task"
        worker_scenario_eval = scenario_evals["sg-worker-read-only"]
        assert worker_scenario_eval["subject_kind"] == "worker"
        assert worker_scenario_eval["subject"] == "worker:order_lookup"
        assert worker_scenario_eval["worker_id"] == "order_lookup"
        for entry in scenario_row["evaluations"]:
            assert ScenarioEvaluationSerializer(data=entry).is_valid()

        detail_body = auth_client.get(f"/simulate/v3/call-executions/{call.id}/").json()
        detail_evals = {entry["id"]: entry for entry in detail_body["evaluations"]}
        worker_detail_eval = detail_evals["sg-worker-read-only"]
        assert worker_detail_eval["subject_kind"] == "worker"
        assert worker_detail_eval["subject"] == "worker:order_lookup"
        assert worker_detail_eval["worker_id"] == "order_lookup"

    def test_a_call_reads_cancelled_by_its_outcome_never_by_its_end_reason_text(
        self, test_execution, scenario
    ):
        from simulate.services.run_dashboard_v3 import annotate_goal_outcome
        from simulate.services.run_results_v3_queries import run_calls_queryset

        stopped = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="cancelled",
            ended_reason="pipeline-error",
        )
        worded = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="completed",
            ended_reason="Cancelled by user",
        )
        rows = annotate_goal_outcome(run_calls_queryset(test_execution))
        assert rows.get(pk=stopped.pk).dashboard_disconnection == "Cancelled"
        assert rows.get(pk=worded.pk).dashboard_disconnection != "Cancelled"

    @pytest.mark.parametrize(
        "execution_status,expected,label",
        [
            ("pending", "queued", "Queued"),
            ("queued", "queued", "Queued"),
            ("ongoing", "in_progress", "In progress"),
            ("analyzing", "in_progress", "In progress"),
            ("completed", "inconclusive", "Inconclusive"),
            ("failed", "error", "Error"),
            ("cancelled", "cancelled", "Cancelled"),
        ],
    )
    def test_call_lifecycle_outcomes_match_rows_filters_groups_and_detail(
        self, auth_client, test_execution, scenario, execution_status, expected, label
    ):
        from simulate.services.run_results_v3 import call_outcome
        from simulate.services.run_results_v3_queries import run_calls_queryset

        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=execution_status,
        )
        assert call_outcome(call, {}) == expected
        assert (
            run_calls_queryset(test_execution).get(pk=call.pk).result_outcome
            == expected
        )
        base = f"/simulate/v3/test-executions/{test_execution.id}"
        response = auth_client.get(
            f"{base}/calls/",
            {"filters": json.dumps({"status": [expected]}), "group_by": "status"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["count"] == 1
        assert body["results"][0]["outcome"] == expected
        assert body["results"][0]["execution_status"] == execution_status
        assert body["summary"]["outcomes"][expected] == 1
        assert body["summary"]["measured"] == int(execution_status == "failed")
        assert body["facets"]["status"] == [{"value": expected, "count": 1}]
        assert body["groups"][0]["label"] == label
        detail = auth_client.get(f"/simulate/v3/call-executions/{call.id}/")
        assert detail.status_code == 200
        assert detail.json()["outcome"] == expected
        analytics = auth_client.get(f"{base}/analytics/")
        assert analytics.status_code == 200
        assert analytics.json()["summary"]["outcomes"][expected] == 1

    @pytest.mark.parametrize(
        (
            "output_type",
            "output",
            "reverse",
            "threshold",
            "choice_scores",
            "status_value",
            "expected",
            "expected_score",
        ),
        [
            ("pass_fail", "Passed", True, 0.5, {}, "completed", "passed", 1),
            ("pass_fail", "Failed", True, 0.5, {}, "completed", "failed", 0),
            ("pass_fail", "Failed", True, 0, {}, "completed", "failed", 0),
            ("pass_fail", {"failure": True}, False, 0, {}, "completed", "failed", 0),
            ("pass_fail", "yes", False, 0.5, {}, "completed", "passed", 1),
            ("pass_fail", "no", False, 0.5, {}, "completed", "failed", 0),
            ("pass_fail", 0.3, False, 0.5, {}, "completed", "passed", 1),
            ("percentage", 0.9, True, 0.5, {}, "completed", "failed", 0.1),
            ("percentage", "0.8", False, 0.7, {}, "completed", "passed", 0.8),
            ("percentage", {"result": 0.8}, False, 0.7, {}, "completed", "passed", 0.8),
            ("percentage", -2, True, 0.5, {}, "completed", "passed", 1),
            ("percentage", 200, False, 0.5, {}, "completed", "passed", 1),
            (
                "deterministic",
                "pass",
                False,
                0.5,
                {"pass": 0},
                "completed",
                "failed",
                0,
            ),
            (
                "deterministic",
                ["good", "bad"],
                False,
                0.6,
                {"good": 1.0, "bad": 0.0},
                "completed",
                "failed",
                0.5,
            ),
            ("pass_fail", "Passed", False, 0.5, {}, "error", "inconclusive", None),
            ("pass_fail", None, False, 0.5, {}, "timed_out", "inconclusive", None),
        ],
    )
    @pytest.mark.parametrize("required_rule", [False, True])
    def test_configured_eval_verdict_agrees_across_rows_filters_and_analytics(
        self,
        settings,
        required_rule,
        auth_client,
        test_execution,
        scenario,
        pass_fail_template,
        pass_fail_eval_config,
        output_type,
        output,
        reverse,
        threshold,
        choice_scores,
        status_value,
        expected,
        expected_score,
    ):
        from simulate.services.run_results_v3 import call_outcome
        from simulate.services.run_results_v3_queries import run_calls_queryset

        pass_fail_template.output_type_normalized = output_type
        pass_fail_template.choice_scores = choice_scores
        pass_fail_template.save(
            update_fields=["output_type_normalized", "choice_scores"]
        )
        pass_fail_eval_config.config = {
            "required": True,
            "run_config": {
                "reverse_output": reverse,
                "pass_threshold": threshold,
            },
        }
        pass_fail_eval_config.save(update_fields=["config"])
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = required_rule
        call_expected = (
            (expected if expected in ("failed", "inconclusive") else "passed")
            if required_rule
            else expected
        )
        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+9312345678",
            status="completed",
            call_metadata={"harness_outcome_status": "passed"},
            eval_outputs={
                str(pass_fail_eval_config.id): {
                    "name": "Quality Gate",
                    "output": output,
                    "status": status_value,
                }
            },
        )
        assert (
            call_outcome(call, {str(pass_fail_eval_config.id): pass_fail_eval_config})
            == call_expected
        )
        assert (
            run_calls_queryset(test_execution).get(pk=call.pk).result_outcome
            == call_expected
        )

        base = f"/simulate/v3/test-executions/{test_execution.id}"
        rows_response = auth_client.get(f"{base}/calls/")
        assert rows_response.status_code == 200
        row = rows_response.json()["results"][0]
        assert row["outcome"] == call_expected
        if expected_score is None:
            assert row["evaluations"][0]["score"] is None
        else:
            assert row["evaluations"][0]["score"] == pytest.approx(expected_score)
        assert row["evaluations"][0]["passed"] == (
            True if expected == "passed" else False if expected == "failed" else None
        )

        assert row["required_evals_failed"] == (
            ["Quality Gate"] if expected in ("failed", "inconclusive") else []
        )

        filtered = auth_client.get(
            f"{base}/calls/", {"filters": json.dumps({"status": [call_expected]})}
        )
        assert filtered.status_code == 200
        assert filtered.json()["count"] == 1

        analytics = auth_client.get(f"{base}/analytics/")
        assert analytics.status_code == 200
        body = analytics.json()
        assert body["summary"]["outcomes"][call_expected] == 1
        evaluation = next(
            item
            for item in body["evaluations"]
            if item["id"] == str(pass_fail_eval_config.id)
        )
        assert evaluation["passed"] == int(expected == "passed")
        assert evaluation["failed"] == int(expected == "failed")
        assert evaluation["errored"] == int(expected == "inconclusive")
        if expected_score is None:
            assert evaluation["average_score"] is None
        else:
            assert evaluation["average_score"] == pytest.approx(expected_score)

    @pytest.mark.parametrize(
        "output",
        [
            {"score": 1.0, "choice": "Good"},
            {"score": 1.0, "choices": ["Good"]},
        ],
    )
    def test_formatted_choice_override_agrees_across_run_results(
        self,
        auth_client,
        test_execution,
        scenario,
        pass_fail_template,
        pass_fail_eval_config,
        output,
    ):
        from simulate.services.run_results_v3 import call_outcome
        from simulate.services.run_results_v3_queries import run_calls_queryset

        pass_fail_template.output_type_normalized = "deterministic"
        pass_fail_template.choice_scores = {"Good": 1.0}
        pass_fail_template.save(
            update_fields=["output_type_normalized", "choice_scores"]
        )
        pass_fail_eval_config.config = {
            "required": True,
            "run_config": {"choice_scores": {"Good": 0.0}, "pass_threshold": 0.5},
        }
        pass_fail_eval_config.save(update_fields=["config"])
        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number="+9312345678",
            status="completed",
            call_metadata={"harness_outcome_status": "passed"},
            eval_outputs={
                str(pass_fail_eval_config.id): {
                    "name": "Quality Gate",
                    "output": output,
                    "status": "completed",
                }
            },
        )
        configs = {str(pass_fail_eval_config.id): pass_fail_eval_config}
        assert call_outcome(call, configs) == "failed"
        assert (
            run_calls_queryset(test_execution).get(pk=call.pk).result_outcome
            == "failed"
        )

        base = f"/simulate/v3/test-executions/{test_execution.id}"
        rows = auth_client.get(f"{base}/calls/")
        assert rows.status_code == 200
        row = rows.json()["results"][0]
        assert row["outcome"] == "failed"
        assert row["evaluations"][0]["score"] == pytest.approx(0.0)
        assert row["evaluations"][0]["passed"] is False

        failed = auth_client.get(
            f"{base}/calls/", {"filters": json.dumps({"status": ["failed"]})}
        )
        assert failed.status_code == 200
        assert failed.json()["count"] == 1
        passed = auth_client.get(
            f"{base}/calls/", {"filters": json.dumps({"status": ["passed"]})}
        )
        assert passed.status_code == 200
        assert passed.json()["count"] == 0

        analytics = auth_client.get(f"{base}/analytics/")
        assert analytics.status_code == 200
        body = analytics.json()
        assert body["summary"]["outcomes"]["failed"] == 1
        evaluation = next(
            item
            for item in body["evaluations"]
            if item["id"] == str(pass_fail_eval_config.id)
        )
        assert evaluation["passed"] == 0
        assert evaluation["failed"] == 1
        assert evaluation["average_score"] == pytest.approx(0.0)

    def test_dataset_scenario_uses_name_without_merging_distinct_rows(
        self, auth_client, test_execution, scenario, dataset_for_scenario
    ):
        first_row = Row.objects.filter(dataset=dataset_for_scenario).first()
        second_row = Row.objects.create(dataset=dataset_for_scenario, order=1)
        for index, row in enumerate((first_row, second_row)):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                row_id=row.id,
                phone_number=f"+931234567{index}",
                status="completed",
                call_metadata={"harness_outcome_status": "passed"},
            )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == 200
        body = response.json()
        assert len(body["scenario_risk"]) == 2
        assert {item["scenario"] for item in body["scenario_risk"]} == {scenario.name}
        assert len({item["scenario_key"] for item in body["scenario_risk"]}) == 2
        assert len({item["scenario_key"] for item in body["reliability"]["rows"]}) == 2

    @pytest.mark.parametrize(
        "value,eval_status,expected",
        [
            ("Passed", "completed", 1),
            (" Failed ", None, 0),
            (True, None, 1),
            (False, "completed", 0),
            ("SUCCESSFUL", "completed", 1),
            (80, "completed", 0.8),
            (0.6, None, 0.6),
            (0, "completed", 0),
            ("Passed", "pending", None),
            (75, "ERROR", None),
            ("Failed", "skipped", None),
            ("NaN", "completed", None),
            ({"score": 1.0, "choice": "always"}, "completed", 1),
            ({"score": 0.4, "choice": "sometimes"}, None, 0.4),
            ({"score": 80, "choice": "mostly"}, "completed", 0.8),
            ({"score": 1, "choice": "always"}, "completed", 1),
            ({"score": 0, "choice": "never"}, "completed", 0),
            ({"choice": "always"}, "completed", None),
            ({"score": "high", "choice": "x"}, "completed", None),
            ({"score": "0.8", "choice": "x"}, "completed", None),
            ({"score": True, "choice": "x"}, "completed", None),
            ({"score": None, "choice": "x"}, "completed", None),
            ({"score": {"value": 1}, "choice": "x"}, "completed", None),
            ({"score": 0.5, "choices": ["a", "b"]}, "completed", 0.5),
            ({"score": 1.0, "choice": "always"}, "error", None),
        ],
    )
    def test_group_evaluation_scores_match_rows(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        value,
        eval_status,
        expected,
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {"use_case": "Aggregation regression"}
        call.eval_outputs = {
            "native": {
                "source": "harness",
                "name": "Native evaluation",
                "output": value,
                "output_type": "choices" if isinstance(value, dict) else "Pass/Fail",
            }
        }
        if eval_status is not None:
            call.eval_outputs["native"]["status"] = eval_status
        call.save(update_fields=["call_metadata", "eval_outputs"])
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {
                "group_by": "goal",
                "filters": json.dumps({"goal": ["Aggregation regression"]}),
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["results"][0]["evaluations"][0]["score"] == expected
        aggregate = body["groups"][0]["aggregates"]["evaluations"]["native"]
        assert aggregate == {
            "scored": int(expected is not None),
            "score_sum": expected or 0,
        }

    def test_configured_choices_eval_scores_rows_and_groups(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        score_eval_config,
    ):
        score_id = str(score_eval_config.id)
        call = analytics_call_executions[0]
        call.call_metadata = {"use_case": "Configured choices"}
        call.eval_outputs = {
            score_id: {
                "name": "Accuracy Score",
                "output": {"score": 1.0, "choice": "always"},
                "output_type": "choices",
                "status": "completed",
            }
        }
        call.save(update_fields=["call_metadata", "eval_outputs"])
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {
                "group_by": "goal",
                "filters": json.dumps({"goal": ["Configured choices"]}),
            },
        )
        assert response.status_code == 200
        body = response.json()
        entry = next(
            e for e in body["results"][0]["evaluations"] if e["id"] == score_id
        )
        assert entry["score"] == 1
        assert body["groups"][0]["aggregates"]["evaluations"][score_id] == {
            "scored": 1,
            "score_sum": 1,
        }

    @pytest.mark.parametrize(
        ("stop_latencies", "ai_interruptions", "avg_stop_latency", "avg_interruptions"),
        [
            ((1281, 0), (2, 1), 640.5, 1.5),
            ((1281, None), (2, None), 1281, 2),
            ((None, None), (None, None), None, None),
        ],
    )
    def test_group_aggregates_cover_all_filtered_pages(
        self,
        auth_client,
        test_execution,
        eval_summary_te1_calls,
        pass_fail_eval_config,
        score_eval_config,
        stop_latencies,
        ai_interruptions,
        avg_stop_latency,
        avg_interruptions,
    ):
        for i, call in enumerate(eval_summary_te1_calls):
            call.call_metadata = {
                "use_case": "Refunds" if i < 2 else "Excluded",
                "persona": {"name": f"Persona {i}"},
                "row_data": {"situation": f"Situation {i}", "outcome": "Resolved"},
                "conversation_branch": "same-branch",
            }
            call.overall_score = 6 + i * 2
            call.avg_agent_latency_ms = 100 + i * 100
            call.avg_stop_time_after_interruption_ms = (
                stop_latencies[i] if i < 2 else 9000
            )
            call.ai_interruption_count = ai_interruptions[i] if i < 2 else 100
            call.conversation_metrics_data = {
                "csat_score": 6 + i * 2,
                "turn_count": 2 + i * 2,
                "total_tokens": 100 + i * 100,
            }
            call.save()
        query = {
            "group_by": "goal",
            "page_size": 1,
            "filters": json.dumps({"goal": ["Refunds"]}),
        }
        first = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/", query
        )
        second = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {**query, "page": 2},
        )
        assert first.status_code == second.status_code == 200
        assert first.json()["total_pages"] == 1
        assert second.json()["groups"] == []
        group = first.json()["groups"][0]
        assert len(group["result_ids"]) == 2
        assert group["total"] == 2
        assert group["aggregates"] == {
            "csat": 7,
            "turns": 3,
            "latency_ms": 150,
            "avg_stop_time_after_interruption": avg_stop_latency,
            "ai_interruptions": avg_interruptions,
            "tokens": 300,
            "evaluations": {
                str(pass_fail_eval_config.id): {"scored": 2, "score_sum": 2},
                str(score_eval_config.id): {
                    "scored": 2,
                    "score_sum": pytest.approx(1.4),
                },
            },
        }

    @pytest.mark.parametrize(
        "outputs,expected",
        [
            pytest.param(
                [
                    {"output": {"score": 0.6, "choice": "x"}, "output_type": "score"},
                    {"output": {"score": 1.0, "choice": "y"}, "output_type": "choices"},
                    {
                        "output": {"score": "high", "choice": "z"},
                        "output_type": "choices",
                    },
                ],
                0.8,
                id="choice-score-objects",
            ),
            pytest.param(
                [
                    {"output": 0.2, "output_type": "score"},
                    {"output": {"score": 0.6, "choice": "x"}, "output_type": "score"},
                ],
                0.4,
                id="plain-and-object-together",
            ),
            pytest.param(
                [
                    {"output": {"score": 0.3, "choice": "x"}, "output_type": "numeric"},
                    {
                        "output": {"score": 0.5, "choice": "y"},
                        "output_type": "Pass/Fail",
                    },
                ],
                0.4,
                id="object-under-any-output-type",
            ),
            pytest.param(
                [{"output": {"score": 80, "choice": "x"}, "output_type": "choices"}],
                0.8,
                id="object-normalized-like-configured-row",
            ),
            pytest.param(
                [{"output": "0.8", "output_type": "score"}],
                0.8,
                id="plain-text-number-kept",
            ),
            pytest.param(
                [
                    {"output": 0.7, "output_type": "choices"},
                    {"output": 0.2, "output_type": "score"},
                ],
                0.45,
                id="configured-numbers-independent-of-stored-type-tag",
            ),
        ],
    )
    def test_analytics_average_score(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        score_eval_config,
        outputs,
        expected,
    ):
        score_id = str(score_eval_config.id)
        for call, output in zip(analytics_call_executions, outputs, strict=False):
            call.eval_outputs = {score_id: {"name": "Accuracy Score", **output}}
            call.save(update_fields=["eval_outputs"])
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == 200
        entry = next(
            row for row in response.json()["evaluations"] if row["id"] == score_id
        )
        assert entry["average_score"] == pytest.approx(expected)

    @pytest.mark.parametrize(
        ("stop_latency", "ai_interruptions"),
        [(1281, 2), (0, 0), (None, None)],
    )
    def test_calls_include_interruption_metrics(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        stop_latency,
        ai_interruptions,
    ):
        call = analytics_call_executions[0]
        call.avg_stop_time_after_interruption_ms = stop_latency
        call.ai_interruption_count = ai_interruptions
        call.save(
            update_fields=[
                "avg_stop_time_after_interruption_ms",
                "ai_interruption_count",
            ]
        )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )

        assert response.status_code == status.HTTP_200_OK
        row = next(
            item for item in response.json()["results"] if item["id"] == str(call.id)
        )
        assert row["avg_stop_time_after_interruption"] == stop_latency
        assert row["ai_interruption_count"] == ai_interruptions

    def test_calls_returns_normalized_rows_groups_and_facets(
        self, auth_client, test_execution, analytics_call_executions
    ):
        test_execution.execution_metadata = {
            "selected_scenario_keys": ["routine-return"],
            "trials": 2,
        }
        test_execution.trials = 2
        test_execution.save(update_fields=["execution_metadata", "trials"])
        passed_call = analytics_call_executions[0]
        passed_call.call_metadata = {
            "harness_outcome_status": "passed",
            "harness_scenario_key": "routine-return",
            "harness_trial_index": 2,
            "use_case": "Returns",
            "conversation_branch": "Caller requests a routine return",
            "row_data": {
                "persona": json.dumps(
                    {
                        "name": "Careful caller",
                        "voice": "US female",
                        "age": 68,
                        "traits": ["polite", "hard of hearing"],
                        "scripted_caller": None,
                    }
                ),
                "situation": "Caller needs help with a return.",
                "outcome": "Return is completed",
            },
            "hosted_harness_receipt": {
                "scenario_key": "routine-return",
                "sub_goals": [{"name": "identity_verified", "held": True}],
            },
        }
        passed_call.conversation_metrics_data = {
            "total_tokens": 120,
            "turn_count": 4,
        }
        passed_call.avg_agent_latency_ms = 240
        passed_call.cost_cents = 12
        passed_call.save()

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"group_by": "goal", "filters": json.dumps({"status": ["passed"]})},
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["count"] == 1
        row = body["results"][0]
        assert row["goal"] == "Returns"
        assert row["persona"] == "Careful caller"
        assert row["persona_details"] == {
            "name": "Careful caller",
            "voice": "US female",
            "age": "68",
            "traits": ["polite", "hard of hearing"],
        }
        assert row["sub_goals"] == ["identity_verified"]
        assert row["sub_goal_results"] == [
            {
                "name": "identity_verified",
                "passed": True,
                "verdict": "passed",
                "subject_kind": "task",
                "display_name": "identity_verified",
            }
        ]
        assert row["scenario_details"] == "Caller needs help with a return."
        assert row["ideal_outcome"] == "Return is completed"
        assert row["conversation_branch"] == "Caller requests a routine return"
        assert row["source_scenario_key"] == "routine-return"
        assert row["trial_index"] == 2
        assert row["outcome"] == "passed"
        assert row["latency_ms"] == 240.0
        assert row["turn_count"] == 4
        assert row["tokens"] == 120
        assert row["cost_cents"] is None
        analytics = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert analytics.status_code == 200
        assert analytics.json()["summary"]["cost_cents"]["measured"] == 0
        assert body["groups"][0]["key"] == "Returns"
        assert body["groups"][0]["result_ids"] == [str(passed_call.id)]
        assert {item["value"] for item in body["facets"]["status"]} == {
            "passed",
            "error",
            "inconclusive",
        }
        assert body["facets"]["sub_goal"] == [
            {"value": "identity_verified", "count": 1}
        ]
        assert body["execution"]["id"] == str(test_execution.id)
        assert body["execution"]["selected_scenario_keys"] == ["routine-return"]
        assert body["execution"]["trials"] == 2

    @pytest.mark.parametrize(
        ("branch_metadata", "expected"),
        [
            ({}, None),
            (
                {"conversation_branch": "Caller asks for a refund"},
                "Caller asks for a refund",
            ),
            (
                {"row_data": {"branch": "Caller corrects the invoice"}},
                "Caller corrects the invoice",
            ),
        ],
    )
    def test_conversation_branch_never_falls_back_to_receipt_id(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        branch_metadata,
        expected,
    ):
        call = analytics_call_executions[0]
        receipt_key = uuid.uuid4().hex
        call.call_metadata = {
            "harness_scenario_key": "refund",
            "hosted_harness_receipt": {"scenario_key": receipt_key},
            **branch_metadata,
        }
        call.save(update_fields=["call_metadata"])

        base = f"/simulate/v3/test-executions/{test_execution.id}"
        response = auth_client.get(f"{base}/calls/")
        assert response.status_code == 200
        row = next(
            item for item in response.json()["results"] if item["id"] == str(call.id)
        )
        assert row["conversation_branch"] == expected
        assert row["source_scenario_key"] == "refund"
        detail = auth_client.get(f"/simulate/v3/call-executions/{call.id}/")
        assert detail.status_code == 200
        assert detail.json()["conversation_branch"] == expected

        export = auth_client.post(f"{base}/export/", {}, format="json")
        assert export.status_code == 200
        rows = list(
            csv.DictReader(io.StringIO(b"".join(export.streaming_content).decode()))
        )
        exported = next(item for item in rows if item["call_id"] == str(call.id))
        assert exported["conversation_branch"] == (expected or "")

    @pytest.mark.parametrize(
        "source_key", [["refund"], {"name": "refund"}, 42, True, None, "", " "]
    )
    def test_invalid_branch_source_key_keeps_list_detail_and_export_available(
        self, auth_client, test_execution, analytics_call_executions, source_key
    ):
        call = analytics_call_executions[0]
        expected = "Caller asks for a refund"
        call.call_metadata = {
            "harness_scenario_key": source_key,
            "conversation_branch": expected,
        }
        call.save(update_fields=["call_metadata"])

        base = f"/simulate/v3/test-executions/{test_execution.id}"
        response = auth_client.get(f"{base}/calls/")
        assert response.status_code == 200
        row = next(
            item for item in response.json()["results"] if item["id"] == str(call.id)
        )
        assert row["conversation_branch"] == expected

        detail = auth_client.get(f"/simulate/v3/call-executions/{call.id}/")
        assert detail.status_code == 200
        assert detail.json()["conversation_branch"] == expected

        export = auth_client.post(f"{base}/export/", {}, format="json")
        assert export.status_code == 200
        rows = list(
            csv.DictReader(io.StringIO(b"".join(export.streaming_content).decode()))
        )
        exported = next(item for item in rows if item["call_id"] == str(call.id))
        assert exported["conversation_branch"] == expected

    def test_harness_error_is_not_green_when_transport_completed(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {"harness_outcome_status": "error"}
        call.eval_outputs = {}
        call.save(update_fields=["status", "call_metadata", "eval_outputs"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )

        assert response.status_code == status.HTTP_200_OK
        row = next(
            item for item in response.json()["results"] if item["id"] == str(call.id)
        )
        assert row["outcome"] == "error"
        assert row["harness_outcome_status"] == "error"
        assert row["execution_status"] == "completed"

    def test_a_scenario_skipped_with_call_actors_switched_off_keeps_dev_s_outcome_and_shows_why(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.status = CallExecution.CallStatus.CANCELLED
        call.call_metadata = {
            "harness_outcome_status": "skipped",
            "hosted_harness_receipt": {
                "status": "skipped",
                "sub_goals": [],
                "reason": "actors are switched off",
            },
        }
        call.eval_outputs = {}
        call.save(update_fields=["status", "call_metadata", "eval_outputs"])
        base = f"/simulate/v3/test-executions/{test_execution.id}"

        calls = auth_client.get(f"{base}/calls/")
        analytics = auth_client.get(f"{base}/analytics/")

        assert calls.status_code == analytics.status_code == status.HTTP_200_OK
        row = next(
            item for item in calls.json()["results"] if item["id"] == str(call.id)
        )
        assert (row["outcome"], row["outcome_reason"]) == (
            "error",
            "actors are switched off",
        )
        body = analytics.json()
        assert "skipped" not in body["summary"]["outcomes"]
        assert body["dashboard"]["run_health"]["attempted"] == body["summary"]["total"]

    def test_a_call_its_actor_never_reached_or_a_stopped_call_says_why_and_no_other_failure_does(
        self, auth_client, test_execution, analytics_call_executions
    ):
        missing, crashed = analytics_call_executions[0], analytics_call_executions[1]
        for call, failure in (
            (
                missing,
                {
                    "code": "actor_missing",
                    "message": "inconclusive: scenario problem, not the agent's: did not reach the agent: "
                    "Sam Rivera (not_triggered), Jo Park (not_delivered: the model did not answer), "
                    "Lee (not_delivered: the world refused its post_message)",
                },
            ),
            (
                crashed,
                {"code": "call_failed", "message": "RuntimeError: internal detail"},
            ),
        ):
            call.status = CallExecution.CallStatus.COMPLETED
            call.call_metadata = {
                "harness_outcome_status": "errored",
                "hosted_harness_receipt": {
                    "status": "errored",
                    "sub_goals": [],
                    "failure": failure,
                },
            }
            call.eval_outputs = {}
            call.save(update_fields=["status", "call_metadata", "eval_outputs"])

        rows = {
            item["id"]: item
            for item in auth_client.get(
                f"/simulate/v3/test-executions/{test_execution.id}/calls/"
            ).json()["results"]
        }
        assert rows[str(missing.id)]["outcome_reason"] == (
            "Inconclusive, a problem of the scenario, not the agent: did not reach the agent: "
            "Sam Rivera (never came in), Jo Park (came in but never spoke: the model did not answer), "
            "Lee (came in but never spoke: the world refused its post_message)"
        )
        assert rows[str(crashed.id)]["outcome_reason"] is None
        crashed.status = CallExecution.CallStatus.CANCELLED
        crashed.call_metadata = {}
        crashed.save(update_fields=["status", "call_metadata"])
        stopped = next(
            item
            for item in auth_client.get(
                f"/simulate/v3/test-executions/{test_execution.id}/calls/"
            ).json()["results"]
            if item["id"] == str(crashed.id)
        )
        assert (stopped["outcome"], stopped["outcome_reason"]) == (
            "cancelled",
            "Stopped before it finished: the run was cancelled",
        )

    def test_a_trial_held_for_worker_limits_says_why(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {
            "harness_outcome_status": "errored",
            "hosted_harness_receipt": {
                "status": "errored",
                "sub_goals": [],
                "failure": {
                    "code": "worker_limits_not_enforced",
                    "message": "inconclusive: scenario problem, not the agent's: This environment was sealed "
                    "before worker limits, so its checks were not graded. Rebuild the environment to enforce them.",
                },
            },
        }
        call.eval_outputs = {}
        call.save(update_fields=["status", "call_metadata", "eval_outputs"])

        row = next(
            item
            for item in auth_client.get(
                f"/simulate/v3/test-executions/{test_execution.id}/calls/"
            ).json()["results"]
            if item["id"] == str(call.id)
        )
        assert row["outcome_reason"] == (
            "Inconclusive, a problem of the scenario, not the agent: This environment was sealed "
            "before worker limits, so its checks were not graded. Rebuild the environment to enforce them."
        )

    def test_check_broken_receipt_reports_grading_domain_and_backend_copy(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {
            "harness_outcome_status": "errored",
            "hosted_harness_receipt": {
                "status": "errored",
                "sub_goals": [],
                "failure": {
                    "domain": "simulator",
                    "code": "check_broken",
                    "message": "missing column 'refund_id'",
                },
            },
        }
        call.eval_outputs = {}
        call.save(update_fields=["status", "call_metadata", "eval_outputs"])

        row = next(
            item
            for item in auth_client.get(
                f"/simulate/v3/test-executions/{test_execution.id}/calls/"
            ).json()["results"]
            if item["id"] == str(call.id)
        )
        assert row["failure_domain"] == "grading"
        assert row["failure_code"] == "check_broken"
        assert row["outcome_reason"] == (
            "This scenario can't be graded: missing column 'refund_id'. Fix the scenario's sub-goals."
        )
        assert "simulator" not in row["outcome_reason"].lower()

    def test_evidence_missing_receipt_reports_artifact_domain_and_backend_copy(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.status = CallExecution.CallStatus.COMPLETED
        call.error_message = "Something went wrong on our side."
        call.call_metadata = {
            "harness_outcome_status": "errored",
            "hosted_harness_receipt": {
                "status": "errored",
                "sub_goals": [],
                "failure": {
                    "domain": "simulator",
                    "code": "evidence_missing",
                    "message": "tool capture failed for this scenario's call",
                },
            },
        }
        call.eval_outputs = {}
        call.save(
            update_fields=["status", "error_message", "call_metadata", "eval_outputs"]
        )

        row = next(
            item
            for item in auth_client.get(
                f"/simulate/v3/test-executions/{test_execution.id}/calls/"
            ).json()["results"]
            if item["id"] == str(call.id)
        )
        assert row["failure_domain"] == "artifact"
        assert row["failure_code"] == "evidence_missing"
        assert row["outcome_reason"] == (
            "This trial couldn't be scored because required tool evidence wasn't captured."
        )
        assert "simulator" not in row["outcome_reason"].lower()

    def test_a_call_where_nothing_it_tests_happened_reads_no_score(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {
            "harness_outcome_status": "no_score",
            "hosted_harness_receipt": {
                "status": "passed",
                "sub_goals": [
                    {
                        "name": "noticed",
                        "held": True,
                        "judged": True,
                        "verdict": "not_applicable",
                        "reason": "Not applicable: the caller never asked to cancel in this call.",
                    }
                ],
            },
        }
        call.eval_outputs = {}
        call.save(update_fields=["status", "call_metadata", "eval_outputs"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )

        assert response.status_code == status.HTTP_200_OK
        row = next(
            item for item in response.json()["results"] if item["id"] == str(call.id)
        )
        assert row["outcome"] == "no_score"
        risk = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        ).json()["dashboard"]["use_case_risk"]
        assert sum(one["no_score"] for one in risk) == 1
        assert row["sub_goal_results"] == [
            {
                "name": "noticed",
                "passed": None,
                "verdict": "skipped",
                "result": "not_applicable",
                "reason": "Not applicable: the caller never asked to cancel in this call.",
                "subject_kind": "task",
                "display_name": "noticed",
            }
        ]

    @pytest.mark.parametrize(
        ("required_rule", "expected"), [(False, "failed"), (True, "failed")]
    )
    def test_a_failed_harness_eval_on_a_call_with_no_scored_sub_goal(
        self,
        settings,
        required_rule,
        expected,
        auth_client,
        test_execution,
        analytics_call_executions,
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = required_rule
        call = analytics_call_executions[0]
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {
            "harness_outcome_status": "no_score",
            "hosted_harness_receipt": {"status": "passed", "sub_goals": []},
        }
        call.eval_outputs = {
            "native": {
                "source": "harness",
                "name": "Native evaluation",
                "output": "Failed",
                "output_type": "Pass/Fail",
                "status": "completed",
            }
        }
        call.save(update_fields=["status", "call_metadata", "eval_outputs"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )

        assert response.status_code == status.HTTP_200_OK
        row = next(
            item for item in response.json()["results"] if item["id"] == str(call.id)
        )
        assert row["outcome"] == expected
        assert row["evaluations"][0]["passed"] is False

    @pytest.mark.parametrize(
        ("required_rule", "expected"), [(False, "passed"), (True, "passed")]
    )
    def test_a_passing_harness_eval_on_a_call_whose_sub_goals_did_not_apply(
        self,
        settings,
        required_rule,
        expected,
        auth_client,
        test_execution,
        analytics_call_executions,
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = required_rule
        call = analytics_call_executions[0]
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {
            "harness_outcome_status": "no_score",
            "hosted_harness_receipt": {"status": "passed", "sub_goals": []},
        }
        call.eval_outputs = {
            "native": {
                "source": "harness",
                "name": "Native evaluation",
                "output": "Passed",
                "output_type": "Pass/Fail",
                "status": "completed",
            }
        }
        call.save(update_fields=["status", "call_metadata", "eval_outputs"])
        url = f"/simulate/v3/test-executions/{test_execution.id}/calls/"

        rows = auth_client.get(url).json()["results"]
        passed = auth_client.get(
            url, {"filters": json.dumps({"status": ["passed"]})}
        ).json()["results"]

        assert next(row for row in rows if row["id"] == str(call.id))["outcome"] == (
            expected
        )
        assert (str(call.id) in {row["id"] for row in passed}) is (expected == "passed")

    def test_calls_rows_expose_scoring_states(
        self, auth_client, test_execution, scenario
    ):
        """Each documented example row comes out of the stored state behind it:
        still scoring, timed out, and nothing to score."""
        from simulate.services.harness_run_evals import EVAL_QUEUED_KEY
        from simulate.services.scoring_status import (
            CSAT_STAMP_KEY,
            REASON_CSAT_NO_EVIDENCE,
            REASON_CSAT_TIMED_OUT_NOT_STARTED,
            REASON_EVAL_TIMED_OUT_RUNNING,
        )

        template = EvalTemplate.objects.create(
            name="Scoring states",
            config={"output": "Pass/Fail"},
            organization=test_execution.run_test.organization,
        )
        tone, resolution = (
            SimulateEvalConfig.objects.create(
                name=name,
                eval_template=template,
                run_test=test_execution.run_test,
                mapping={"conversation": "transcript"},
            )
            for name in ("Tone", "Resolution")
        )
        now = timezone.now()
        closed = {"eval_started": True, "eval_completed": True}

        def _call(call_metadata, eval_outputs):
            return CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
                completed_at=now,
                call_metadata=call_metadata,
                eval_outputs=eval_outputs,
            )

        scoring = _call(
            {
                "eval_started": True,
                EVAL_QUEUED_KEY: {str(tone.id): now.isoformat()},
                "csat_status": "pending",
                CSAT_STAMP_KEY: now.isoformat(),
            },
            {},
        )
        timed_out = _call(
            {
                **closed,
                "csat_status": "timed_out",
                "csat_error": REASON_CSAT_TIMED_OUT_NOT_STARTED,
            },
            {
                str(resolution.id): {
                    "output": None,
                    "reason": REASON_EVAL_TIMED_OUT_RUNNING,
                    "output_type": None,
                    "name": "Resolution",
                    "status": "timed_out",
                    "timestamp": now.isoformat(),
                }
            },
        )
        nothing = _call(
            {**closed, "csat_status": "skipped", "csat_error": REASON_CSAT_NO_EVIDENCE},
            {},
        )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )

        assert response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row for row in response.json()["results"]}

        def _scoring(call):
            row = rows[str(call.id)]
            return {
                key: row[key]
                for key in (
                    "scoring_status",
                    "csat_status",
                    "csat_reason",
                    "evaluations",
                )
            }

        empty = {
            "type": "",
            "value": None,
            "score": None,
            "passed": None,
            "required": False,
            "optional": False,
            "pass_threshold": None,
            "subject_kind": "task",
        }
        assert _scoring(scoring) == {
            "scoring_status": "pending",
            "csat_status": "pending",
            "csat_reason": None,
            "evaluations": [
                {
                    "id": str(tone.id),
                    "name": "Tone",
                    **empty,
                    "reason": "",
                    "status": "pending",
                }
            ],
        }
        assert _scoring(timed_out) == {
            "scoring_status": "timed_out",
            "csat_status": "timed_out",
            "csat_reason": REASON_CSAT_TIMED_OUT_NOT_STARTED,
            "evaluations": [
                {
                    "id": str(resolution.id),
                    "name": "Resolution",
                    **empty,
                    "reason": REASON_EVAL_TIMED_OUT_RUNNING,
                    "status": "timed_out",
                }
            ],
        }
        assert _scoring(nothing) == {
            "scoring_status": "not_applicable",
            "csat_status": "skipped",
            "csat_reason": REASON_CSAT_NO_EVIDENCE,
            "evaluations": [],
        }

    def test_persona_is_not_a_grouping_option(
        self, auth_client, test_execution, analytics_call_executions
    ):
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"group_by": "persona"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_calls_filter_by_goal_sub_goal_and_status(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {
            "harness_outcome_status": "passed",
            "goal": "Returns",
            "hosted_harness_receipt": {"sub_goals": [{"name": "identity_verified"}]},
        }
        call.save(update_fields=["call_metadata"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {
                "filters": json.dumps(
                    {
                        "goal": ["Returns"],
                        "sub_goal": ["identity_verified"],
                        "status": ["passed"],
                    }
                )
            },
        )

        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [str(call.id)]

    def test_calls_filter_by_call_execution_ids(
        self, auth_client, test_execution, analytics_call_executions
    ):
        wanted = sorted(str(call.id) for call in analytics_call_executions[:2])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"filters": json.dumps({"call_execution_id": wanted})},
        )

        assert response.status_code == status.HTTP_200_OK
        assert sorted(row["id"] for row in response.json()["results"]) == wanted
        assert response.json()["count"] == 2
        # The status chips count the handed-off calls, not the whole run.
        assert sum(item["count"] for item in response.json()["facets"]["status"]) == 2

    def test_calls_filter_rejects_malformed_call_execution_id(
        self, auth_client, test_execution, analytics_call_executions
    ):
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"filters": json.dumps({"call_execution_id": ["not-a-uuid"]})},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_dataset_goal_is_used_consistently_for_rows_groups_facets_and_filters(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        dataset_for_scenario,
    ):
        goal_column = Column.objects.create(
            dataset=dataset_for_scenario,
            name="use_case",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        row = Row.objects.filter(dataset=dataset_for_scenario).first()
        Cell.objects.create(
            dataset=dataset_for_scenario,
            column=goal_column,
            row=row,
            value="Dataset-only goal",
        )
        call = analytics_call_executions[0]
        call.row_id = row.id
        call.call_metadata = {"harness_outcome_status": "passed"}
        call.save(update_fields=["row_id", "call_metadata"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {
                "group_by": "goal",
                "filters": json.dumps({"goal": ["Dataset-only goal"]}),
            },
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert [result["id"] for result in body["results"]] == [str(call.id)]
        assert body["results"][0]["goal"] == "Dataset-only goal"
        assert body["groups"][0]["key"] == "Dataset-only goal"
        assert {item["value"] for item in body["facets"]["goal"]} >= {
            "Dataset-only goal"
        }

    @pytest.mark.parametrize("layout", ["child_run", "direct_run"])
    def test_hosted_calls_group_by_their_authored_scenario_axes(
        self,
        layout,
        auth_client,
        organization,
        workspace,
        test_execution,
        analytics_call_executions,
    ):
        def job(**fields):
            return HostedHarnessJob.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                run_id=uuid.uuid4(),
                idempotency_key=uuid.uuid4().hex,
                request_digest=uuid.uuid4().hex,
                schema_version="1.6",
                seed=1,
                artifact_level="standard",
                max_artifact_bytes=1024,
                deadline_at=timezone.now() + timedelta(hours=1),
                scenario_count=1,
                payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
                **fields,
            )

        call = analytics_call_executions[0]
        authored = {
            "scenario_key": "pin-reset",
            "branch": "Caller provides a guest PIN and requests a reset",
            "use_case": "Verify the caller's guest PIN",
            "sub_goals": ["pin_verified", "exact_greeting"],
            "persona": {"accent": "Indian", "age_group": "40-50"},
            "coverage": {"overlay": "prompt_injection", "task": "authenticate_pin"},
        }
        if layout == "child_run":
            # The suite lives on the environment; the run's call carries its key.
            environment = job()
            job(
                environment=environment,
                run_test=test_execution.run_test,
                test_execution=test_execution,
            )
            HostedHarnessScenario.no_workspace_objects.create(
                job=environment, **authored
            )
            call.call_metadata = {
                "harness_scenario_key": "pin-reset",
                "hosted_harness_receipt": {"scenario_key": uuid.uuid4().hex},
            }
            call.save(update_fields=["call_metadata"])
        else:
            # begin_scenarios(): the suite lives on the run's own job and each
            # registration is linked to its call, which carries no key.
            direct = job(
                run_test=test_execution.run_test, test_execution=test_execution
            )
            HostedHarnessScenario.no_workspace_objects.create(
                job=direct, call_execution=call, **authored
            )
        url = f"/simulate/v3/test-executions/{test_execution.id}/calls/"

        expected = {
            "goal": [
                ("Verify the caller's guest PIN", "Verify the caller's guest PIN")
            ],
            "sub_goal": [
                ("exact_greeting", "Exact greeting"),
                ("pin_verified", "Pin verified"),
            ],
            "accent": [("Indian", "Indian")],
            "age": [("40-50", "40-50")],
            "attack": [("prompt_injection", "Injected instruction")],
            "task": [("authenticate_pin", "Authenticate pin")],
        }
        for axis, levels in expected.items():
            body = auth_client.get(url, {"group_by": axis}).json()
            groups = [g for g in body["groups"] if str(call.id) in g["result_ids"]]
            assert sorted((g["key"], g["label"]) for g in groups) == levels, axis
            assert all(g["total"] == 1 for g in groups), axis
            # A call with no authored scenario keeps the existing goal fallbacks.
            others = [g for g in body["groups"] if str(call.id) not in g["result_ids"]]
            assert axis == "goal" or all(g["key"] == "Ungrouped" for g in others), axis

            for key, _ in levels:
                scoped = auth_client.get(
                    url, {"group_by": axis, "group_key": key}
                ).json()
                assert [row["id"] for row in scoped["results"]] == [str(call.id)], axis
        ungrouped = auth_client.get(
            url, {"group_by": "sub_goal", "group_key": "Ungrouped"}
        ).json()
        assert str(call.id) not in [row["id"] for row in ungrouped["results"]]
        assert ungrouped["count"] == len(analytics_call_executions) - 1
        row = next(
            r for r in auth_client.get(url).json()["results"] if r["id"] == str(call.id)
        )
        assert row["goal"] == "Verify the caller's guest PIN"
        assert row["conversation_branch"] == authored["branch"]
        detail = auth_client.get(f"/simulate/v3/call-executions/{call.id}/")
        assert detail.status_code == 200
        assert detail.json()["conversation_branch"] == authored["branch"]

    def test_hosted_call_reads_its_own_run_scenario_before_the_environment_suite(
        self,
        auth_client,
        organization,
        workspace,
        test_execution,
        test_execution_2,
        analytics_call_executions,
    ):
        def job(**fields):
            return HostedHarnessJob.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                run_id=uuid.uuid4(),
                idempotency_key=uuid.uuid4().hex,
                request_digest=uuid.uuid4().hex,
                schema_version="1.6",
                seed=1,
                artifact_level="standard",
                max_artifact_bytes=1024,
                deadline_at=timezone.now() + timedelta(hours=1),
                scenario_count=1,
                payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
                **fields,
            )

        # Two runs of the same environment, each re-authoring the same keys.
        environment = job()
        own_run = job(
            environment=environment,
            run_test=test_execution.run_test,
            test_execution=test_execution,
        )
        sibling_run = job(
            environment=environment,
            run_test=test_execution.run_test,
            test_execution=test_execution_2,
        )
        suites = (
            (environment, "Environment goal"),
            (sibling_run, "Sibling run goal"),
            (own_run, "Own run goal"),
        )
        for owner, goal in suites:
            HostedHarnessScenario.no_workspace_objects.create(
                job=owner,
                scenario_key="pin-reset",
                use_case=goal,
                branch=f"{goal} branch",
            )
        for owner, goal in suites[:2]:
            HostedHarnessScenario.no_workspace_objects.create(
                job=owner, scenario_key="refund", use_case=goal, branch=f"{goal} branch"
            )
        own_key, environment_key, stray_key = analytics_call_executions[:3]
        for call, key in (
            (own_key, "pin-reset"),
            (environment_key, "refund"),
            (stray_key, "never-authored"),
        ):
            call.call_metadata = {"harness_scenario_key": key}
            call.save(update_fields=["call_metadata"])

        url = f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        rows = {row["id"]: row for row in auth_client.get(url).json()["results"]}
        assert rows[str(own_key.id)]["goal"] == "Own run goal"
        assert rows[str(own_key.id)]["conversation_branch"] == "Own run goal branch"
        # A key the run never re-authored comes from the environment, not from
        # a sibling run of the same test, however recent that run is.
        assert rows[str(environment_key.id)]["goal"] == "Environment goal"
        assert rows[str(environment_key.id)]["conversation_branch"] == (
            "Environment goal branch"
        )
        # A key no job authored keeps the plain scenario fallback.
        assert rows[str(stray_key.id)]["goal"] == stray_key.scenario.name
        assert rows[str(stray_key.id)]["conversation_branch"] is None

        groups = auth_client.get(url, {"group_by": "goal"}).json()["groups"]
        by_key = {group["key"]: group["result_ids"] for group in groups}
        assert by_key["Own run goal"] == [str(own_key.id)]
        assert by_key["Environment goal"] == [str(environment_key.id)]
        assert "Sibling run goal" not in by_key
        assert str(stray_key.id) in by_key[stray_key.scenario.name]

    def test_runs_read_together_each_resolve_their_own_scenarios(
        self,
        organization,
        workspace,
        test_execution,
        test_execution_2,
        analytics_call_executions,
        run_test_second_execution_calls,
    ):
        # The trend reads several runs in one queryset; a call must still only
        # see its own run's job and environment, never a sibling run's.
        environment = self._harness_job(organization, workspace)
        for execution, goal in (
            (test_execution, "First run goal"),
            (test_execution_2, "Second run goal"),
        ):
            run_job = self._harness_job(
                organization,
                workspace,
                environment=environment,
                run_test=execution.run_test,
                test_execution=execution,
            )
            HostedHarnessScenario.no_workspace_objects.create(
                job=run_job, scenario_key="pin-reset", use_case=goal
            )
        HostedHarnessScenario.no_workspace_objects.create(
            job=environment, scenario_key="refund", use_case="Environment goal"
        )
        first_call = analytics_call_executions[0]
        second_call, second_environment_call = run_test_second_execution_calls
        for call, key in (
            (first_call, "pin-reset"),
            (second_call, "pin-reset"),
            (second_environment_call, "refund"),
        ):
            call.call_metadata = {"harness_scenario_key": key}
            call.save(update_fields=["call_metadata"])

        goals = dict(
            run_calls_queryset(
                test_execution, [test_execution.id, test_execution_2.id]
            ).values_list("id", "result_goal")
        )

        assert goals[first_call.id] == "First run goal"
        assert goals[second_call.id] == "Second run goal"
        assert goals[second_environment_call.id] == "Environment goal"

    def test_authored_scenario_lookup_does_not_join_the_job_table(
        self, organization, workspace, test_execution
    ):
        # Scenario keys repeat on every run of an environment, so a lookup that
        # joins back to the job table to find the run scans it once per call.
        environment = self._harness_job(organization, workspace)
        self._harness_job(
            organization,
            workspace,
            environment=environment,
            run_test=test_execution.run_test,
            test_execution=test_execution,
        )

        sql = str(run_calls_queryset(test_execution).query)

        assert "simulate_hosted_harness_scenario" in sql
        assert "simulate_hosted_harness_job" not in sql

    def test_calls_read_their_large_json_columns_once_per_row(
        self, test_execution, analytics_call_executions
    ):
        queryset = run_calls_queryset(test_execution)
        sql = str(queryset.query)

        assert "jsonb_path_query_first(\"eval_outputs\", '$')" in sql
        assert "jsonb_path_query_first(\"call_metadata\", '$')" in sql
        # Without the fence the planner inlines the subquery again.
        assert 'OFFSET 0) "simulate_call_execution"' in sql
        assert queryset.count() == len(analytics_call_executions)
        nested = CallExecution.objects.filter(pk__in=queryset.values("pk"))
        assert "jsonb_path_query_first" in str(nested.query)
        assert nested.count() == len(analytics_call_executions)

    def test_an_empty_run_list_reads_no_calls(
        self, test_execution, analytics_call_executions
    ):
        assert list(run_calls_queryset(test_execution, [])) == []

    def test_non_numeric_json_metrics_do_not_break_list_or_analytics(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        score_eval_config,
    ):
        call = analytics_call_executions[0]
        call.conversation_metrics_data = {
            "total_tokens": "unknown",
            "turn_count": "not-a-number",
            "avg_latency_ms": {},
        }
        call.eval_outputs = {
            str(score_eval_config.id): {
                "name": "Accuracy Score",
                "output": "NaN",
                "output_type": "score",
            }
        }
        call.save(update_fields=["conversation_metrics_data", "eval_outputs"])

        list_response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )
        analytics_response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )

        assert list_response.status_code == status.HTTP_200_OK
        assert analytics_response.status_code == status.HTTP_200_OK
        result = next(
            item
            for item in list_response.json()["results"]
            if item["id"] == str(call.id)
        )
        assert result["tokens"] is None
        assert result["turn_count"] is None
        assert result["latency_ms"] is None

    def test_harness_native_evaluations_are_stable_across_list_export_and_analytics(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[-1]
        call.eval_outputs = {
            "policy-check": {
                "source": "harness",
                "name": "Policy check",
                "output": "Passed",
                "output_type": "Pass/Fail",
            }
        }
        call.save(update_fields=["eval_outputs"])

        list_response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"page": 1, "page_size": 1},
        )
        export_response = auth_client.post(
            f"/simulate/v3/test-executions/{test_execution.id}/export/",
            {},
            format="json",
        )
        analytics_response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )

        assert list_response.status_code == status.HTTP_200_OK
        assert {
            column["id"] for column in list_response.json()["evaluation_columns"]
        } >= {"policy-check"}
        csv_body = b"".join(export_response.streaming_content).decode()
        assert "evaluation:Policy check" in csv_body.splitlines()[0]
        evaluations = {
            item["id"]: item for item in analytics_response.json()["evaluations"]
        }
        assert evaluations["policy-check"]["passed"] == 1

    def test_calls_groups_only_reference_the_requested_page(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        organization,
        workspace,
    ):
        other_scenario = Scenarios.objects.create(
            name="Secondary goal",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        other_call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=other_scenario,
            phone_number="+9100000099",
            status="completed",
            overall_score=0.8,
            duration_seconds=30,
        )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"group_by": "goal", "page": 2, "page_size": 1},
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["count"] == len(analytics_call_executions) + 1
        assert body["page"] == 2
        assert body["total_pages"] == 2
        assert [row["id"] for row in body["results"]] == [str(other_call.id)]
        assert len(body["groups"]) == 1
        assert body["groups"][0]["total"] == 1
        assert body["groups"][0]["result_ids"] == [str(other_call.id)]

    def test_sub_goal_groups_match_exact_memberships_across_pages(
        self, analytics_call_executions, django_assert_num_queries
    ):
        first, second, third, fourth = analytics_call_executions
        rows = [
            _call_row(
                first.pk, result_sub_goal=["alpha", "alpha", " beta ", "Ungrouped"]
            ),
            _call_row(second.pk, result_sub_goal=["alpha", "beta"]),
            _call_row(third.pk, result_sub_goal=[]),
            _call_row(fourth.pk, result_sub_goal=[]),
        ]
        with django_assert_num_queries(0):
            groups = group_call_values(rows, "sub_goal", [str(first.pk)], [])
        by_key = {group["key"]: group for group in groups}
        assert {key: group["total"] for key, group in by_key.items()} == {
            "alpha": 2,
            "beta": 1,
            "Ungrouped": 2,
        }
        assert all(group["result_ids"] == [str(first.pk)] for group in groups)

    def test_ungrouped_sub_goal_group_counts_only_calls_with_no_sub_goals(
        self, analytics_call_executions
    ):
        first, second, third, fourth = analytics_call_executions
        rows = [
            _call_row(first.pk, result_sub_goal=[]),
            _call_row(second.pk, result_sub_goal=["alpha"]),
            _call_row(third.pk, result_sub_goal=[]),
            _call_row(fourth.pk, result_sub_goal=["alpha", "beta"]),
        ]
        groups = group_call_values(rows, "sub_goal", [str(first.pk)], [])
        assert [
            (group["key"], group["label"], group["total"], group["result_ids"])
            for group in groups
        ] == [("Ungrouped", "Ungrouped", 2, [str(first.pk)])]

    def test_sub_goal_group_keeps_zero_total_for_normalized_unmatched_key(
        self, analytics_call_executions, django_assert_num_queries
    ):
        call = analytics_call_executions[0]
        rows = [_call_row(call.pk, result_sub_goal=[" padded "])]
        with django_assert_num_queries(0):
            groups = group_call_values(rows, "sub_goal", [str(call.pk)], [])
        assert len(groups) == 1
        assert groups[0]["key"] == "padded"
        assert groups[0]["total"] == 0
        assert groups[0]["aggregates"]["avg_stop_time_after_interruption"] is None
        assert groups[0]["aggregates"]["ai_interruptions"] is None

    def test_empty_group_page_builds_no_groups(self, db, django_assert_num_queries):
        rows = [_call_row(uuid.uuid4(), result_sub_goal=["alpha"])]
        with django_assert_num_queries(0):
            assert group_call_values(rows, "sub_goal", [], []) == []
            assert group_call_values(rows, None, [rows[0]["id"]], []) == []

    def test_visible_groups_preserve_null_keys_and_off_page_totals(
        self, analytics_call_executions, django_assert_num_queries
    ):
        first, second, third, fourth = analytics_call_executions
        rows = [
            _call_row(first.pk, result_goal=None),
            _call_row(second.pk, result_goal=None),
            _call_row(third.pk, result_goal="Returns"),
            _call_row(fourth.pk, result_goal="Returns"),
        ]
        with django_assert_num_queries(0):
            groups = group_call_values(rows, "goal", [str(first.pk)], [])
        assert [
            (group["key"], group["total"], group["result_ids"]) for group in groups
        ] == [("None", 2, [str(first.pk)])]

    def test_groups_are_ordered_largest_first_then_by_label(self):
        rows = [
            _call_row(1, result_goal="Returns"),
            _call_row(2, result_goal="Billing"),
            _call_row(3, result_goal="Billing"),
            _call_row(4, result_goal="account"),
        ]
        groups = group_call_values(rows, "goal", ["1", "2", "4"], [])

        # Ties sort by label without regard to case, so "account" leads "Returns".
        assert [(group["key"], group["total"]) for group in groups] == [
            ("Billing", 2),
            ("account", 1),
            ("Returns", 1),
        ]

    def _calls(self, auth_client, test_execution, **params):
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/", params
        )
        assert response.status_code == status.HTTP_200_OK
        return response.json()

    def test_completed_run_calls_page_is_served_from_cache(
        self, auth_client, test_execution, analytics_call_executions
    ):
        first = self._calls(auth_client, test_execution)
        call = analytics_call_executions[0]
        call.duration_seconds = 600
        call.save(update_fields=["duration_seconds"])

        cached = self._calls(auth_client, test_execution)
        cache.clear()
        fresh = self._calls(auth_client, test_execution)

        assert first["summary"]["duration"]["average"] == 45
        assert cached["summary"] == first["summary"]
        assert fresh["summary"]["duration"]["average"] == 180

    def test_active_run_calls_page_is_never_cached(
        self, auth_client, test_execution, analytics_call_executions
    ):
        test_execution.status = TestExecution.ExecutionStatus.RUNNING
        test_execution.save(update_fields=["status"])
        self._calls(auth_client, test_execution)
        call = analytics_call_executions[0]
        call.duration_seconds = 600
        call.save(update_fields=["duration_seconds"])

        summary = self._calls(auth_client, test_execution)["summary"]
        assert summary["duration"]["average"] == 180

    def test_removing_an_eval_config_refreshes_the_cached_page(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        pass_fail_eval_config,
        score_eval_config,
    ):
        # The removed config is not the last one saved, so no live stamp moves.
        assert score_eval_config.updated_at > pass_fail_eval_config.updated_at
        call = analytics_call_executions[0]
        call.eval_outputs = {
            str(pass_fail_eval_config.id): {"output": "Failed", "status": "completed"}
        }
        call.save(update_fields=["eval_outputs"])
        before = self._calls(auth_client, test_execution)["summary"]["outcomes"]
        assert before["failed"] == 1

        # The soft delete the run test view does, which leaves updated_at alone.
        pass_fail_eval_config.deleted = True
        pass_fail_eval_config.deleted_at = timezone.now()
        pass_fail_eval_config.save(update_fields=["deleted", "deleted_at"])

        after = self._calls(auth_client, test_execution)["summary"]["outcomes"]
        assert after["failed"] == 0

    def _threshold_eval(self, organization, run_test, analytics_call_executions):
        template = EvalTemplate.objects.create(
            name="Accuracy",
            organization=organization,
            output_type_normalized="percentage",
            pass_threshold=0.5,
        )
        config = SimulateEvalConfig.objects.create(
            name="Accuracy", run_test=run_test, eval_template=template
        )
        call = analytics_call_executions[0]
        call.eval_outputs = {
            str(config.id): {
                "output": 0.6,
                "output_type": "percentage",
                "status": "completed",
            }
        }
        call.save(update_fields=["eval_outputs"])
        return template, config

    def test_an_eval_binding_edit_without_updated_at_refreshes_the_cached_page(
        self,
        auth_client,
        organization,
        run_test,
        test_execution,
        analytics_call_executions,
    ):
        _, config = self._threshold_eval(
            organization, run_test, analytics_call_executions
        )
        before = self._calls(auth_client, test_execution)["summary"]["outcomes"]
        assert (before["passed"], before["failed"]) == (1, 0)

        # The assistant's update tool saves only the fields it changed.
        config.config = {"pass_threshold": 0.9}
        config.save(update_fields=["config"])

        after = self._calls(auth_client, test_execution)["summary"]["outcomes"]
        assert (after["passed"], after["failed"]) == (0, 1)

    def test_an_eval_template_edit_refreshes_the_cached_page(
        self,
        auth_client,
        organization,
        run_test,
        test_execution,
        analytics_call_executions,
    ):
        template, _ = self._threshold_eval(
            organization, run_test, analytics_call_executions
        )
        before = self._calls(auth_client, test_execution)["summary"]["outcomes"]
        assert (before["passed"], before["failed"]) == (1, 0)

        template.pass_threshold = 0.9
        template.save()

        after = self._calls(auth_client, test_execution)["summary"]["outcomes"]
        assert (after["passed"], after["failed"]) == (0, 1)

    def test_calls_pages_slice_the_cached_rows(
        self, auth_client, test_execution, analytics_call_executions
    ):
        first = self._calls(auth_client, test_execution, page=1, page_size=3)
        second = self._calls(auth_client, test_execution, page=2, page_size=3)
        third = self._calls(auth_client, test_execution, page=3, page_size=3)

        first_ids = [row["id"] for row in first["results"]]
        second_ids = [row["id"] for row in second["results"]]
        assert (first["count"], first["total_pages"]) == (4, 2)
        assert (len(first_ids), len(second_ids), second["page"]) == (3, 1, 2)
        assert set(first_ids + second_ids) == {
            str(call.id) for call in analytics_call_executions
        }
        assert third["results"] == []

    def test_run_summary_stays_whole_while_the_page_is_filtered(
        self, auth_client, test_execution, analytics_call_executions
    ):
        body = self._calls(
            auth_client, test_execution, filters=json.dumps({"status": ["error"]})
        )

        assert (body["count"], body["summary"]["total"]) == (1, 1)
        assert body["execution"]["summary"]["total"] == 4

    def test_a_new_completion_time_refreshes_the_cached_page(
        self, auth_client, test_execution, analytics_call_executions
    ):
        runs = TestExecution.objects.filter(id=test_execution.id)
        first_completion = timezone.now() - timedelta(minutes=10)
        runs.update(completed_at=first_completion)
        self._calls(auth_client, test_execution)
        call = analytics_call_executions[0]
        call.duration_seconds = 600
        call.save(update_fields=["duration_seconds"])
        # A rerun ends by stamping the run again.
        runs.update(completed_at=first_completion + timedelta(minutes=5))

        summary = self._calls(auth_client, test_execution)["summary"]
        assert summary["duration"]["average"] == 180

    def test_deleting_a_call_refreshes_the_cached_page(
        self, auth_client, test_execution, analytics_call_executions
    ):
        assert self._calls(auth_client, test_execution)["count"] == 4

        deleted = auth_client.delete(
            f"/simulate/call-executions/{analytics_call_executions[0].id}/delete/"
        )
        assert deleted.status_code == status.HTTP_204_NO_CONTENT

        after = self._calls(auth_client, test_execution)
        assert (after["count"], len(after["results"])) == (3, 3)
        assert after["summary"]["total"] == 3
        assert sum(facet["count"] for facet in after["facets"]["status"]) == 3

    def test_grouping_without_a_key_reads_the_same_cached_rows(
        self, auth_client, test_execution, analytics_call_executions
    ):
        first = self._calls(auth_client, test_execution)
        call = analytics_call_executions[0]
        call.duration_seconds = 600
        call.save(update_fields=["duration_seconds"])

        # Still the first pass: a grouping with no key filters nothing.
        grouped = self._calls(auth_client, test_execution, group_by="status")
        assert grouped["summary"] == first["summary"]
        assert grouped["groups"]

    def test_a_group_key_is_cached_per_grouping(
        self, auth_client, test_execution, analytics_call_executions
    ):
        by_status = self._calls(
            auth_client, test_execution, group_by="status", group_key="error"
        )
        by_goal = self._calls(
            auth_client, test_execution, group_by="goal", group_key="error"
        )

        assert (by_status["count"], by_goal["count"]) == (1, 0)

    @staticmethod
    def _set_harness_outcome(call, outcome):
        CallExecution.objects.filter(pk=call.pk).update(
            call_metadata={"harness_outcome_status": outcome}
        )

    def test_hand_off_facets_read_calls_newer_than_the_page_cache(
        self, auth_client, test_execution, analytics_call_executions
    ):
        first, second = analytics_call_executions[:2]
        for call in (first, second):
            self._set_harness_outcome(call, "passed")
        self._calls(auth_client, test_execution)
        # A filtered page caches the whole run's rows as well.
        self._calls(
            auth_client, test_execution, filters=json.dumps({"status": ["passed"]})
        )
        self._set_harness_outcome(second, "failed")

        body = self._calls(
            auth_client,
            test_execution,
            filters=json.dumps(
                {"call_execution_id": [str(first.id).upper(), str(second.id)]}
            ),
        )

        assert body["facets"]["status"] == [
            {"value": "failed", "count": 1},
            {"value": "passed", "count": 1},
        ]

    def test_facets_cache_miss_reads_calls_newer_than_the_page_cache(
        self, auth_client, test_execution, analytics_call_executions, monkeypatch
    ):
        class NoFacetsCache:
            def get(self, key):
                return None

            def set(self, key, value, timeout=None):
                pass

        monkeypatch.setattr(
            "simulate.services.run_results_v3_queries.cache", NoFacetsCache()
        )
        first = analytics_call_executions[0]
        self._set_harness_outcome(first, "passed")
        self._calls(auth_client, test_execution)
        self._set_harness_outcome(first, "failed")

        body = self._calls(auth_client, test_execution)

        statuses = {item["value"]: item["count"] for item in body["facets"]["status"]}
        assert statuses.get("failed") == 1
        assert "passed" not in statuses

    def test_hand_off_facets_on_a_running_run_scope_mixed_case_ids(
        self, auth_client, test_execution, analytics_call_executions
    ):
        TestExecution.objects.filter(pk=test_execution.pk).update(
            status=TestExecution.ExecutionStatus.RUNNING
        )
        failed = analytics_call_executions[3]

        body = self._calls(
            auth_client,
            test_execution,
            filters=json.dumps({"call_execution_id": [str(failed.id).upper()]}),
        )

        assert body["facets"]["status"] == [{"value": "error", "count": 1}]
        assert sum(item["count"] for item in body["facets"]["goal"]) == 1

    def test_warm_hand_off_facets_scan_the_calls_without_the_sql_read_model(
        self,
        auth_client,
        test_execution,
        test_execution_2,
        analytics_call_executions,
        scenario,
        monkeypatch,
    ):
        first, second, deleted = analytics_call_executions[:3]
        for call in (first, second):
            self._set_harness_outcome(call, "passed")
        CallExecution.objects.filter(pk=deleted.pk).update(deleted=True)
        other_run = CallExecution.objects.create(
            test_execution=test_execution_2, scenario=scenario, status="failed"
        )
        hand_off = json.dumps(
            {
                "call_execution_id": [
                    str(first.id).upper(),
                    str(second.id),
                    str(other_run.id),
                    str(deleted.id),
                ]
            }
        )
        # Caches the hand-off's rows and the whole run's rows.
        cold = self._calls(auth_client, test_execution, filters=hand_off)
        assert cold["facets"]["status"] == [{"value": "passed", "count": 2}]
        self._set_harness_outcome(second, "failed")

        def no_sql(*args, **kwargs):
            raise AssertionError("facets compiled the SQL read model")

        monkeypatch.setattr("simulate.views.run_results_v3.run_calls_queryset", no_sql)
        warm = self._calls(auth_client, test_execution, filters=hand_off)

        assert [row["id"] for row in warm["results"]] == [
            row["id"] for row in cold["results"]
        ]
        assert warm["count"] == 2
        assert warm["facets"]["status"] == [
            {"value": "failed", "count": 1},
            {"value": "passed", "count": 1},
        ]
        assert warm["facets"]["goal"] == cold["facets"]["goal"]
        assert sum(item["count"] for item in warm["facets"]["goal"]) == 2

    def test_scoring_configs_load_once_and_warn_only_when_a_read_scores(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        run_test,
        score_template,
        caplog,
    ):
        SimulateEvalConfig.objects.create(
            name="Bad threshold",
            eval_template=score_template,
            run_test=run_test,
            config={"pass_threshold": 70},
        )
        logger = "simulate.services.run_results_v3_scoring"

        def warnings():
            return [
                record
                for record in caplog.records
                if record.name == logger and "Invalid pass_threshold" in record.message
            ]

        with (
            caplog.at_level("WARNING", logger=logger),
            CaptureQueriesContext(connection) as queries,
        ):
            # Cold and filtered: both the SQL read model and the scan score.
            self._calls(auth_client, test_execution, search="Scenario")
        assert len(warnings()) == 1
        config_reads = [
            query["sql"]
            for query in queries.captured_queries
            if 'FROM "simulate_eval_config"' in query["sql"]
        ]
        # The catalog, two page-cache keys and the one scoring load.
        assert len(config_reads) == 4, config_reads

        caplog.clear()
        with caplog.at_level("WARNING", logger=logger):
            self._calls(auth_client, test_execution, search="Scenario")
        assert warnings() == []

    def test_groups_score_an_eval_the_catalog_has_not_listed(
        self, auth_client, test_execution, analytics_call_executions
    ):
        # The catalog is cached here, before the call carries the eval.
        assert self._calls(auth_client, test_execution)["evaluation_columns"] == []
        call = analytics_call_executions[0]
        call.eval_outputs = {
            "native-check": {
                "source": "harness",
                "name": "Native check",
                "output": "Passed",
                "status": "completed",
            }
        }
        call.save(update_fields=["eval_outputs"])

        body = self._calls(auth_client, test_execution, group_by="status")
        scored = {
            group["key"]: group["aggregates"]["evaluations"]["native-check"]
            for group in body["groups"]
        }
        assert scored["passed"] == {"scored": 1, "score_sum": 1.0}

    def test_calls_page_is_served_when_the_cache_cannot_store_it(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        monkeypatch,
        caplog,
    ):
        class RefusesWrites:
            timeouts = []

            def get(self, key):
                return None

            def set(self, key, value, timeout):
                self.timeouts.append(timeout)
                raise RuntimeError("cache write refused")

            def set_many(self, data, timeout):
                self.timeouts.append(timeout)
                raise RuntimeError("cache write refused")

        page_cache = RefusesWrites()
        monkeypatch.setattr("simulate.services.run_results_v3_page.cache", page_cache)

        with caplog.at_level("WARNING", logger="simulate.services.run_results_v3_page"):
            body = self._calls(auth_client, test_execution)
        assert body["count"] == len(analytics_call_executions)
        assert "Could not cache 4 calls of run" in caplog.text
        # Every stale case the key does not cover is bounded by this lifetime.
        assert len(page_cache.timeouts) == 1
        assert 0 < page_cache.timeouts[0] <= 5 * 60

    def test_detail_uses_v3_route(self, auth_client, analytics_call_executions):
        call = analytics_call_executions[0]
        call.call_metadata = {"harness_outcome_status": "passed", "use_case": "Returns"}
        call.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {
                        "name": "lookup_order",
                        "arguments": {"order_id": "AB-1"},
                        "result": {"status": "shipped"},
                        "duration_ms": 309,
                    },
                    {
                        "name": "Refund worker",
                        "delegated_to": "Refund worker",
                        "result": "refunded",
                    },
                ]
            }
        }
        call.save(update_fields=["call_metadata", "provider_call_data"])

        response = auth_client.get(f"/simulate/v3/call-executions/{call.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["outcome"] == "passed"
        assert response.json()["goal"] == "Returns"
        assert response.json()["function_calls"] == [
            {
                "name": "lookup_order",
                "arguments": {"order_id": "AB-1"},
                "result": {"status": "shipped"},
                "duration_ms": 309,
                "kind": "agent_call",
                "tool_label": "Tool call",
            },
            # A hand-off keeps who it went to, so a reader can tell it from a tool call.
            {
                "name": "Refund worker",
                "delegated_to": "Refund worker",
                "result": "refunded",
                "kind": "agent_call",
                "tool_label": "Hand-off",
            },
        ]

    def test_analytics_exposes_truthful_coverage(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {"harness_outcome_status": "passed"}
        call.avg_agent_latency_ms = 300
        call.save(update_fields=["call_metadata", "avg_agent_latency_ms"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["summary"]["outcomes"] == {
            "queued": 0,
            "in_progress": 0,
            "passed": 1,
            "failed": 0,
            "error": 1,
            "cancelled": 0,
            "inconclusive": 2,
            "no_score": 0,
        }
        # The failed transport has no hosted membership: it is a graded failure.
        assert body["summary"]["measured"] == 2
        assert body["summary"]["pass_rate"] == 50.0
        assert body["summary"]["latency"]["measured"] == 1
        assert body["summary"]["latency"]["total"] == 4
        assert "critical_failures" not in body["summary"]

    def test_analytics_scores_trials_per_scenario_without_counting_errors(
        self, auth_client, test_execution, scenario
    ):
        """3 scenarios x 2 trials: one always passes, one flips, one fails then errors."""
        test_execution.trials = 2
        test_execution.save(update_fields=["trials"])
        verdicts = {
            "always-passes": ["passed", "passed"],
            "flips": ["passed", "failed"],
            "fails-then-errors": ["failed", "errored"],
        }
        for key, outcomes in verdicts.items():
            for trial, outcome in enumerate(outcomes, start=1):
                eval_output = {
                    "source": "harness",
                    "name": "Policy check",
                    "output": {"passed": "Passed", "failed": "Failed"}.get(outcome),
                    "status": "Failed" if outcome == "errored" else "completed",
                    "output_type": "Pass/Fail",
                }
                CallExecution.objects.create(
                    test_execution=test_execution,
                    scenario=scenario,
                    phone_number=f"+91{trial}{len(key)}",
                    status="completed",
                    duration_seconds=60,
                    ended_reason="simulator_end_call",
                    simulation_call_type="voice",
                    call_metadata={
                        "harness_outcome_status": outcome,
                        "harness_scenario_key": key,
                        "harness_trial_index": trial,
                    },
                    eval_outputs={"policy-check": eval_output},
                )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["summary"]["outcomes"]["error"] == 1
        # Harness metadata alone does not exempt the errored trial from grading.
        assert body["summary"]["measured"] == 6
        assert body["summary"]["pass_rate"] == 50.0
        assert {row["scenario"]: row["total"] for row in body["scenario_risk"]} == {
            "always-passes": 2,
            "flips": 2,
            "fails-then-errors": 2,
        }
        reliability = body["reliability"]
        assert reliability["trials"] == 2
        assert reliability["scenarios"] == 3
        assert reliability["consistent_pass"] == 1
        assert reliability["passed_at_least_once"] == 2
        # Every scenario ran twice; the errored trial still counts as a run.
        assert reliability["repeated"] == 3
        assert reliability["flaky"] == 1
        by_key = {row["scenario"]: row for row in reliability["rows"]}
        assert by_key["flips"]["verdict"] == "flaky"
        assert by_key["fails-then-errors"]["error"] == 1
        # Trial reliability still excludes the errored trial: (1 + 1/2 + 0) / 3.
        assert reliability["inconclusive"] == 1
        assert reliability["pass_hat_1"] == 50.0
        assert reliability["k"] == 2
        assert reliability["pass_hat_k"] == 50.0
        assert reliability["pass_hat_k_scenarios"] == 2
        # Three scenarios are too few for a range worth acting on.
        assert reliability["pass_rate_interval"] is None
        # The run header reads the same block without the full analytics payload.
        headline = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/reliability/"
        )
        assert headline.status_code == status.HTTP_200_OK
        assert headline.json() == reliability
        evaluation = next(
            row for row in body["evaluations"] if row["id"] == "policy-check"
        )
        assert (evaluation["passed"], evaluation["failed"], evaluation["errored"]) == (
            3,
            2,
            1,
        )
        dashboard = body["dashboard"]
        endings = {
            segment["label"]: segment["count"]
            for segment in next(
                chart
                for chart in dashboard["breakdowns"]
                if chart["key"] == "disconnection"
            )["segments"]
        }
        assert endings == {"Simulator ended": 6}
        drop_off = next(
            metric for metric in dashboard["metrics"] if metric["key"] == "drop_off"
        )
        assert drop_off["value"] is None
        assert drop_off["measured"] == 0
        assert dashboard["evaluation_summary"]["pass_rate"] == 50.0

    def test_end_reason_categories_do_not_imply_early_caller_drop_off(
        self, auth_client, test_execution, scenario
    ):
        cases = {
            "simulator_end_call": "Simulator ended",
            "target_end_call": "Agent ended",
            "target_disconnected": "Agent disconnected",
            "session_closed": "Session closed",
            "participant_disconnected": "Disconnected",
            "room_disconnected": "Disconnected",
            "provider_disconnected": "Disconnected",
            "closing_loop": "Completed",
            "some-new-provider-reason": "Unrecognised",
        }
        for index, reason in enumerate(cases):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                phone_number=f"+931234560{index}",
                status="completed",
                ended_reason=reason,
                call_metadata={
                    "harness_outcome_status": "failed",
                    "hosted_harness_receipt": {
                        "call": {
                            "stop_reason": reason,
                            "script_completed": reason == "simulator_end_call",
                        }
                    },
                },
            )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == status.HTTP_200_OK
        dashboard = response.json()["dashboard"]
        chart = next(
            item for item in dashboard["breakdowns"] if item["key"] == "disconnection"
        )
        assert {item["label"]: item["count"] for item in chart["segments"]} == dict(
            Counter(cases.values())
        )
        assert response.json()["summary"]["outcomes"]["failed"] == len(cases)
        drop_off = next(
            item for item in dashboard["metrics"] if item["key"] == "drop_off"
        )
        assert drop_off["value"] == 0
        assert drop_off["measured"] == len(cases)
        assert set(test_execution.calls.values_list("ended_reason", flat=True)) == set(
            cases
        )

    @pytest.mark.parametrize(
        ("stop_reason", "expected_drop_off"),
        [
            ("simulator_end_call", 33.33),
            ("customer-ended-call", 33.33),
        ],
    )
    def test_drop_off_counts_only_early_caller_hangups_with_failed_evaluations(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        stop_reason,
        expected_drop_off,
    ):
        cases = [
            (True, "failed"),
            (False, "failed"),
            (False, "passed"),
            (False, "error"),
        ]
        for call, (script_completed, outcome) in zip(
            analytics_call_executions, cases, strict=True
        ):
            call.status = (
                CallExecution.CallStatus.FAILED
                if outcome == "error"
                else CallExecution.CallStatus.COMPLETED
            )
            call.ended_reason = stop_reason
            call.call_metadata = {
                "harness_outcome_status": outcome,
                "hosted_harness_receipt": {
                    "call": {
                        "stop_reason": stop_reason,
                        "script_completed": script_completed,
                    }
                },
            }
            call.save(update_fields=["status", "ended_reason", "call_metadata"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == status.HTTP_200_OK
        metric = next(
            item
            for item in response.json()["dashboard"]["metrics"]
            if item["key"] == "drop_off"
        )
        assert metric["measured"] == 3
        assert metric["value"] == expected_drop_off

    def test_voice_call_without_transcript_counts_as_connected(
        self, auth_client, test_execution, scenario
    ):
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=30,
            message_count=0,
            transcript_available=False,
        )
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == status.HTTP_200_OK
        dashboard = response.json()["dashboard"]
        assert connected_call_count(test_execution) == 1
        assert dashboard["run_health"]["connected"] == 1
        rate = next(
            row for row in dashboard["metrics"] if row["key"] == "connected_rate"
        )
        assert rate["value"] == 100

    def test_dashboard_prioritises_decision_metrics_and_shared_scenario_change(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        scenario,
    ):
        def evaluation(passed):
            return {
                "policy": {
                    "name": "Policy",
                    "output": {"passed": "Passed" if passed else "Failed"},
                    "source": "harness",
                }
            }

        current = [
            ("shared-pass", True, "customer-ended-call", 10, 9, 500),
            ("shared-fail", False, "customer-ended-call", 20, 8, 2000),
            ("current-only", True, "assistant-ended-call", 30, 4, None),
        ]
        for call, (key, passed, ended, customer_cost, csat, latency) in zip(
            analytics_call_executions[:3], current, strict=True
        ):
            call.call_metadata = {
                "harness_scenario_key": key,
                "harness_outcome_status": "passed" if passed else "failed",
            }
            call.eval_outputs = evaluation(passed)
            call.ended_reason = ended
            call.customer_cost_cents = customer_cost
            call.cost_cents = 999
            call.conversation_metrics_data = {"csat_score": csat}
            call.avg_agent_latency_ms = latency
            call.transcript_available = True
            call.message_count = 2
            call.save()

        previous = TestExecution.objects.create(
            run_test=test_execution.run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=3,
            total_calls=3,
            completed_calls=3,
            failed_calls=0,
            simulator_agent=test_execution.simulator_agent,
            agent_definition=test_execution.agent_definition,
        )
        TestExecution.objects.filter(id=previous.id).update(
            created_at=test_execution.created_at - timedelta(minutes=1)
        )
        for index, (key, passed) in enumerate(
            [
                ("shared-pass", False),
                ("shared-fail", True),
                ("previous-only", True),
            ]
        ):
            CallExecution.objects.create(
                test_execution=previous,
                scenario=scenario,
                phone_number=f"+960000000{index}",
                status="completed",
                call_metadata={
                    "harness_scenario_key": key,
                    "harness_outcome_status": "passed" if passed else "failed",
                },
                eval_outputs=evaluation(passed),
                transcript_available=True,
                message_count=2,
            )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )

        assert response.status_code == status.HTTP_200_OK
        dashboard = response.json()["dashboard"]
        metrics = {row["key"]: row for row in dashboard["metrics"]}
        assert metrics["drop_off"]["value"] is None
        assert metrics["drop_off"]["measured"] == 0
        # Spend on the failed call is included, but only the target agent's
        # provider-reported cost is used: (10 + 20 + 30) / 2 passing calls.
        assert metrics["cost_per_pass"]["value"] == 30.0
        assert metrics["cost_per_pass"]["measured"] == 3
        assert dashboard["csat"]["satisfied"] == 2
        assert dashboard["csat"]["satisfied_percent"] == 66.67
        assert dashboard["agent_response_time"]["p95"] == 1925.0
        assert dashboard["comparison"] == {
            "available": True,
            "previous_execution_id": str(previous.id),
            "shared_scenarios": 2,
            "newly_passing": ["shared-pass"],
            "newly_failing": ["shared-fail"],
        }
        assert dashboard["run_health"] == {
            "show_banner": True,
            "attempted": 4,
            "ran_cleanly": 3,
            "connected": 3,
            "errored": 1,
            "not_evaluated": 0,
            "eval_errors": 0,
        }

    def test_export_applies_filters_to_underlying_rows(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {"harness_outcome_status": "passed"}
        call.save(update_fields=["call_metadata"])

        response = auth_client.post(
            f"/simulate/v3/test-executions/{test_execution.id}/export/",
            {"filters": {"status": ["passed"]}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        csv_body = b"".join(response.streaming_content).decode()
        assert str(call.id) in csv_body
        assert str(analytics_call_executions[-1].id) not in csv_body

    @pytest.mark.parametrize(
        ("queued_status", "active_status"),
        [("pending", "ongoing"), ("queued", "analyzing")],
    )
    @pytest.mark.parametrize(
        ("harness_outcome", "ended_reason"),
        [
            (None, None),
            ("escalated", None),
            ("handoff", None),
            (None, "warm-transfer-completed"),
        ],
    )
    def test_goal_outcome_chart_drill_down_matches_list_and_export(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        queued_status,
        active_status,
        harness_outcome,
        ended_reason,
    ):
        transferred, passed, queued, in_progress = analytics_call_executions
        for call in (transferred, passed):
            call.call_metadata = {"harness_outcome_status": "passed"}
            call.save(update_fields=["call_metadata"])
        transferred.ended_reason = "warm-transfer-completed"
        transferred.save(update_fields=["ended_reason"])
        for call, call_status in (
            (queued, queued_status),
            (in_progress, active_status),
        ):
            call.status = call_status
            call.call_metadata = {"harness_outcome_status": harness_outcome}
            call.ended_reason = ended_reason
            call.save(update_fields=["status", "call_metadata", "ended_reason"])

        base = f"/simulate/v3/test-executions/{test_execution.id}"
        dashboard = auth_client.get(f"{base}/analytics/").json()["dashboard"]
        chart = next(
            item for item in dashboard["breakdowns"] if item["key"] == "goal_outcome"
        )
        counts = {segment["label"]: segment["count"] for segment in chart["segments"]}
        assert counts["passed"] == counts["escalated"] == 1
        assert counts["queued"] == counts["in_progress"] == 1
        assert sum(counts.values()) == chart["total"] == 4
        assert sum(segment["share"] for segment in chart["segments"]) == 100

        for outcome, expected in (
            ("passed", passed),
            ("escalated", transferred),
            ("queued", queued),
            ("in_progress", in_progress),
        ):
            filters = {"goal_outcome": [outcome]}
            response = auth_client.get(
                f"{base}/calls/", {"filters": json.dumps(filters)}
            )
            assert response.status_code == 200
            assert response.json()["count"] == counts[outcome]
            assert [row["id"] for row in response.json()["results"]] == [
                str(expected.id)
            ]

            export = auth_client.post(
                f"{base}/export/", {"filters": filters}, format="json"
            )
            assert export.status_code == 200
            csv_body = b"".join(export.streaming_content).decode()
            assert str(expected.id) in csv_body
            for other in analytics_call_executions:
                if other != expected:
                    assert str(other.id) not in csv_body

    @pytest.mark.parametrize(
        ("call_status", "outcome"),
        [
            ("pending", "queued"),
            ("queued", "queued"),
            ("ongoing", "in_progress"),
            ("analyzing", "in_progress"),
        ],
    )
    def test_goal_outcome_chart_counts_all_active_calls(
        self,
        auth_client,
        test_execution,
        analytics_call_executions,
        call_status,
        outcome,
    ):
        for call in analytics_call_executions:
            call.status = call_status
            call.save(update_fields=["status"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == status.HTTP_200_OK
        chart = next(
            item
            for item in response.json()["dashboard"]["breakdowns"]
            if item["key"] == "goal_outcome"
        )
        segment = next(item for item in chart["segments"] if item["label"] == outcome)
        assert segment == {
            "label": outcome,
            "count": 4,
            "share": 100.0,
            "statuses": [outcome],
        }
        assert sum(item["count"] for item in chart["segments"]) == chart["total"] == 4

    def test_dashboard_distinguishes_missing_metrics_and_tool_verdicts(
        self, auth_client, test_execution, analytics_call_executions
    ):
        from simulate.serializers.run_dashboard_v3 import RunDashboardV3Serializer

        call = analytics_call_executions[0]
        call.call_metadata = {"harness_outcome_status": "failed"}
        call.conversation_metrics_data = {"csat_score": 7, "turn_count": 3}
        call.provider_call_data = {
            "livekit": {
                "tool_calls": [
                    {"name": "lookup", "ok": True},
                    {"name": "lookup", "ok": False},
                    {"name": "unclassified", "result": {"order_id": "synthetic-order"}},
                ]
            }
        }
        call.customer_latency_metrics = {
            "systemMetrics": {"model": 240, "voice": "unavailable"}
        }
        call.simulation_call_type = "voice"
        call.save()
        other = analytics_call_executions[1]
        other.conversation_metrics_data = {"csat_score": "unavailable"}
        other.save(update_fields=["conversation_metrics_data"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == 200
        dashboard = response.json()["dashboard"]
        serializer = RunDashboardV3Serializer(data=dashboard)
        assert serializer.is_valid(), serializer.errors
        metrics = {row["key"]: row for row in dashboard["metrics"]}
        assert "turn_count" not in metrics
        assert metrics["total"]["label"] == "Total calls"
        assert {"pass_rate", "ran_cleanly", "wpm", "stop", "talk"} <= metrics.keys()
        assert metrics["talk"]["unit"] == "percent"
        assert metrics["csat"]["value"] == 7
        assert metrics["csat"]["measured"] == 1
        tools = {row["name"]: row for row in dashboard["tools"]["failures"]}
        assert tools["lookup"]["failure_rate"] == 50
        assert tools["lookup"]["measured"] == 2
        assert tools["unclassified"]["failure_rate"] is None
        assert dashboard["series_mode"] == "calls"
        assert len(dashboard["agent_latency_percentiles"]) == 101
        assert all(
            sum(segment["count"] for segment in chart["segments"]) == 4
            for chart in dashboard["breakdowns"]
        )
        assert "failure_attribution" in {
            row["key"] for row in dashboard["unavailable_features"]
        }

    def test_dashboard_labels_a_chat_run_and_hides_voice_only_tiles(
        self, auth_client, test_execution, analytics_call_executions
    ):
        for call in analytics_call_executions:
            call.simulation_call_type = "text"
            call.save(update_fields=["simulation_call_type"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == 200
        metrics = {row["key"]: row for row in response.json()["dashboard"]["metrics"]}
        assert not {"wpm", "stop", "talk", "turn_count"} & metrics.keys()
        assert {key: metrics[key]["label"] for key in metrics} == {
            "pass_rate": "Chats passed",
            # Trial reliability, labelled as such so it never reads as a second pass rate.
            "trial_pass": "Reliability (errors excluded)",
            "total": "Total chats",
            "ran_cleanly": "Chats ran cleanly",
            "connected_rate": "Chats connected (%)",
            "drop_off": "Drop-off",
            "csat": "Avg CSAT (0–10)",
            "agent_latency": "Agent response time",
            "duration": "Avg chat duration",
            "turns": "Avg turns/chat",
            "duration_p90": "Chat duration p90",
            "cost_per_pass": "Cost / pass",
            "total_cost": "Total cost",
        }
        target = response.json()["dashboard"]["agent_response_time"]["target_ms"]
        assert target == 3000

    def _dashboard(self, auth_client, test_execution):
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == 200
        return response.json()["dashboard"]

    def test_dashboard_latency_percentiles_use_agent_latency_not_call_length(
        self, auth_client, test_execution, scenario
    ):
        _latency_calls(
            test_execution,
            scenario,
            [(100, 1, 0), (200, 2, 1), (300, 3, 2), (400, 4, 3)],
        )
        dashboard = self._dashboard(auth_client, test_execution)
        curve = dashboard["agent_latency_percentiles"]
        assert [row["percentile"] for row in curve] == list(range(101))
        assert curve[0]["value"] == 100
        assert curve[50]["value"] == 250
        assert curve[90]["value"] == pytest.approx(370)
        assert curve[99]["value"] == pytest.approx(397)
        assert curve[100]["value"] == 400
        call_length = dashboard["latency_percentiles"]
        assert [row["percentile"] for row in call_length] == list(range(101))
        assert call_length[0]["value"] == 1000
        assert call_length[50]["value"] == 2500
        assert call_length[100]["value"] == 4000

    def test_dashboard_latency_excludes_unmeasured_calls(
        self, auth_client, test_execution, scenario
    ):
        _latency_calls(
            test_execution,
            scenario,
            [(None, 10, 0), (-5, 10, 1), (0, 10, 2), (300, 10, 3), (500, 10, None)],
        )
        dashboard = self._dashboard(auth_client, test_execution)
        curve = dashboard["agent_latency_percentiles"]
        assert dashboard["distributions"][0]["measured"] == 3
        assert curve[0]["value"] == 0
        assert curve[100]["value"] == 500

    def test_dashboard_latency_is_null_when_no_call_measured(
        self, auth_client, test_execution, analytics_call_executions
    ):
        dashboard = self._dashboard(auth_client, test_execution)
        curve = dashboard["agent_latency_percentiles"]
        assert len(curve) == 101
        assert all(row["value"] is None for row in curve)
        assert dashboard["distributions"][0] == {
            "key": "latency_ms",
            "measured": 0,
            "average": None,
            "max": None,
            "p50": None,
            "p90": None,
            "p99": None,
        }

    def test_dashboard_distribution_latency_row_matches_curve(
        self, auth_client, test_execution, scenario
    ):
        _latency_calls(
            test_execution,
            scenario,
            [(100, 1, 0), (200, 2, 1), (300, 3, 2), (400, 4, 3)],
        )
        dashboard = self._dashboard(auth_client, test_execution)
        assert [row["key"] for row in dashboard["distributions"]] == [
            "latency_ms",
            "duration_seconds",
            "tokens",
            "cost_cents",
            "turns",
            "end_to_end_ms",
        ]
        call_length = dashboard["distributions"][-1]
        assert call_length["measured"] == 4
        assert call_length["p50"] == 2500
        assert call_length["max"] == 4000
        latency = dashboard["distributions"][0]
        curve = dashboard["agent_latency_percentiles"]
        assert latency["measured"] == 4
        assert latency["average"] == 250
        assert latency["max"] == 400
        for percentile in (50, 90, 99):
            assert latency[f"p{percentile}"] == curve[percentile]["value"]
        duration = dashboard["distributions"][1]
        assert duration["p50"] == 2.5
        assert duration["max"] == 4

    def test_dashboard_series_carries_per_call_latency(
        self, auth_client, test_execution, scenario
    ):
        _latency_calls(
            test_execution,
            scenario,
            [(100, 1, 0), (-5, 2, 1), (None, 3, 2), (0, 4, 3), (300, 5, 4)],
        )
        dashboard = self._dashboard(auth_client, test_execution)
        assert dashboard["series_mode"] == "calls"
        assert [row["latency_ms"] for row in dashboard["series"]] == [
            100,
            None,
            None,
            0,
            300,
        ]
        assert [row["duration_ms"] for row in dashboard["series"]] == [
            1000,
            2000,
            3000,
            4000,
            5000,
        ]

    def test_dashboard_series_buckets_average_measured_latency(
        self, auth_client, test_execution, scenario
    ):
        first_bucket = [(100, 1, 0), (300, 1, 0), (-5, 1, 0)] + [(None, 1, 0)] * 95
        _latency_calls(
            test_execution,
            scenario,
            first_bucket + [(None, 1, 50), (0, 1, 99), (600, 1, 99)],
        )
        dashboard = self._dashboard(auth_client, test_execution)
        assert dashboard["series_mode"] == "time_buckets"
        assert [row["calls"] for row in dashboard["series"]] == [98, 1, 2]
        assert [row["latency_ms"] for row in dashboard["series"]] == [200, None, 300]
        assert [row["duration_ms"] for row in dashboard["series"]] == [
            1000,
            1000,
            1000,
        ]

    def test_dashboard_schema_declares_latency_fields(self):
        from simulate.serializers.run_dashboard_v3 import (
            RunDashboardSeriesSerializer,
            RunDashboardV3Serializer,
        )

        series_fields = RunDashboardSeriesSerializer().fields
        dashboard_fields = RunDashboardV3Serializer().fields
        assert {"latency_ms", "duration_ms"} <= series_fields.keys()
        assert {"agent_latency_percentiles", "latency_percentiles"} <= (
            dashboard_fields.keys()
        )

        swagger_path = (
            Path(__file__).resolve().parents[3]
            / "api_contracts"
            / "openapi"
            / "swagger.json"
        )
        definitions = json.loads(swagger_path.read_text())["definitions"]
        series_properties = definitions["RunDashboardSeries"]["properties"]
        dashboard_properties = definitions["RunDashboardV3"]["properties"]
        assert {"latency_ms", "duration_ms"} <= series_properties.keys()
        assert {"agent_latency_percentiles", "latency_percentiles"} <= (
            dashboard_properties.keys()
        )

    def test_dashboard_shows_provider_verdicts_only_when_reported(
        self, auth_client, test_execution, analytics_call_executions
    ):
        url = f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        charts = {
            row["key"] for row in auth_client.get(url).json()["dashboard"]["breakdowns"]
        }
        assert charts == {"goal_outcome", "disconnection"}

        call = analytics_call_executions[0]
        call.call_metadata = {"harness_outcome_status": "passed"}
        call.analysis_data = {"call_successful": False, "user_sentiment": "negative"}
        call.save()
        response = auth_client.get(url)
        assert response.status_code == 200
        charts = {row["key"]: row for row in response.json()["dashboard"]["breakdowns"]}
        # The provider's verdict is shown beside ours and never replaces it.
        assert charts["goal_outcome"]["headline"]["count"] == 1
        provider = {
            s["label"]: s["count"] for s in charts["provider_success"]["segments"]
        }
        assert provider == {"false": 1, "Not reported": 3}
        sentiment = {s["label"]: s["count"] for s in charts["sentiment"]["segments"]}
        assert sentiment == {"negative": 1, "Not reported": 3}

    def test_dashboard_histograms_use_measured_values_and_exact_threshold(
        self, auth_client, test_execution, analytics_call_executions
    ):
        for call, score, latency in zip(
            analytics_call_executions,
            [0, 4, 10, "missing"],
            [1499, 1500, 1575, None],
            strict=True,
        ):
            call.conversation_metrics_data = {"csat_score": score}
            call.avg_agent_latency_ms = latency
            call.save(
                update_fields=["conversation_metrics_data", "avg_agent_latency_ms"]
            )
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
        assert response.status_code == 200
        dashboard = response.json()["dashboard"]
        assert dashboard["csat"]["measured"] == 3
        assert len(dashboard["csat"]["bins"]) == 11
        assert sum(row["count"] for row in dashboard["csat"]["bins"]) == 3
        assert dashboard["agent_response_time"]["at_or_above_target"] == 2
        assert dashboard["agent_response_time"]["measured"] == 3
        assert dashboard["agent_response_time"]["at_or_above_target_percent"] == 66.67
        assert dashboard["csat"]["agreement"]["percent"] is None

    def test_export_escapes_spreadsheet_formulas(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {
            "harness_outcome_status": "passed",
            "goal": "=SUM(1,1)",
        }
        call.save(update_fields=["call_metadata"])

        response = auth_client.post(
            f"/simulate/v3/test-executions/{test_execution.id}/export/",
            {"filters": {"status": ["passed"]}},
            format="json",
        )

        rows = list(
            csv.DictReader(io.StringIO(b"".join(response.streaming_content).decode()))
        )
        assert rows[0]["goal"] == "'=SUM(1,1)"

    def test_failure_breakdown_counts_each_failed_call_once(
        self, auth_client, test_execution, analytics_call_executions
    ):
        failed = analytics_call_executions[0]
        failed.call_metadata = {"harness_outcome_status": "failed"}
        failed.error_message = "An evaluator failed"
        failed.save(update_fields=["call_metadata", "error_message"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        # An evaluation failure and an ordinary transport failure, both gradable.
        assert body["summary"]["outcomes"]["failed"] == 1
        assert body["summary"]["outcomes"]["error"] == 1
        assert sum(item["failures"] for item in body["failure_breakdown"]) == 2

    def test_v3_endpoints_reject_other_workspace(
        self, auth_client, organization, user, agent_definition, simulator_agent
    ):
        _, hidden_execution = _make_other_workspace_test_execution(
            organization, user, agent_definition, simulator_agent
        )
        for suffix in ("calls/", "analytics/"):
            response = auth_client.get(
                f"/simulate/v3/test-executions/{hidden_execution.id}/{suffix}"
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_eval_added_after_completion_appears_on_next_load(
        self,
        auth_client,
        test_execution,
        run_test,
        score_template,
        eval_summary_te1_calls,
    ):
        """Configs added after a run completes must not wait on the cache."""
        url = f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        warm = auth_client.get(url)
        assert warm.status_code == status.HTTP_200_OK

        new_config = SimulateEvalConfig.objects.create(
            name="Bonus Score", eval_template=score_template, run_test=run_test
        )
        call = eval_summary_te1_calls[0]
        call.eval_outputs = {
            **call.eval_outputs,
            str(new_config.id): {
                "name": "Bonus Score",
                "output": 0.75,
                "output_type": "score",
            },
        }
        call.save(update_fields=["eval_outputs"])

        response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert str(new_config.id) in {
            column["id"] for column in body["evaluation_columns"]
        }
        row = next(item for item in body["results"] if item["id"] == str(call.id))
        evaluations = {item["id"]: item for item in row["evaluations"]}
        assert evaluations[str(new_config.id)]["score"] == 0.75

    def test_catalog_lists_configs_added_or_renamed_after_a_warm_load(
        self,
        test_execution,
        run_test,
        score_template,
        pass_fail_eval_config,
        score_eval_config,
    ):
        """The CSV header and run analytics read the catalog alone, so a
        config added or renamed after the run completed must show there,
        newest first, before any call has an output for it."""
        from simulate.services.run_results_v3 import build_evaluation_catalog

        now = timezone.now()
        SimulateEvalConfig.objects.filter(pk=pass_fail_eval_config.pk).update(
            created_at=now - timedelta(minutes=2)
        )
        SimulateEvalConfig.objects.filter(pk=score_eval_config.pk).update(
            created_at=now - timedelta(minutes=1)
        )
        warm, _ = build_evaluation_catalog(test_execution)
        assert warm == [
            {
                "id": str(score_eval_config.id),
                "name": "Accuracy Score",
                "kind": "evaluation",
            },
            {
                "id": str(pass_fail_eval_config.id),
                "name": "Quality Gate",
                "kind": "evaluation",
            },
        ]

        new_config = SimulateEvalConfig.objects.create(
            name="Bonus Score", eval_template=score_template, run_test=run_test
        )
        pass_fail_eval_config.name = "Quality Gate v2"
        pass_fail_eval_config.save(update_fields=["name"])

        columns, live_eval_ids = build_evaluation_catalog(test_execution)

        assert columns == [
            {"id": str(new_config.id), "name": "Bonus Score", "kind": "evaluation"},
            {
                "id": str(score_eval_config.id),
                "name": "Accuracy Score",
                "kind": "evaluation",
            },
            {
                "id": str(pass_fail_eval_config.id),
                "name": "Quality Gate v2",
                "kind": "evaluation",
            },
        ]
        assert live_eval_ids == {
            str(new_config.id),
            str(score_eval_config.id),
            str(pass_fail_eval_config.id),
        }

    def test_eval_removed_after_completion_disappears_on_next_load(
        self,
        auth_client,
        test_execution,
        pass_fail_eval_config,
        eval_summary_te1_calls,
    ):
        url = f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        warm = auth_client.get(url)
        assert str(pass_fail_eval_config.id) in {
            column["id"] for column in warm.json()["evaluation_columns"]
        }

        pass_fail_eval_config.deleted = True
        pass_fail_eval_config.save(update_fields=["deleted"])

        response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert str(pass_fail_eval_config.id) not in {
            column["id"] for column in response.json()["evaluation_columns"]
        }

    def test_harness_columns_remain_cached_after_completion(
        self, auth_client, test_execution, analytics_call_executions
    ):
        call = analytics_call_executions[-1]
        call.eval_outputs = {
            "policy-check": {
                "source": "harness",
                "name": "Policy check",
                "output": "Passed",
                "output_type": "Pass/Fail",
            }
        }
        call.save(update_fields=["eval_outputs"])

        url = f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        warm = auth_client.get(url)
        assert warm.status_code == status.HTTP_200_OK
        assert "policy-check" in {
            column["id"] for column in warm.json()["evaluation_columns"]
        }

        call.eval_outputs = {}
        call.save(update_fields=["eval_outputs"])

        response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        # Served from the harness-columns cache: the column survives even
        # though the call no longer carries that output.
        assert "policy-check" in {
            column["id"] for column in response.json()["evaluation_columns"]
        }

    def test_harness_scored_config_deleted_after_warm_load_keeps_its_column(
        self, test_execution, analytics_call_executions, score_eval_config
    ):
        # The catalog alone decides columns for other pages and the CSV
        # header, so check it directly: page rows would mask a gap here.
        from simulate.services.run_results_v3 import build_evaluation_catalog

        config_id = str(score_eval_config.id)
        call = analytics_call_executions[0]
        call.eval_outputs = {
            config_id: {
                "source": "harness",
                "name": "Accuracy Score",
                "output": 0.7,
                "output_type": "score",
            }
        }
        call.save(update_fields=["eval_outputs"])

        warm, _ = build_evaluation_catalog(test_execution)
        assert config_id in {column["id"] for column in warm}

        score_eval_config.deleted = True
        score_eval_config.save(update_fields=["deleted"])

        columns, live_eval_ids = build_evaluation_catalog(test_execution)
        # Same as an uncached scan: the config is gone, but the harness's own
        # result is still listed as a harness column.
        assert config_id in {column["id"] for column in columns}
        assert config_id not in live_eval_ids

    def test_harness_output_for_live_config_id_is_deduped_with_name_precedence(
        self, test_execution, analytics_call_executions, score_eval_config
    ):
        """A harness output keyed by a still-live config id must not create a
        second column, the configured name must win over the harness name,
        and among harness-only ids the name on the oldest call must win,
        however recently another call was saved."""
        from simulate.services.run_results_v3 import build_evaluation_catalog

        config_id = str(score_eval_config.id)
        calls = analytics_call_executions
        calls[0].eval_outputs = {
            config_id: {
                "source": "harness",
                "name": "Harness Name Should Lose",
                "output": 0.7,
                "output_type": "score",
            },
            "policy-check": {
                "source": "harness",
                "name": "Name A",
                "output": "Passed",
                "output_type": "Pass/Fail",
            },
        }
        calls[0].save(update_fields=["eval_outputs"])
        calls[1].eval_outputs = {
            "policy-check": {
                "source": "harness",
                "name": "Name B",
                "output": "Failed",
                "output_type": "Pass/Fail",
            }
        }
        calls[1].save(update_fields=["eval_outputs"])
        CallExecution.objects.filter(pk=calls[1].pk).update(
            created_at=calls[0].created_at - timedelta(minutes=1),
            updated_at=calls[0].updated_at - timedelta(minutes=1),
        )

        columns, live_eval_ids = build_evaluation_catalog(test_execution)

        assert columns == [
            {"id": config_id, "name": "Accuracy Score", "kind": "evaluation"},
            {"id": "policy-check", "name": "Name B", "kind": "evaluation"},
        ]
        assert [column["id"] for column in columns].count(config_id) == 1
        assert live_eval_ids == {config_id}

    @pytest.mark.parametrize(
        "in_flight_status",
        [
            TestExecution.ExecutionStatus.RUNNING,
            TestExecution.ExecutionStatus.EVALUATING,
        ],
    )
    def test_rerun_computes_fresh_harness_columns_and_rotates_the_cache_key(
        self, test_execution, analytics_call_executions, in_flight_status
    ):
        """A rerun must not surface the previous attempt's harness columns:
        the scan must be fresh while the run is running or evaluating (an
        evaluating rerun still carries the previous attempt's completed_at),
        and the completed-run cache key must rotate so a new attempt is
        never masked by the old one."""
        from simulate.services.run_results_v3 import build_evaluation_catalog

        call = analytics_call_executions[0]
        call.eval_outputs = {
            "attempt-a": {
                "source": "harness",
                "name": "Attempt A",
                "output": "Passed",
                "output_type": "Pass/Fail",
            }
        }
        call.save(update_fields=["eval_outputs"])
        # A whole second, so the bump below stays inside it: a key that kept
        # only whole seconds would then fail to rotate.
        original_completed_at = (test_execution.completed_at or timezone.now()).replace(
            microsecond=0
        )
        test_execution.completed_at = original_completed_at
        test_execution.save(update_fields=["completed_at"])

        warm, _ = build_evaluation_catalog(test_execution)
        assert {column["id"] for column in warm} == {"attempt-a"}

        test_execution.status = in_flight_status
        test_execution.save(update_fields=["status"])
        call.eval_outputs = {
            "attempt-b": {
                "source": "harness",
                "name": "Attempt B",
                "output": "Passed",
                "output_type": "Pass/Fail",
            }
        }
        call.save(update_fields=["eval_outputs"])

        while_in_flight, _ = build_evaluation_catalog(test_execution)
        assert {column["id"] for column in while_in_flight} == {"attempt-b"}

        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.completed_at = original_completed_at + timedelta(
            milliseconds=300
        )
        test_execution.save(update_fields=["status", "completed_at"])

        rerun_catalog, _ = build_evaluation_catalog(test_execution)
        assert {column["id"] for column in rerun_catalog} == {"attempt-b"}

    def test_a_value_under_the_harness_key_that_is_not_a_list_is_rescanned(
        self, test_execution, analytics_call_executions
    ):
        """Whatever else sits under the harness-columns key, the table gets
        the columns a fresh scan finds rather than an error."""
        from django.core.cache import cache

        from simulate.services.run_results_v3 import build_evaluation_catalog

        call = analytics_call_executions[0]
        call.eval_outputs = {
            "attempt-a": {
                "source": "harness",
                "name": "Attempt A",
                "output": "Passed",
                "output_type": "Pass/Fail",
            }
        }
        call.save(update_fields=["eval_outputs"])
        test_execution.status = TestExecution.ExecutionStatus.COMPLETED
        test_execution.completed_at = timezone.now()
        test_execution.save(update_fields=["status", "completed_at"])
        cache.set(
            "simulate:v3:harness-eval-columns:v3:"
            f"{test_execution.id}:{test_execution.completed_at.timestamp()}",
            ([], []),
        )

        columns, _ = build_evaluation_catalog(test_execution)

        assert "attempt-a" in {column["id"] for column in columns}

    def test_a_sub_goal_check_keeps_its_kind_on_a_cached_load(
        self, test_execution, analytics_call_executions
    ):
        """A harness column named after one of the call's receipt sub-goals is
        a sub-goal column, on the first load and on the cached one."""
        from simulate.services.run_results_v3 import build_evaluation_catalog

        call = analytics_call_executions[0]
        call.call_metadata = {
            "hosted_harness_receipt": {
                "sub_goals": [{"name": "identity_verified", "held": True}]
            }
        }
        call.eval_outputs = {
            "sub-goal-check": {
                "source": "harness",
                "name": "identity_verified",
                "output": "Passed",
                "output_type": "Pass/Fail",
            },
            "policy-check": {
                "source": "harness",
                "name": "Policy check",
                "output": "Passed",
                "output_type": "Pass/Fail",
            },
        }
        call.save(update_fields=["call_metadata", "eval_outputs"])
        expected = [
            {"id": "policy-check", "name": "Policy check", "kind": "evaluation"},
            {"id": "sub-goal-check", "name": "identity_verified", "kind": "sub_goal"},
        ]

        first, _ = build_evaluation_catalog(test_execution)
        cached, _ = build_evaluation_catalog(test_execution)

        assert first == expected
        assert cached == expected

    @staticmethod
    def _harness_job(organization, workspace, **fields):
        return HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            idempotency_key=uuid.uuid4().hex,
            request_digest=uuid.uuid4().hex,
            schema_version="1.6",
            seed=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            scenario_count=1,
            payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
            **fields,
        )

    def _link_call_to_scenario(self, layout, job, call, **scenario_fields):
        if layout == "trial":
            authored = HostedHarnessScenario.no_workspace_objects.create(
                job=job, scenario_key="pin-reset", **scenario_fields
            )
            HostedHarnessExecution.no_workspace_objects.create(
                job=job,
                source_scenario=authored,
                execution_key="pin-reset:1",
                trial_index=1,
                call_execution=call,
            )
            return authored
        return HostedHarnessScenario.no_workspace_objects.create(
            job=job, scenario_key="pin-reset", call_execution=call, **scenario_fields
        )

    def _call_row(self, auth_client, test_execution, call):
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )
        assert response.status_code == status.HTTP_200_OK
        return next(
            row for row in response.json()["results"] if row["id"] == str(call.id)
        )

    @pytest.mark.parametrize("layout", ["trial", "registration"])
    def test_calls_without_receipt_sub_goals_show_the_authored_scenarios_sub_goals(
        self,
        layout,
        auth_client,
        organization,
        workspace,
        test_execution,
        analytics_call_executions,
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {"harness_scenario_key": "pin-reset"}
        call.save(update_fields=["call_metadata"])
        self._link_call_to_scenario(
            layout,
            self._harness_job(organization, workspace),
            call,
            sub_goals=["pin_verified", {"name": "exact_greeting"}],
        )

        row = self._call_row(auth_client, test_execution, call)

        assert row["sub_goals"] == ["pin_verified", "exact_greeting"]
        assert row["sub_goal_results"] == [
            {
                "name": "pin_verified",
                "passed": None,
                "verdict": "skipped",
                "subject_kind": "task",
                "display_name": "pin_verified",
            },
            {
                "name": "exact_greeting",
                "passed": None,
                "verdict": "skipped",
                "subject_kind": "task",
                "display_name": "exact_greeting",
            },
        ]

    def test_receipt_sub_goals_take_priority_over_the_authored_scenarios(
        self,
        auth_client,
        organization,
        workspace,
        test_execution,
        analytics_call_executions,
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {
            "hosted_harness_receipt": {
                "sub_goals": [{"name": "identity_verified", "held": True}]
            }
        }
        call.save(update_fields=["call_metadata"])
        self._link_call_to_scenario(
            "trial",
            self._harness_job(organization, workspace),
            call,
            sub_goals=["pin_verified"],
        )

        row = self._call_row(auth_client, test_execution, call)

        assert row["sub_goals"] == ["identity_verified"]
        assert row["sub_goal_results"] == [
            {
                "name": "identity_verified",
                "passed": True,
                "verdict": "passed",
                "subject_kind": "task",
                "display_name": "identity_verified",
            }
        ]

    @pytest.mark.parametrize("layout", ["trial", "registration"])
    def test_authored_sub_goals_filter_and_facet_like_the_rows_show_them(
        self,
        layout,
        auth_client,
        organization,
        workspace,
        test_execution,
        analytics_call_executions,
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {"harness_scenario_key": "pin-reset"}
        call.save(update_fields=["call_metadata"])
        self._link_call_to_scenario(
            layout,
            self._harness_job(organization, workspace),
            call,
            sub_goals=["pin_verified", {"name": "exact_greeting"}],
        )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"filters": json.dumps({"sub_goal": ["pin_verified"]})},
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert [row["id"] for row in body["results"]] == [str(call.id)]
        assert body["count"] == 1
        assert body["facets"]["sub_goal"] == [
            {"value": "exact_greeting", "count": 1},
            {"value": "pin_verified", "count": 1},
        ]

    @pytest.mark.parametrize("layout", ["trial", "registration"])
    def test_a_pruned_scenarios_sub_goals_show_where_they_are_counted(
        self,
        layout,
        auth_client,
        organization,
        workspace,
        test_execution,
        analytics_call_executions,
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {"harness_scenario_key": "pin-reset"}
        call.save(update_fields=["call_metadata"])
        authored = self._link_call_to_scenario(
            layout,
            self._harness_job(organization, workspace),
            call,
            sub_goals=["pin_verified"],
        )
        authored.deleted = True
        authored.save(update_fields=["deleted"])

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/"
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        row = next(row for row in body["results"] if row["id"] == str(call.id))
        assert row["sub_goals"] == ["pin_verified"]
        assert row["sub_goal_results"] == [
            {
                "name": "pin_verified",
                "passed": None,
                "verdict": "skipped",
                "subject_kind": "task",
                "display_name": "pin_verified",
            }
        ]
        assert body["facets"]["sub_goal"] == [{"value": "pin_verified", "count": 1}]

    def test_receipt_sub_goals_keep_the_authored_ones_out_of_filters_and_facets(
        self,
        auth_client,
        organization,
        workspace,
        test_execution,
        analytics_call_executions,
    ):
        call = analytics_call_executions[0]
        call.call_metadata = {
            "hosted_harness_receipt": {
                "sub_goals": [{"name": "identity_verified", "held": True}]
            }
        }
        call.save(update_fields=["call_metadata"])
        self._link_call_to_scenario(
            "trial",
            self._harness_job(organization, workspace),
            call,
            sub_goals=["pin_verified"],
        )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/calls/",
            {"filters": json.dumps({"sub_goal": ["pin_verified"]})},
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["results"] == []
        assert body["facets"]["sub_goal"] == [
            {"value": "identity_verified", "count": 1}
        ]

    @pytest.mark.parametrize("layout", ["trial", "registration"])
    def test_calls_read_situation_and_outcome_from_the_authored_scenarios_row(
        self,
        layout,
        auth_client,
        organization,
        workspace,
        dataset_for_scenario,
        test_execution,
        analytics_call_executions,
    ):
        situation = Column.objects.get(dataset=dataset_for_scenario, name="situation")
        outcome = Column.objects.create(
            dataset=dataset_for_scenario,
            name="outcome",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        scenario_row = Row.objects.create(dataset=dataset_for_scenario, order=1)
        Cell.objects.create(
            dataset=dataset_for_scenario,
            column=situation,
            row=scenario_row,
            value="Caller forgot their guest PIN.",
        )
        Cell.objects.create(
            dataset=dataset_for_scenario,
            column=outcome,
            row=scenario_row,
            value="The agent resets the PIN after verifying identity.",
        )
        call = analytics_call_executions[0]
        self._link_call_to_scenario(
            layout,
            self._harness_job(organization, workspace),
            call,
            dataset_row=scenario_row,
        )

        row = self._call_row(auth_client, test_execution, call)

        assert row["scenario_details"] == "Caller forgot their guest PIN."
        assert (
            row["ideal_outcome"] == "The agent resets the PIN after verifying identity."
        )


# ============================================================================
# RunTestAnalyticsView
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestRunTestAnalyticsView:
    """GET /simulate/run-tests/<uuid>/analytics/"""

    URL_TEMPLATE = "/simulate/run-tests/{}/analytics/"

    def test_run_test_analytics_aggregates_across_executions(
        self,
        auth_client,
        run_test,
        test_execution,
        test_execution_2,
        analytics_call_executions,
        run_test_second_execution_calls,
    ):
        response = auth_client.get(self.URL_TEMPLATE.format(run_test.id))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()

        assert set(body["run_test_info"].keys()) == {
            "id",
            "name",
            "description",
            "total_test_executions",
            "total_calls",
        }
        info = body["run_test_info"]
        assert info["id"] == str(run_test.id)
        assert info["name"] == run_test.name
        assert info["total_test_executions"] == 2
        # 4 + 2 seeded calls across the two executions
        assert info["total_calls"] == 6

        assert len(body["fail_rate_trends"]) == 2
        assert len(body["evaluation_score_trends"]) == 2
        assert len(body["performance_comparison"]) == 2

        # Find each execution row (order is by created_at ascending)
        rows_by_te = {
            row["test_execution_id"]: row for row in body["performance_comparison"]
        }
        te1_row = rows_by_te[str(test_execution.id)]
        te2_row = rows_by_te[str(test_execution_2.id)]

        # te1: 4 calls total, 1 failed -> fail_rate 25.0
        assert te1_row["total_calls"] == 4
        assert te1_row["failed_calls"] == 1
        assert te1_row["fail_rate"] == 25.0

        # te2: 2 completed, none failed
        assert te2_row["total_calls"] == 2
        assert te2_row["failed_calls"] == 0
        assert te2_row["fail_rate"] == 0.0

        # summary_stats present with computed aggregates
        summary = body["summary_stats"]
        assert summary["total_executions"] == 2
        assert summary["worst_success_rate"] <= summary["best_success_rate"]
        assert summary["avg_fail_rate"] == pytest.approx((25.0 + 0.0) / 2, abs=0.1)

    def test_run_test_analytics_other_workspace_returns_404(
        self, auth_client, organization, user, agent_definition, simulator_agent
    ):
        hidden_run_test, _ = _make_other_workspace_test_execution(
            organization, user, agent_definition, simulator_agent
        )
        response = auth_client.get(self.URL_TEMPLATE.format(hidden_run_test.id))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_run_test_analytics_unknown_uuid_returns_404(self, auth_client):
        response = auth_client.get(self.URL_TEMPLATE.format(uuid.uuid4()))
        assert response.status_code == status.HTTP_404_NOT_FOUND


# ============================================================================
# TestExecutionOptimiserAnalysisView
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionOptimiserAnalysisView:
    """GET /simulate/test-executions/<uuid>/optimiser-analysis/"""

    URL_TEMPLATE = "/simulate/test-executions/{}/optimiser-analysis/"

    def test_optimiser_analysis_returns_stored_run_result(
        self, auth_client, test_execution
    ):
        optimiser = AgentOptimiser.objects.create(
            name="Analytics optimiser",
            description="opt",
            configuration={"type": "simulation_analysis"},
        )
        test_execution.agent_optimiser = optimiser
        test_execution.save(update_fields=["agent_optimiser"])

        run = AgentOptimiserRun.objects.create(
            agent_optimiser=optimiser,
            input_data={"seed": "input"},
            result={"insights": ["latency high"], "score": 42},
            status=AgentOptimiserRun.OptimiserStatus.COMPLETED,
        )

        response = auth_client.get(self.URL_TEMPLATE.format(test_execution.id))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True

        result = body["result"]
        assert result["response"] == {
            "insights": ["latency high"],
            "score": 42,
        }
        assert result["status"] == AgentOptimiserRun.OptimiserStatus.COMPLETED
        assert result["last_updated"] is not None
        # last_updated is the run.updated_at isoformat
        run.refresh_from_db()
        assert result["last_updated"].startswith(run.updated_at.isoformat()[:19])

    def test_optimiser_analysis_other_workspace_returns_404(
        self, auth_client, organization, user, agent_definition, simulator_agent
    ):
        _, hidden_te = _make_other_workspace_test_execution(
            organization, user, agent_definition, simulator_agent
        )
        response = auth_client.get(self.URL_TEMPLATE.format(hidden_te.id))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json().get("status") is False

    def test_optimiser_analysis_unknown_uuid_returns_404(self, auth_client):
        response = auth_client.get(self.URL_TEMPLATE.format(uuid.uuid4()))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json().get("status") is False


# ============================================================================
# RunTestEvalSummaryView
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestRunTestEvalSummaryView:
    """GET /simulate/run-tests/<uuid>/eval-summary/"""

    URL_TEMPLATE = "/simulate/run-tests/{}/eval-summary/"

    def test_eval_summary_populated_returns_per_template_summary(
        self,
        auth_client,
        run_test,
        eval_summary_te1_calls,
    ):
        response = auth_client.get(self.URL_TEMPLATE.format(run_test.id))
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True

        result = body["result"]
        assert isinstance(result, list)
        # 2 eval templates seeded (pass_fail + score)
        assert len(result) == 2

        templates_by_type = {t["output_type"]: t for t in result}
        assert set(templates_by_type.keys()) == {"Pass/Fail", "score"}

        # 3 completed calls, 2 Passed + 1 Failed -> pass_rate 66.67
        pf = templates_by_type["Pass/Fail"]
        assert pf["name"] == "Quality Gate"
        assert pf["total_pass_rate"] == pytest.approx(66.67, abs=0.01)
        pf_config = pf["result"][0]
        assert pf_config["total_cells"] == 3
        assert pf_config["output"]["pass_count"] == 2
        assert pf_config["output"]["fail_count"] == 1

        # score: 0.8 + 0.6 + 0.4 scaled x100 -> avg 60.0
        score = templates_by_type["score"]
        assert score["name"] == "Accuracy Score"
        assert score["total_avg"] == pytest.approx(60.0, abs=0.01)
        score_config = score["result"][0]
        assert score_config["total_cells"] == 3
        assert score_config["avg_score"] == pytest.approx(60.0, abs=0.01)

    def test_eval_summary_execution_id_scopes_to_single_execution(
        self,
        auth_client,
        run_test,
        test_execution,
        test_execution_2,
        eval_summary_te1_calls,
        eval_summary_te2_calls,
    ):
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.get(url, {"execution_id": str(test_execution_2.id)})
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]

        templates_by_type = {t["output_type"]: t for t in result}
        # te2 has 2 calls, both Passed -> 100
        assert templates_by_type["Pass/Fail"]["total_pass_rate"] == pytest.approx(
            100.0, abs=0.01
        )
        # te2 scores 1.0 + 0.9 -> avg 95.0
        assert templates_by_type["score"]["total_avg"] == pytest.approx(95.0, abs=0.01)

    def test_eval_summary_no_eval_configs_returns_empty_list(
        self, auth_client, run_test
    ):
        """RunTest with no eval configs short-circuits to []."""
        response = auth_client.get(self.URL_TEMPLATE.format(run_test.id))
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": True, "result": []}

    def test_eval_summary_other_workspace_returns_404(
        self, auth_client, organization, user, agent_definition, simulator_agent
    ):
        hidden_run_test, _ = _make_other_workspace_test_execution(
            organization, user, agent_definition, simulator_agent
        )
        response = auth_client.get(self.URL_TEMPLATE.format(hidden_run_test.id))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_eval_summary_unknown_uuid_returns_404(self, auth_client):
        response = auth_client.get(self.URL_TEMPLATE.format(uuid.uuid4()))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_eval_summary_soft_deleted_run_test_returns_404(
        self, auth_client, run_test, eval_summary_te1_calls
    ):
        RunTest.no_workspace_objects.filter(id=run_test.id).update(deleted=True)
        response = auth_client.get(self.URL_TEMPLATE.format(run_test.id))
        assert response.status_code == status.HTTP_404_NOT_FOUND


# ============================================================================
# RunTestEvalSummaryComparisonView
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestRunTestEvalSummaryComparisonView:
    """GET /simulate/run-tests/<uuid>/eval-summary-comparison/"""

    URL_TEMPLATE = "/simulate/run-tests/{}/eval-summary-comparison/"

    def test_comparison_returns_per_execution_summaries(
        self,
        auth_client,
        run_test,
        test_execution,
        test_execution_2,
        eval_summary_te1_calls,
        eval_summary_te2_calls,
    ):
        url = self.URL_TEMPLATE.format(run_test.id)
        exec_ids = [str(test_execution.id), str(test_execution_2.id)]
        response = auth_client.get(url, {"execution_ids": json.dumps(exec_ids)})
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["status"] is True

        comparison = body["result"]
        assert set(comparison.keys()) == set(exec_ids)

        te1_summary = {t["output_type"]: t for t in comparison[str(test_execution.id)]}
        te2_summary = {
            t["output_type"]: t for t in comparison[str(test_execution_2.id)]
        }

        # te1 pass_rate: 2/3 -> 66.67, te2 pass_rate: 2/2 -> 100
        assert te1_summary["Pass/Fail"]["total_pass_rate"] == pytest.approx(
            66.67, abs=0.01
        )
        assert te2_summary["Pass/Fail"]["total_pass_rate"] == pytest.approx(
            100.0, abs=0.01
        )

        # te1 avg score: (0.8+0.6+0.4)/3*100 = 60, te2: (1.0+0.9)/2*100 = 95
        assert te1_summary["score"]["total_avg"] == pytest.approx(60.0, abs=0.01)
        assert te2_summary["score"]["total_avg"] == pytest.approx(95.0, abs=0.01)

        # Delta must be real (comparison endpoint would be pointless otherwise)
        assert (
            te2_summary["Pass/Fail"]["total_pass_rate"]
            > te1_summary["Pass/Fail"]["total_pass_rate"]
        )
        assert te2_summary["score"]["total_avg"] > te1_summary["score"]["total_avg"]

    def test_comparison_no_eval_configs_returns_empty_dict(
        self, auth_client, run_test, test_execution
    ):
        """RunTest without eval configs returns {} regardless of execution_ids."""
        url = self.URL_TEMPLATE.format(run_test.id)
        response = auth_client.get(
            url, {"execution_ids": json.dumps([str(test_execution.id)])}
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"status": True, "result": {}}

    def test_comparison_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
        simulator_agent,
        test_execution,
    ):
        hidden_run_test, _ = _make_other_workspace_test_execution(
            organization, user, agent_definition, simulator_agent
        )
        url = self.URL_TEMPLATE.format(hidden_run_test.id)
        response = auth_client.get(
            url, {"execution_ids": json.dumps([str(test_execution.id)])}
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_comparison_unknown_uuid_returns_404(self, auth_client, test_execution):
        url = self.URL_TEMPLATE.format(uuid.uuid4())
        response = auth_client.get(
            url, {"execution_ids": json.dumps([str(test_execution.id)])}
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND


# ============================================================================
# Eval summary payload contract
# ============================================================================

EVAL_SUMMARY_PAYLOADS = Path(__file__).with_name("eval_summary_payloads.json")
SUMMARY_EXECUTION_ID = uuid.UUID(int=31)


@pytest.fixture
def eval_summary_payload_run(db, organization, run_test, agent_definition, scenario):
    """One run with a binding of each family, two of them named null and blank.

    Every id that reaches a response is fixed, so the payloads are stable.
    """
    version = agent_definition.create_version(
        description="Payload version",
        commit_message="Payload version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    execution = TestExecution.objects.create(
        id=SUMMARY_EXECUTION_ID,
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        agent_definition=agent_definition,
    )
    templates = {
        "gate": EvalTemplate.objects.create(
            id=uuid.UUID(int=11),
            name="Payload gate",
            organization=organization,
            config={"output": "Pass/Fail"},
            output_type_normalized="pass_fail",
        ),
        "score": EvalTemplate.objects.create(
            id=uuid.UUID(int=12),
            name="Payload score",
            organization=organization,
            config={"output": "score"},
            output_type_normalized="percentage",
        ),
        "choice": EvalTemplate.objects.create(
            id=uuid.UUID(int=13),
            name="Payload choice",
            organization=organization,
            config={"output": "choices"},
        ),
    }
    bindings = [
        (21, None, "gate"),
        (22, "", "gate"),
        (23, "Score", "score"),
        (24, "Mood", "choice"),
    ]
    ids = {}
    for number, name, template in bindings:
        config = SimulateEvalConfig.objects.create(
            id=uuid.UUID(int=number),
            name=name,
            eval_template=templates[template],
            run_test=run_test,
        )
        ids[number] = str(config.id)

    def cell(output, output_type, status="completed"):
        return {"status": status, "output": output, "output_type": output_type}

    for outputs in (
        {
            ids[21]: cell("Passed", "Pass/Fail"),
            ids[22]: cell("Passed", "Pass/Fail"),
            ids[23]: cell(0.8, "score"),
            ids[24]: cell("warm", "choices"),
        },
        {
            ids[21]: cell("Failed", "Pass/Fail"),
            ids[22]: cell("Not applicable", "Pass/Fail"),
            ids[23]: cell(0.2, "score", status="skipped"),
            ids[24]: cell("cold", "choices", status="skipped"),
        },
    ):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            agent_version=version,
            status="completed",
            eval_outputs=outputs,
        )
    return execution, version


def _canonical_summary(templates):
    """Templates and their bindings in id order; the views list them by age."""
    return sorted(
        (
            {**template, "result": sorted(template["result"], key=lambda b: b["id"])}
            for template in templates
        ),
        key=lambda template: template["id"],
    )


def _assert_serializer_keeps_every_key(serializer_class, body):
    serializer = serializer_class(data=body)
    assert serializer.is_valid(), serializer.errors
    results = body["result"]
    validated = serializer.validated_data["result"]
    if isinstance(results, dict):
        pairs = [(results[key], validated[key]) for key in results]
    else:
        pairs = [(results, validated)]
    for sent, kept in pairs:
        for template, kept_template in zip(sent, kept, strict=True):
            assert set(kept_template) == set(template)
            for binding, kept_binding in zip(
                template["result"], kept_template["result"], strict=True
            ):
                assert set(kept_binding) == set(binding)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["run_test", "comparison", "agent_version"])
def test_eval_summary_payload_matches_its_serializer(
    auth_client, run_test, agent_definition, eval_summary_payload_run, endpoint
):
    from simulate.serializers.response.run_test_evals import (
        EvalSummaryComparisonResponseSerializer,
        EvalSummaryResponseSerializer,
    )

    execution, version = eval_summary_payload_run
    if endpoint == "run_test":
        response = auth_client.get(
            f"/simulate/run-tests/{run_test.id}/eval-summary/",
            {"execution_id": str(execution.id)},
        )
    elif endpoint == "comparison":
        response = auth_client.get(
            f"/simulate/run-tests/{run_test.id}/eval-summary-comparison/",
            {"execution_ids": json.dumps([str(execution.id)])},
        )
    else:
        response = auth_client.get(
            f"/simulate/agent-definitions/{agent_definition.id}"
            f"/versions/{version.id}/eval-summary/"
        )
    assert response.status_code == status.HTTP_200_OK
    body = response.json()

    serializer_class = (
        EvalSummaryComparisonResponseSerializer
        if endpoint == "comparison"
        else EvalSummaryResponseSerializer
    )
    _assert_serializer_keeps_every_key(serializer_class, body)

    if endpoint == "comparison":
        body["result"] = {
            key: _canonical_summary(value) for key, value in body["result"].items()
        }
    else:
        body["result"] = _canonical_summary(body["result"])
    if output_dir := os.environ.get("EVAL_SUMMARY_PAYLOAD_DIR"):
        (Path(output_dir) / f"{endpoint}.json").write_text(
            json.dumps(body), encoding="utf-8"
        )
    payloads = json.loads(EVAL_SUMMARY_PAYLOADS.read_text(encoding="utf-8"))
    assert body == payloads[endpoint]


@pytest.mark.django_db
def test_the_aggregate_average_leaves_out_results_that_are_neither_a_pass_nor_a_fail(
    test_execution, scenario
):
    from simulate.services.run_results_v3_scoring import live_eval_specs
    from simulate.utils.test_execution import calculate_aggregate_metrics

    for index, value in enumerate(
        ("Passed", "Not applicable", "Inconclusive", "Failed")
    ):
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number=f"+1555000{index:04d}",
            status=CallExecution.CallStatus.COMPLETED,
            eval_outputs={
                "e1": {"name": "Noticed", "output": value, "output_type": "Pass/Fail"}
            },
        )
    metrics = calculate_aggregate_metrics(
        CallExecution.objects.filter(test_execution=test_execution),
        live_evals=live_eval_specs(test_execution.run_test_id),
    )
    assert metrics["avg_noticed"] == 50.0


@pytest.mark.django_db
def test_voice_only_metrics_ignore_chat_calls_in_a_mixed_run(
    auth_client, test_execution, scenario
):
    base = {
        "test_execution": test_execution,
        "scenario": scenario,
        "status": "completed",
    }
    CallExecution.objects.create(
        **base,
        simulation_call_type="voice",
        phone_number="+9300000001",
        bot_wpm=120,
        user_interruption_count=1,
        customer_latency_metrics={"model": 400},
    )
    CallExecution.objects.create(
        **base,
        simulation_call_type="text",
        bot_wpm=150,
        user_interruption_count=3,
        customer_latency_metrics={"model": 900},
    )

    response = auth_client.get(
        f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
    )

    assert response.status_code == status.HTTP_200_OK
    dashboard = response.json()["dashboard"]
    metrics = {metric["key"]: metric for metric in dashboard["metrics"]}
    assert (metrics["wpm"]["value"], metrics["wpm"]["measured"]) == (120.0, 1)
    assert dashboard["interruptions"] == {"total": 1, "measured": 1, "average": 1.0}
    model = next(slo for slo in dashboard["voice_slos"] if slo["key"] == "model")
    assert (model["measured"], model["average"], model["max"]) == (1, 400.0, 400.0)


@pytest.mark.django_db
def test_row_charts_total_the_rows_they_count(
    auth_client, test_execution, scenario, monkeypatch
):
    """A call the shared rows missed (it landed after the read) is in no row chart."""
    from simulate.services import run_dashboard_v3

    # The omitted third call has its own CSAT and turns, so averaging it shows.
    calls = []
    for index, (csat, turns) in enumerate([(9, 2), (None, 5), (3, 11)]):
        calls.append(
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
                simulation_call_type="voice",
                phone_number=f"+940000000{index}",
                conversation_metrics_data={"turn_count": turns, "csat_score": csat},
            )
        )
    omitted_id = calls[2].id
    read_rows = run_dashboard_v3.dashboard_call_rows
    monkeypatch.setattr(
        run_dashboard_v3,
        "dashboard_call_rows",
        lambda **kwargs: [
            row for row in read_rows(**kwargs) if row["id"] != omitted_id
        ],
    )

    response = auth_client.get(
        f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
    )

    assert response.status_code == status.HTTP_200_OK
    dashboard = response.json()["dashboard"]
    for breakdown in dashboard["breakdowns"]:
        assert breakdown["total"] == 2, breakdown["key"]
        assert sum(segment["count"] for segment in breakdown["segments"]) == 2
    assert dashboard["csat"]["total"] == 2
    assert dashboard["agent_response_time"]["total"] == 2
    metrics = {metric["key"]: metric for metric in dashboard["metrics"]}
    assert (metrics["turns"]["value"], metrics["turns"]["measured"]) == (3.5, 2)
    assert (metrics["csat"]["value"], metrics["csat"]["measured"]) == (9.0, 1)
    assert metrics["csat"]["measured"] == sum(
        row["count"] for row in dashboard["csat"]["bins"]
    )


@pytest.mark.django_db
def test_row_averages_are_null_when_no_row_is_read(
    auth_client, test_execution, scenario, monkeypatch
):
    """Calls the shared rows missed never yield an average with nothing measured."""
    from simulate.services import run_dashboard_v3

    CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status="completed",
        simulation_call_type="voice",
        phone_number="+9500000000",
        conversation_metrics_data={"turn_count": 5, "csat_score": 7.5},
    )
    monkeypatch.setattr(run_dashboard_v3, "dashboard_call_rows", lambda **kwargs: [])

    response = auth_client.get(
        f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
    )

    assert response.status_code == status.HTTP_200_OK
    metrics = {
        metric["key"]: metric for metric in response.json()["dashboard"]["metrics"]
    }
    for key in ("csat", "turns"):
        assert (metrics[key]["value"], metrics[key]["measured"]) == (None, 0), key


@pytest.mark.django_db
@pytest.mark.parametrize("calls", [CHART_BUCKETS, CHART_BUCKETS + 1])
def test_series_switches_to_time_buckets_past_the_per_call_limit(
    auth_client, test_execution, scenario, calls
):
    """Up to CHART_BUCKETS calls chart one point each; one more buckets by time."""
    # One call every 100 s spans 99 bucket widths of exactly 100 s; the extra
    # call repeats the first start, so only the first bucket holds two calls.
    rows = [(100 + index, 1, 100 * index) for index in range(CHART_BUCKETS)]
    rows += [(300, 1, 0)] * (calls - CHART_BUCKETS)
    _latency_calls(test_execution, scenario, rows)

    response = auth_client.get(
        f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
    )

    assert response.status_code == status.HTTP_200_OK
    dashboard = response.json()["dashboard"]
    series = dashboard["series"]
    assert dashboard["series_limit"] == CHART_BUCKETS
    assert [row["label"] for row in series] == [
        str(index + 1) for index in range(CHART_BUCKETS)
    ]
    assert [row["duration_ms"] for row in series] == [1000.0] * CHART_BUCKETS
    if calls == CHART_BUCKETS:
        assert dashboard["series_mode"] == "calls"
        assert [row["calls"] for row in series] == [1] * CHART_BUCKETS
        assert [row["latency_ms"] for row in series] == [
            100.0 + index for index in range(CHART_BUCKETS)
        ]
    else:
        assert dashboard["series_mode"] == "time_buckets"
        assert [row["calls"] for row in series] == [2] + [1] * (CHART_BUCKETS - 1)
        assert [row["latency_ms"] for row in series] == [200.0] + [
            100.0 + index for index in range(1, CHART_BUCKETS)
        ]


@pytest.mark.django_db
def test_cold_analytics_get_runs_a_fixed_number_of_queries(
    auth_client, test_execution, analytics_call_executions, django_assert_num_queries
):
    """Pins the cold analytics read's query budget; a new query must update it."""
    cache.clear()
    with django_assert_num_queries(20):
        response = auth_client.get(
            f"/simulate/v3/test-executions/{test_execution.id}/analytics/"
        )
    assert response.status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_missing_transcript_skipped_required_eval_agrees_across_calls_and_analytics(
    auth_client, test_execution, scenario, settings
):
    from simulate.services.run_results_v3 import call_outcome

    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    template = EvalTemplate.objects.create(
        name="Conversation hallucination",
        config={"required_keys": ["conversation"], "output": "Pass/Fail"},
        organization=test_execution.run_test.organization,
        output_type_normalized="pass_fail",
    )
    required = SimulateEvalConfig.objects.create(
        name="Conversation hallucination",
        eval_template=template,
        run_test=test_execution.run_test,
        mapping={"conversation": "transcript"},
        config={"required": True},
    )
    reason = "Call transcript is unavailable, so processing was skipped."
    call = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status="completed",
        duration_seconds=51,
        call_metadata={
            "harness_outcome_status": "passed",
            "processing_skipped": True,
            "processing_skip_reason": reason,
            "eval_started": True,
            "eval_completed": True,
            "csat_status": "skipped",
            "csat_error": "Nothing to score: the call has no transcript or recording.",
        },
        eval_outputs={
            str(required.id): {
                "output": None,
                "reason": reason,
                "output_type": None,
                "name": required.name,
                "status": "skipped",
                "skipped": True,
            }
        },
    )
    test_execution.status = TestExecution.ExecutionStatus.COMPLETED
    test_execution.save(update_fields=["status"])

    assert call_outcome(call, {str(required.id): required}) == "inconclusive"
    assert (
        run_calls_queryset(test_execution).get(pk=call.pk).result_outcome
        == "inconclusive"
    )

    base = f"/simulate/v3/test-executions/{test_execution.id}"
    calls_body = auth_client.get(f"{base}/calls/").json()
    assert calls_body["results"][0]["outcome"] == "inconclusive"
    assert calls_body["results"][0]["evaluations"][0]["status"] == "skipped"
    assert calls_body["summary"]["outcomes"]["passed"] == 0
    assert calls_body["summary"]["outcomes"]["inconclusive"] == 1
    assert calls_body["summary"]["pass_rate"] is None
    assert (
        auth_client.get(
            f"{base}/calls/", {"filters": json.dumps({"status": ["passed"]})}
        ).json()["count"]
        == 0
    )
    assert (
        auth_client.get(
            f"{base}/calls/", {"filters": json.dumps({"status": ["inconclusive"]})}
        ).json()["count"]
        == 1
    )

    analytics = auth_client.get(f"{base}/analytics/").json()
    assert analytics["summary"]["outcomes"]["passed"] == 0
    assert analytics["summary"]["outcomes"]["inconclusive"] == 1
    assert analytics["summary"]["measured"] == 0
    assert analytics["summary"]["pass_rate"] is None
    assert analytics["reliability"]["inconclusive"] == 1
    assert analytics["reliability"]["consistent_pass"] == 0
    assert analytics["reliability"]["not_scored"] == 1
