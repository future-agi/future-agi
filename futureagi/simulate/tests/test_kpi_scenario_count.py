"""A run's KPIs report how many scenarios it covered.

A hosted environment's run holds one suite scenario whose cases are its scenarios, so the header's old count
(the run's suite scenarios) read "Scenarios: 1" on a five-scenario run. Each call records its case key; the KPI
counts the distinct keys. A native run records none and gets None, so the header keeps its own count.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    CallExecution,
    HostedHarnessJob,
    RunTest,
    Scenarios,
)
from simulate.models.test_execution import TestExecution as SimulationExecution

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def execution(db, organization, workspace):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="Scenario count agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        languages=["en"],
    )
    run = RunTest.objects.create(
        organization=organization,
        workspace=workspace,
        name="Count run",
        agent_definition=agent,
    )
    return SimulationExecution.objects.create(
        run_test=run, status=SimulationExecution.ExecutionStatus.COMPLETED
    )


@pytest.fixture
def suite(execution, organization, workspace):
    return Scenarios.objects.create(
        organization=organization,
        workspace=workspace,
        name="Northwind Support",
        source="suite",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
    )


def _call(execution, suite, key):
    return CallExecution.objects.create(
        scenario=suite,
        test_execution=execution,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={"harness_scenario_key": key} if key else {},
    )


def _kpis(auth_client, execution):
    response = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")
    assert response.status_code == 200
    return response.json()


def test_a_hosted_run_counts_its_scenarios_not_its_suite(auth_client, execution, suite):
    for key in ["a", "b", "c", "d", "e"]:
        _call(execution, suite, key)

    assert _kpis(auth_client, execution)["scenario_count"] == 5


def test_a_scenario_run_twice_counts_once(auth_client, execution, suite):
    for key in ["a", "a", "b"]:
        _call(execution, suite, key)

    assert _kpis(auth_client, execution)["scenario_count"] == 2


def test_a_native_run_reports_no_count_of_its_own(auth_client, execution, suite):
    _call(execution, suite, None)

    assert _kpis(auth_client, execution)["scenario_count"] is None


def _hosted_job(execution, scenario_count):
    return HostedHarnessJob.objects.create(
        organization=execution.run_test.organization,
        workspace=execution.run_test.workspace,
        run_id=uuid.uuid4(),
        idempotency_key=str(uuid.uuid4()),
        request_digest="sha256:" + "0" * 64,
        schema_version="1",
        payload={},
        seed=1,
        scenario_count=scenario_count,
        artifact_level="summary",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        test_execution=execution,
    )


def test_a_hosted_run_before_its_first_call_reports_the_scenarios_its_job_runs(
    auth_client, execution
):
    _hosted_job(execution, scenario_count=4)

    assert _kpis(auth_client, execution)["scenario_count"] == 4


def test_once_calls_exist_the_count_is_read_from_them(auth_client, execution, suite):
    _hosted_job(execution, scenario_count=4)
    for key in ["a", "b"]:
        _call(execution, suite, key)

    assert _kpis(auth_client, execution)["scenario_count"] == 2
