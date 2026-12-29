"""Tests for hosted grouped runs whose manifest yields no calls."""

from __future__ import annotations

import pytest

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import AgentDefinition, Scenarios
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import TestExecution
from simulate.services.hosted_runner import (
    _personas_for_scenarios,
    build_start_runner_job,
)


def _two_row_scenario(organization, workspace, user):
    agent = AgentDefinition.objects.create(
        agent_name="Grouped Manifest Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="+1234567890",
        inbound=True,
        description="Agent for empty grouped manifest tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator = SimulatorAgent.objects.create(
        name="Grouped Manifest Simulator",
        prompt="Simulate user",
        voice_provider="openai",
        voice_name="alloy",
        model="gpt-4o-mini",
        organization=organization,
        workspace=workspace,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Grouped Manifest Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    situation_col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row1 = Row.objects.create(dataset=dataset, order=0)
    row2 = Row.objects.create(dataset=dataset, order=1)
    Cell.objects.create(
        dataset=dataset, row=row1, column=situation_col, value="first case"
    )
    Cell.objects.create(
        dataset=dataset, row=row2, column=situation_col, value="second case"
    )
    scenario = Scenarios.objects.create(
        name="Grouped Suite",
        description="Grouped suite scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent,
        simulator_agent=simulator,
    )
    return agent, simulator, scenario, row1, row2


@pytest.mark.django_db
class TestHostedRunnerEmptyGroupedManifest:
    def test_personas_for_scenarios_empty_row_order_returns_zero_cases(
        self, organization, workspace, user
    ):
        _, _, scenario, row1, row2 = _two_row_scenario(organization, workspace, user)

        full = _personas_for_scenarios([scenario], row_order=None)
        assert [case["situation"] for case in full] == ["first case", "second case"]

        ordered = _personas_for_scenarios(
            [scenario], row_order=[str(row2.id), str(row1.id)]
        )
        assert [case["situation"] for case in ordered] == ["second case", "first case"]

        assert _personas_for_scenarios([scenario], row_order=[]) == []

    def test_build_start_runner_job_empty_grouped_manifest_runs_zero_rows(
        self, organization, workspace, user, settings
    ):
        settings.ALK_RUNNER_DEFAULT_CHAT_TARGET = "http://agent.local/chat"
        agent, simulator, scenario, _, _ = _two_row_scenario(
            organization, workspace, user
        )
        run_test = RunTest.objects.create(
            name="Empty Grouped Run",
            description="Empty grouped manifest test",
            agent_definition=agent,
            simulator_agent=simulator,
            organization=organization,
            workspace=workspace,
        )
        run_test.scenarios.add(scenario)
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.RUNNING,
            total_scenarios=1,
            total_calls=0,
            scenario_ids=[str(scenario.id)],
            agent_definition=agent,
            execution_metadata={
                "alk_grouped_manifest": True,
                "harness_executions": [],
            },
        )

        job = build_start_runner_job(
            test_execution_id=str(execution.id),
            run_test_id=str(run_test.id),
            scenario_ids=[str(scenario.id)],
            mode="chat",
        )

        assert job["spec"]["scenario"]["dataset"] == []
