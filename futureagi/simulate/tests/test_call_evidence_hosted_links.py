"""A hosted call is found by its trial row or by a registration, deleted or not."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset
from simulate.models import AgentDefinition, Scenarios
from simulate.models.hosted_harness import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services import call_evidence as reader
from simulate.services.call_evidence import Kind, RunKind, State, read_call_evidence

# --- fixtures (copied, not imported, from the other simulate tests) ------------


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="You are a refunds agent. Never refund over 100.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Simulator",
        prompt="You are a caller.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def scenario(db, organization, user, workspace, agent_definition):
    dataset = Dataset.no_workspace_objects.create(
        name="Scenario rows",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    return Scenarios.objects.create(
        name="Refund over the limit",
        description="A caller asks for a refund of 150.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    run_test = RunTest.objects.create(
        name="Run",
        description="Run under test",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return run_test


@pytest.fixture
def agent_version(db, agent_definition):
    return agent_definition.create_version(
        description="You are a refunds agent. Never refund over 100.",
        commit_message="v1",
    )


@pytest.fixture
def execution(db, run_test, simulator_agent, agent_definition, agent_version, scenario):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        agent_version=agent_version,
        scenario_ids=[str(scenario.id)],
    )


def _call(execution, scenario):
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+15551230000",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        provider_call_data={"livekit": {"tool_calls": [{"name": "lookup_order"}]}},
    )


def _job(organization, workspace):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest="digest",
        schema_version="1.6",
        seed=1,
        artifact_level="traces",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={"agent": {"connector": "phone"}},
    )


def _tool_record(call):
    run_test = call.test_execution.run_test
    return read_call_evidence(
        call,
        [Kind.TOOL_CALLS],
        organization_id=run_test.organization_id,
        workspace_id=run_test.workspace_id,
    )[Kind.TOOL_CALLS]


def _assert_graded_from_the_sealed_trace(call):
    assert reader.run_kind_of(call) == RunKind.HOSTED_VOICE
    assert reader.is_hosted_call(call)
    evidence = _tool_record(call)
    assert evidence.state == State.PRESENT
    assert evidence.source == "hosted_tool_trace"
    assert evidence.content == [{"name": "lookup_order"}]


@pytest.mark.django_db
def test_a_call_linked_only_by_a_registration_is_hosted(
    organization, workspace, execution, scenario
):
    call = _call(execution, scenario)
    HostedHarnessScenario.no_workspace_objects.create(
        job=_job(organization, workspace),
        scenario_key="refund-over-limit",
        call_execution=call,
    )

    trial = reader.hosted_trial(call)

    assert trial is not None
    assert trial.execution_key is None
    assert trial.scenario_key == "refund-over-limit"
    assert trial.trials == 1
    _assert_graded_from_the_sealed_trace(call)


@pytest.mark.django_db
def test_a_call_whose_trial_row_was_deleted_is_hosted(
    organization, workspace, execution, scenario
):
    call = _call(execution, scenario)
    source = HostedHarnessScenario.no_workspace_objects.create(
        job=_job(organization, workspace), scenario_key="refund-over-limit"
    )
    trial_row = HostedHarnessExecution.objects.create(
        job=source.job,
        source_scenario=source,
        execution_key="exec-0",
        trial_index=0,
        call_execution=call,
    )
    trial_row.delete()

    trial = reader.hosted_trial(call)

    assert trial is not None
    assert trial.execution_key == "exec-0"
    _assert_graded_from_the_sealed_trace(call)


@pytest.mark.django_db
def test_a_deleted_trial_row_still_counts_as_one_of_the_scenarios_trials(
    organization, workspace, execution, scenario
):
    job = _job(organization, workspace)
    source = HostedHarnessScenario.no_workspace_objects.create(
        job=job, scenario_key="refund-over-limit"
    )
    calls = [_call(execution, scenario) for _ in range(2)]
    rows = [
        HostedHarnessExecution.objects.create(
            job=job,
            source_scenario=source,
            execution_key=f"exec-{index}",
            trial_index=index,
            call_execution=call,
        )
        for index, call in enumerate(calls)
    ]
    rows[0].delete()

    trial = reader.hosted_trial(calls[0])
    evidence = _tool_record(calls[0])

    assert trial is not None
    assert trial.execution_key == "exec-0"
    assert trial.trials == 2
    assert evidence.marks == (reader.MAY_BE_FROM_ANOTHER_ATTEMPT_OR_TRIAL,)


@pytest.mark.django_db
def test_a_call_no_job_made_is_not_hosted(execution, scenario):
    call = _call(execution, scenario)

    assert reader.hosted_trial(call) is None
    assert not reader.is_hosted_call(call)
    assert reader.run_kind_of(call) == RunKind.PROVIDER_VOICE_OTHER
