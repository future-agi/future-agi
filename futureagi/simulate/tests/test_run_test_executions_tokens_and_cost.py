"""Tests for total_tokens and cost fields on GET /simulate/run-tests/{id}/executions/."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from simulate.models import (
    AgentDefinition,
    CallExecution,
    CallExecutionSnapshot,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.selectors.run_cost import run_cost_summary

pytestmark = pytest.mark.django_db


def _make_run_test_fixture(organization, workspace):
    suffix = uuid.uuid4().hex[:8]
    agent = AgentDefinition.objects.create(
        agent_name=f"Runs List Agent {suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Text agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"Runs List Scenario {suffix}",
        description="Scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    run_test = RunTest.objects.create(
        name=f"Runs List Test {suffix}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    env_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        name=f"env-{suffix}",
        run_id=uuid.uuid4(),
        idempotency_key=f"env-{uuid.uuid4().hex}",
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        state=HostedHarnessJob.State.COMPLETED,
        payload={"source": {"kind": "github"}, "metadata": {}},
    )
    return agent, scenario, run_test, env_job


def _make_hosted_run(
    *,
    organization,
    workspace,
    agent,
    scenario,
    run_test,
    env_job,
    fix_cost_usd: Decimal = Decimal("0.0400"),
    fix_eval_cost_usd: Decimal = Decimal("0.0100"),
    max_credits: Decimal | None = Decimal("0.25"),
    call_tokens: list[int | None] = (400, 669, None),
):
    now = timezone.now()
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=len(call_tokens),
        completed_calls=len(call_tokens),
        scenario_ids=[str(scenario.id)],
        started_at=now - timedelta(minutes=2),
        completed_at=now,
    )
    run_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=env_job,
        run_test=run_test,
        test_execution=execution,
        name=f"run-{uuid.uuid4().hex[:6]}",
        run_id=uuid.uuid4(),
        idempotency_key=f"run-{uuid.uuid4().hex}",
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        scenario_count=1,
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=now,
        cost_final_at=now,
        fix_cost_usd=fix_cost_usd,
        fix_eval_cost_usd=fix_eval_cost_usd,
        final_usd=fix_cost_usd + fix_eval_cost_usd,
        max_credits=max_credits,
        credit_unit_migrated=True,
        payload={"source": {"kind": "github"}, "metadata": {}},
    )
    for tokens in call_tokens:
        metrics = {"total_tokens": tokens} if tokens is not None else {}
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            conversation_metrics_data=metrics,
        )
    return execution, run_job


def test_runs_list_returns_total_tokens_and_cost_matching_run_detail(
    auth_client, organization, workspace
):
    agent, scenario, run_test, env_job = _make_run_test_fixture(organization, workspace)
    hosted_exec, run_job = _make_hosted_run(
        organization=organization,
        workspace=workspace,
        agent=agent,
        scenario=scenario,
        run_test=run_test,
        env_job=env_job,
        fix_cost_usd=Decimal("0.0400"),
        fix_eval_cost_usd=Decimal("0.0100"),
        max_credits=Decimal("0.25"),
        call_tokens=[400, 669, None],
    )
    # Soft-deleted calls must not inflate total_tokens.
    deleted_call = CallExecution.objects.create(
        test_execution=hosted_exec,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        conversation_metrics_data={"total_tokens": 9999},
    )
    CallExecution.all_objects.filter(id=deleted_call.id).update(deleted=True)

    # Non-hosted run with no token telemetry and no budget metadata.
    bare_exec = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        completed_calls=1,
        scenario_ids=[str(scenario.id)],
    )
    CallExecution.objects.create(
        test_execution=bare_exec,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        conversation_metrics_data={},
    )

    with patch(
        "simulate.selectors.run_cost.is_cloud_billing_active", return_value=True
    ):
        expected_detail_cost = run_cost_summary(hosted_exec, run_job)
        response = auth_client.get(
            f"/simulate/run-tests/{run_test.id}/executions/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = {row["id"]: row for row in response.data["results"]}

    hosted_row = rows[str(hosted_exec.id)]
    assert hosted_row["total_tokens"] == 1069
    assert hosted_row["cost"] is not None
    assert hosted_row["cost"]["credits"] == expected_detail_cost["credits"] == 0.05
    assert hosted_row["cost"]["state"] == "final"
    assert hosted_row["cost"]["max_credits"] == 0.25
    assert hosted_row["cost"]["reason"] is None

    bare_row = rows[str(bare_exec.id)]
    assert bare_row["total_tokens"] is None
    assert bare_row["cost"] is None


def test_runs_list_returns_billing_off_cost_and_preserves_tokens(
    auth_client, organization, workspace
):
    agent, scenario, run_test, env_job = _make_run_test_fixture(organization, workspace)
    hosted_exec, _ = _make_hosted_run(
        organization=organization,
        workspace=workspace,
        agent=agent,
        scenario=scenario,
        run_test=run_test,
        env_job=env_job,
        call_tokens=[500, 569],
    )

    with patch(
        "simulate.selectors.run_cost.is_cloud_billing_active", return_value=False
    ):
        response = auth_client.get(
            f"/simulate/run-tests/{run_test.id}/executions/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    row = response.data["results"][0]
    assert row["id"] == str(hosted_exec.id)
    assert row["total_tokens"] == 1069
    assert row["cost"]["credits"] is None
    assert row["cost"]["reason"] == "billing_off"


def test_runs_list_and_run_detail_report_the_same_total_tokens(
    auth_client, organization, workspace
):
    agent, scenario, run_test, env_job = _make_run_test_fixture(organization, workspace)
    execution, _ = _make_hosted_run(
        organization=organization,
        workspace=workspace,
        agent=agent,
        scenario=scenario,
        run_test=run_test,
        env_job=env_job,
        call_tokens=[400, 669, None],
    )

    def _call(status_, tokens):
        return CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=status_,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            conversation_metrics_data={"total_tokens": tokens},
        )

    retried = _call(CallExecution.CallStatus.COMPLETED, 200)
    CallExecutionSnapshot.objects.create(
        call_execution=retried,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        status=CallExecution.CallStatus.FAILED,
        conversation_metrics_data={"total_tokens": 5000},
    )
    _call(CallExecution.CallStatus.ONGOING, 30)
    _call(CallExecution.CallStatus.FAILED, 7)
    _call(CallExecution.CallStatus.COMPLETED, "not a number")
    removed = _call(CallExecution.CallStatus.COMPLETED, 9999)
    CallExecution.all_objects.filter(id=removed.id).update(deleted=True)

    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
    listed = auth_client.get(
        f"/simulate/run-tests/{run_test.id}/executions/", **headers
    )
    detail = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/calls/", **headers
    )

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert detail.status_code == status.HTTP_200_OK, detail.content
    (row,) = listed.json()["results"]
    assert row["id"] == str(execution.id)
    assert (
        row["total_tokens"]
        == detail.json()["summary"]["tokens"]["total_value"]
        == 400 + 669 + 200 + 30 + 7
    )


def test_runs_list_tokens_and_cost_do_not_introduce_n_plus_one_queries(
    auth_client, organization, workspace
):
    agent, scenario, run_test, env_job = _make_run_test_fixture(organization, workspace)
    for _ in range(2):
        _make_hosted_run(
            organization=organization,
            workspace=workspace,
            agent=agent,
            scenario=scenario,
            run_test=run_test,
            env_job=env_job,
            call_tokens=[100, 200],
        )
        TestExecution.objects.create(
            run_test=run_test,
            agent_definition=agent,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=0,
            scenario_ids=[str(scenario.id)],
        )

    url = f"/simulate/run-tests/{run_test.id}/executions/?limit=20"
    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
    with patch(
        "simulate.selectors.run_cost.is_cloud_billing_active", return_value=True
    ):
        with CaptureQueriesContext(connection) as small:
            resp_small = auth_client.get(url, **headers)
        assert resp_small.status_code == status.HTTP_200_OK
        assert len(resp_small.data["results"]) == 4

        for _ in range(4):
            _make_hosted_run(
                organization=organization,
                workspace=workspace,
                agent=agent,
                scenario=scenario,
                run_test=run_test,
                env_job=env_job,
                call_tokens=[150, 250],
            )
            TestExecution.objects.create(
                run_test=run_test,
                agent_definition=agent,
                status=TestExecution.ExecutionStatus.COMPLETED,
                total_scenarios=1,
                total_calls=0,
                scenario_ids=[str(scenario.id)],
            )

        with CaptureQueriesContext(connection) as large:
            resp_large = auth_client.get(url, **headers)
        assert resp_large.status_code == status.HTTP_200_OK
        assert len(resp_large.data["results"]) == 12

    assert len(large.captured_queries) == len(small.captured_queries)
