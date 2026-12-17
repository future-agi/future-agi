"""A finished simulation run with chat calls, for the tests of reports over a
run's calls. Import the fixture and the helpers; nothing here is a test."""

from __future__ import annotations

import pytest

from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset
from simulate.models import AgentDefinition, Scenarios
from simulate.models.chat_message import ChatMessageModel
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution


def make_execution(organization, workspace, user, *, status=None, name="Run"):
    agent = AgentDefinition.objects.create(
        agent_name=f"Agent {name}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="You are a refunds agent.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    simulator = SimulatorAgent.objects.create(
        name="Simulator",
        prompt="You are a caller.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"Rows {name}",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    scenario = Scenarios.objects.create(
        name="Refund",
        description="A caller asks for a refund.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=name,
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=status or TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator,
        agent_definition=agent,
        scenario_ids=[str(scenario.id)],
    )
    execution.scenario = scenario
    return execution


@pytest.fixture
def execution(db, organization, workspace, user):
    return make_execution(organization, workspace, user)


def chat_call(execution, *messages, status=CallExecution.CallStatus.COMPLETED):
    """A chat call of the run; each message is (role, text)."""
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=execution.scenario,
        status=status,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
    )
    run_test = execution.run_test
    for role, text in messages:
        ChatMessageModel.objects.create(
            call_execution=call,
            role=role,
            messages=[text],
            content=[],
            session_id="s1",
            organization=run_test.organization,
            workspace=run_test.workspace,
        )
    return call


def say(call, role, text):
    """One more chat message of a call."""
    run_test = call.test_execution.run_test
    return ChatMessageModel.objects.create(
        call_execution=call,
        role=role,
        messages=[text],
        content=[],
        session_id="s1",
        organization=run_test.organization,
        workspace=run_test.workspace,
    )
