import csv
import io
import uuid

import pytest

from simulate.models import AgentDefinition, Scenarios
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimulationTestExecution


def _parse_csv_response(response):
    rows = list(csv.reader(io.StringIO(response.content.decode())))
    assert rows, "CSV response is empty"
    header = rows[0]
    return [dict(zip(header, row, strict=False)) for row in rows[1:]]


@pytest.fixture
def export_run(db, organization, workspace):
    agent_definition = AgentDefinition.objects.create(
        agent_name=f"Zero Agent {uuid.uuid4().hex[:6]}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for zero-value export tests.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator_agent = SimulatorAgent.objects.create(
        name=f"Sim {uuid.uuid4().hex[:6]}",
        prompt="Simulate.",
        organization=organization,
        workspace=workspace,
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
    )
    scenario = Scenarios.objects.create(
        name=f"Scenario {uuid.uuid4().hex[:6]}",
        description="Zero-value export scenario.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
    )
    run_test = RunTest.objects.create(
        name="Zero Export Run",
        description="Export run.",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    test_execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=2,
        completed_calls=2,
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
    )
    return {"scenario": scenario, "test_execution": test_execution}


def _make_call(export_run, **fields):
    return CallExecution.objects.create(
        test_execution=export_run["test_execution"],
        scenario=export_run["scenario"],
        phone_number="+15550000001",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={},
        **fields,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_csv_export_keeps_zero_values_and_blanks_none(auth_client, export_run):
    zero_call = _make_call(
        export_run, overall_score=0.0, duration_seconds=0, response_time_ms=0
    )
    unscored_call = _make_call(
        export_run,
        overall_score=None,
        duration_seconds=None,
        response_time_ms=None,
    )

    response = auth_client.get(
        f"/simulate/export/{export_run['test_execution'].id}/?type=testexecution"
    )

    assert response.status_code == 200
    rows = {row["ID"]: row for row in _parse_csv_response(response)}

    zero_row = rows[str(zero_call.id)]
    assert zero_row["Overall Score"] == "0.0"
    assert zero_row["Duration"] == "0"
    assert zero_row["Response Time"] == "0.0"

    unscored_row = rows[str(unscored_call.id)]
    assert unscored_row["Overall Score"] == ""
    assert unscored_row["Duration"] == ""
    assert unscored_row["Response Time"] == ""
