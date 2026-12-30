"""Script scenario usage is scoped to a scheduled Temporal activity."""

import asyncio
import os
import sys
from dataclasses import replace
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from temporalio import activity
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from simulate.models import Scenarios
from tfc import telemetry
from tfc.temporal.simulate import activities
from tfc.temporal.simulate.types import CreateScriptScenarioWorkflowInput
from tfc.temporal.simulate.workflows import CreateScriptScenarioWorkflow


@pytest.fixture
def script_scenario(organization, workspace):
    return Scenarios.objects.create(
        name="Script scenario",
        source="Processing...",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
        status=StatusType.PROCESSING.value,
    )


@pytest.fixture
def captured_script_events(monkeypatch, organization, workspace):
    dataset = Dataset.objects.create(
        name="Script dataset", organization=organization, workspace=workspace
    )
    events = []

    class FakeScenariosAgent:
        def __init__(self, *args, **kwargs):
            self.llm = SimpleNamespace(cost={"total_cost": 0.01}, token_usage={})

        def model_costs(self):
            return [("cases", self.llm.cost, self.llm.token_usage)]

        def run(self, **kwargs):
            return None, dataset

    class FakeGraphGenerator:
        def __init__(self, **kwargs):
            llm = SimpleNamespace(cost={"total_cost": 0.01}, token_usage={})
            self.sda = SimpleNamespace(llm=llm)

        def generate_graph(self, *, save_to_db):
            return SimpleNamespace(id="test-graph")

    def fake_module(name, **attributes):
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)

    fake_module(
        "ee.agenthub.scenario_graph.enhanced_scenarios_agent",
        EnhancedScenariosAgent=FakeScenariosAgent,
    )
    fake_module(
        "ee.agenthub.scenario_graph.graph_generator",
        ConversationGraphGenerator=FakeGraphGenerator,
    )
    fake_module(
        "ee.usage.schemas.event_types",
        BillingEventType=SimpleNamespace(SYNTHETIC_DATA_GENERATION="synthetic"),
    )
    fake_module(
        "ee.usage.services.metering",
        check_usage=lambda *args, **kwargs: SimpleNamespace(allowed=True),
    )
    fake_module("ee.usage.schemas.events", UsageEvent=dict)
    fake_module("ee.usage.services.emitter", emit=events.append)
    fake_module(
        "ee.usage.services.config",
        BillingConfig=SimpleNamespace(
            get=lambda: SimpleNamespace(calculate_ai_credits=lambda _: 1)
        ),
    )
    monkeypatch.setattr(activities, "token_usage_properties", lambda _: {})
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    return events


@pytest.fixture
def script_input(script_scenario):
    return CreateScriptScenarioWorkflowInput(
        scenario_id=str(script_scenario.id),
        validated_data={
            "agent_definition_id": "test-agent",
            "script_url": "https://example.com/script.txt",
            "no_of_rows": 1,
        },
    )


@pytest.mark.integration
def test_script_scenario_retry_reuses_only_its_scheduled_event_id(
    script_input, captured_script_events, monkeypatch
):
    # Keep Django's rollback-only test transaction on the calling thread while
    # still crossing a real asgiref thread boundary with Temporal's context.
    sync_to_async = telemetry.otel_sync_to_async
    monkeypatch.setattr(
        telemetry,
        "otel_sync_to_async",
        lambda func, *, thread_sensitive: sync_to_async(func, thread_sensitive=True),
    )

    @async_to_sync
    async def run_attempts():
        env = ActivityEnvironment()
        # Model Temporal losing the first completion after the event was emitted.
        for run_id, activity_id, attempt in (
            ("run-1", "script-1", 1),
            ("run-1", "script-1", 2),
            ("run-1", "script-2", 1),
            ("run-2", "script-1", 1),
        ):
            env.info = replace(
                env.info,
                workflow_run_id=run_id,
                activity_id=activity_id,
                attempt=attempt,
            )
            result = await env.run(
                activities.create_script_scenario_activity, script_input
            )
            assert result.status == "COMPLETED", result.error

    run_attempts()
    assert len(captured_script_events) == 4
    first_id, retry_id, rescheduled_id, new_run_id = (
        event.get("event_id") for event in captured_script_events
    )
    assert first_id is not None
    assert retry_id == first_id
    assert rescheduled_id is not None
    assert new_run_id is not None
    assert len({first_id, rescheduled_id, new_run_id}) == 3


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
async def test_script_scenario_retry_reuses_event_id_when_final_save_is_interrupted(
    script_scenario, script_input, captured_script_events, monkeypatch
):
    save = Scenarios.save
    final_save_attempts = []
    completed_saves = []

    class InterruptedSave(BaseException):
        """Escape the activity's normal FAILED return so Temporal retries."""

    def interrupt_first_final_save(scenario, *args, **kwargs):
        if (
            scenario.pk != script_scenario.pk
            or scenario.status != StatusType.COMPLETED.value
        ):
            return save(scenario, *args, **kwargs)

        info = activity.info()
        final_save_attempts.append((info, len(captured_script_events)))
        if len(final_save_attempts) == 1:
            raise InterruptedSave("Scenario save interrupted before writing")
        result = save(scenario, *args, **kwargs)
        completed_saves.append(info.attempt)
        return result

    monkeypatch.setattr(Scenarios, "save", interrupt_first_final_save)
    server_options = {}
    if path := os.environ.get("TEMPORAL_TEST_SERVER"):
        server_options["test_server_existing_path"] = path
    async with await WorkflowEnvironment.start_time_skipping(**server_options) as env:
        queue = "script-scenario"
        async with (
            Worker(
                env.client,
                task_queue=queue,
                workflows=[CreateScriptScenarioWorkflow],
                activities=[activities.create_script_scenario_activity],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            asyncio.timeout(30),
        ):
            first_run = await env.client.start_workflow(
                CreateScriptScenarioWorkflow.run,
                script_input,
                id=queue,
                task_queue=queue,
            )
            result = await first_run.result()
            assert result.status == "COMPLETED", result.error
            assert completed_saves == [2]
            await script_scenario.arefresh_from_db()
            assert script_scenario.status == StatusType.COMPLETED.value
            assert result.dataset_id is not None
            assert str(script_scenario.dataset_id) == result.dataset_id

            # Start a new generation for the same scenario and workflow ID.
            await Scenarios.objects.filter(pk=script_scenario.pk).aupdate(
                status=StatusType.PROCESSING.value, dataset=None
            )
            new_run = await env.client.start_workflow(
                CreateScriptScenarioWorkflow.run,
                script_input,
                id=queue,
                task_queue=queue,
            )
            result = await new_run.result()
            assert result.status == "COMPLETED", result.error

    assert len(captured_script_events) == 3
    assert [count for _, count in final_save_attempts] == [1, 2, 3]
    first, retry, fresh = (info for info, _ in final_save_attempts)
    assert (first.attempt, retry.attempt, fresh.attempt) == (1, 2, 1)
    assert first.activity_id == retry.activity_id == fresh.activity_id
    assert first.workflow_run_id == retry.workflow_run_id == first_run.result_run_id
    assert fresh.workflow_run_id == new_run.result_run_id != first.workflow_run_id

    # The consumer keeps the first event for a key and assigns fresh IDs otherwise.
    consumed = {}
    for event in captured_script_events:
        consumed.setdefault(event.get("event_id") or uuid4(), event)
    assert len(consumed) == 2, (
        "The interrupted save and its retry must count as one event"
    )
    first_id, retry_id, fresh_id = (
        event.get("event_id") for event in captured_script_events
    )
    assert first_id is not None and first_id == retry_id
    assert fresh_id is not None and fresh_id != first_id
    assert consumed[first_id] is captured_script_events[0]


@pytest.mark.integration
def test_script_scenario_outside_activity_still_emits_without_an_id(
    script_input, captured_script_events
):
    result = activities._create_script_scenario_sync(
        script_input.scenario_id, script_input.validated_data
    )

    assert result["status"] == "COMPLETED", result.get("error")
    assert len(captured_script_events) == 1
    assert "event_id" not in captured_script_events[0]
