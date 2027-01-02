"""Regression tests for hosted-runner finalize on SDK-owned executions and corrupt result_sink batch stamping."""

import asyncio

import pytest

from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.services.alk_simulate_ingestion import (
    HOSTED_RUNNER_RESULT_SINK,
    RESULT_SINK_KEY,
    SDK_RESULT_SINK,
    create_alk_sim_call_execution_batch,
)
from simulate.temporal.activities import hosted_runner
from simulate.temporal.types.hosted_runner import FinalizeRunnerInput


def _make_scenario(organization, workspace):
    return Scenarios.objects.create(
        name="Runner Finalize Scenario",
        description="Scenario for hosted-runner finalize isolation tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        status="completed",
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("job_phase", ["completed", "failed", "cancelled"])
def test_finalize_hosted_execution_leaves_sdk_in_flight_calls_untouched(
    monkeypatch,
    user,
    workspace,
    job_phase,
):
    async def _inline(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(hosted_runner, "_run_db", _inline)
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setattr(
        "simulate.tasks.chat_sim.monitor_test_execution_for_chat",
        lambda _execution_id: None,
    )

    scenario = _make_scenario(user.organization, workspace)
    run_test = RunTest.objects.create(
        name="SDK sink finalize isolation",
        organization=user.organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={RESULT_SINK_KEY: SDK_RESULT_SINK},
    )
    sdk_ongoing = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.ONGOING,
        call_metadata={},
    )
    sdk_pending = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
        call_metadata={},
    )
    platform_ongoing = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.ONGOING,
        call_metadata={RESULT_SINK_KEY: HOSTED_RUNNER_RESULT_SINK},
    )

    asyncio.run(
        hosted_runner.finalize_hosted_execution(
            FinalizeRunnerInput(
                test_execution_id=str(execution.id),
                job_phase=job_phase,
                status_reason="runner_done" if job_phase != "completed" else None,
            )
        )
    )

    sdk_ongoing.refresh_from_db()
    sdk_pending.refresh_from_db()
    platform_ongoing.refresh_from_db()
    execution.refresh_from_db()

    # The SDK's own in-flight calls must stay untouched across all finalize phases.
    assert sdk_ongoing.status == CallExecution.CallStatus.ONGOING
    assert sdk_pending.status == CallExecution.CallStatus.PENDING
    assert execution.status == TestExecution.ExecutionStatus.RUNNING

    # Platform-owned calls handed over to the hosted runner are still finalized.
    expected_platform_status = (
        CallExecution.CallStatus.CANCELLED
        if job_phase == "cancelled"
        else CallExecution.CallStatus.FAILED
    )
    assert platform_ongoing.status == expected_platform_status


@pytest.mark.django_db
def test_internal_batch_stamps_hosted_runner_sink_on_corrupt_execution_result_sink(
    user,
    workspace,
):
    agent_def = AgentDefinition.objects.create(
        agent_name="Corrupt Sink Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12813716796",
        inbound=True,
        description="Agent for corrupt result_sink batch test",
        organization=user.organization,
        workspace=workspace,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name="Corrupt Sink Simulator",
        prompt="Simulate user",
        organization=user.organization,
        workspace=workspace,
    )
    scenario = _make_scenario(user.organization, workspace)
    scenario.simulator_agent = sim_agent
    scenario.save(update_fields=["simulator_agent"])
    run_test = RunTest.objects.create(
        name="Corrupt result_sink batch test",
        organization=user.organization,
        workspace=workspace,
        agent_definition=agent_def,
        simulator_agent=sim_agent,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent_def,
        scenario_ids=[str(scenario.id)],
        status=TestExecution.ExecutionStatus.RUNNING,
        execution_metadata={RESULT_SINK_KEY: "corrupt-unknown-sink"},
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
        call_metadata={},
    )

    batch = create_alk_sim_call_execution_batch(
        execution,
        count=1,
        sdk_caller=False,
    )

    assert str(call.id) in batch.call_execution_ids
    call.refresh_from_db()
    assert call.call_metadata[RESULT_SINK_KEY] == HOSTED_RUNNER_RESULT_SINK
