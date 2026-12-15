"""
Queued calls must be counted by the KPI SQL query.

CallExecution stores its queued state as 'queued'
(CallExecution.CallStatus.REGISTERED), so the KPI aggregate has to filter on
that value or queued calls get counted as attempted.
"""

import pytest
from django.db import connection

from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import AgentDefinition, Scenarios
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.utils.sql_query import get_kpi_metrics_query


@pytest.fixture
def queued_agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Queued KPI Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Agent for queued KPI tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def queued_simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Queued KPI Simulator",
        prompt="You are a test simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def queued_scenario(db, organization, workspace, user, queued_agent_definition):
    dataset = Dataset.no_workspace_objects.create(
        name="Queued KPI Dataset",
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
    return Scenarios.objects.create(
        name="Queued KPI Scenario",
        description="Scenario for queued KPI tests",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=queued_agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def queued_test_execution(
    db,
    organization,
    workspace,
    queued_agent_definition,
    queued_simulator_agent,
    queued_scenario,
):
    run_test = RunTest.objects.create(
        name="Queued KPI Run",
        description="Run for queued KPI tests",
        agent_definition=queued_agent_definition,
        simulator_agent=queued_simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(queued_scenario)
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        total_scenarios=1,
        total_calls=5,
        simulator_agent=queued_simulator_agent,
        agent_definition=queued_agent_definition,
    )


@pytest.mark.integration
class TestKpiQueuedCallsCount:
    def test_queued_calls_are_counted_not_attempted(
        self, queued_test_execution, queued_scenario
    ):
        for i in range(2):
            CallExecution.objects.create(
                test_execution=queued_test_execution,
                scenario=queued_scenario,
                phone_number=f"+100000000{i}",
                status=CallExecution.CallStatus.COMPLETED,
                duration_seconds=120,
            )
        for i in range(3):
            CallExecution.objects.create(
                test_execution=queued_test_execution,
                scenario=queued_scenario,
                phone_number=f"+200000000{i}",
                status=CallExecution.CallStatus.REGISTERED,
                duration_seconds=0,
            )

        query, params = get_kpi_metrics_query(queued_test_execution.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)
            columns = [col[0] for col in cursor.description]
            m = dict(zip(columns, cursor.fetchone(), strict=True))

        assert m["queued_calls"] == 3

        # Same arithmetic the KPI view uses for the voice connected percentage.
        calls_attempted = m["total_calls"] - m["pending_calls"] - m["queued_calls"]
        assert calls_attempted == 2
        assert m["connected_voice_calls"] / calls_attempted * 100 == 100.0
