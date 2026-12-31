"""Graph setup identifies usage across attempts of a scheduled activity."""

import os
import sys
from dataclasses import replace
from datetime import timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from temporalio import activity
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from model_hub.models.choices import StatusType
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import Scenarios
from tfc import telemetry
from tfc.temporal.simulate import activities
from tfc.temporal.simulate.types import (
    CreateGraphScenarioWorkflowInput,
    PrepareScenarioInput,
    SetupGraphScenarioInput,
)
from tfc.temporal.simulate.workflows import CreateGraphScenarioWorkflow


@pytest.fixture
def graph_setup_input(db, organization, workspace):
    template = PromptTemplate.objects.create(
        name="Example prompt",
        description="Answers example questions",
        organization=organization,
        workspace=workspace,
    )
    version = PromptVersion.objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
        commit_message="Initial version",
    )
    scenario = Scenarios.objects.create(
        name="Example scenario",
        source="Processing...",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        source_type=Scenarios.SourceTypes.PROMPT,
        organization=organization,
        workspace=workspace,
        prompt_template=template,
        prompt_version=version,
        status=StatusType.PROCESSING.value,
        metadata={},
    )
    return str(scenario.id), {"source_type": "prompt", "generate_graph": True}


@pytest.fixture
def emitted_events(monkeypatch):
    events = []
    fake_modules = {
        "ee.agenthub.scenario_graph.enhanced_scenarios_agent": {
            "EnhancedScenariosAgent": lambda **kwargs: SimpleNamespace(
                serialize_agent_definition=lambda: {}, mode="text"
            )
        },
        "ee.agenthub.scenario_graph.graph_generator": {
            "ConversationGraphGenerator": lambda **kwargs: SimpleNamespace(
                generate_graph=lambda **kwargs: SimpleNamespace(id=uuid4()),
                sda=SimpleNamespace(
                    llm=SimpleNamespace(cost={"total_cost": 0.01}, token_usage={})
                ),
            )
        },
        "ee.usage.schemas.events": {"UsageEvent": dict},
        "ee.usage.schemas.event_types": {
            "BillingEventType": SimpleNamespace(
                SYNTHETIC_DATA_GENERATION="synthetic_data_generation"
            )
        },
        "ee.usage.services.config": {
            "BillingConfig": SimpleNamespace(
                get=lambda: SimpleNamespace(calculate_ai_credits=lambda _: 1)
            )
        },
        "ee.usage.services.emitter": {"emit": events.append},
        "ee.usage.services.metering": {
            "check_usage": lambda *args: SimpleNamespace(allowed=True)
        },
    }
    for name, attributes in fake_modules.items():
        module = ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(activities, "token_usage_properties", lambda _: {})
    return events


@pytest.fixture
def use_fixture_thread(monkeypatch):
    # Keep the sync helper on the thread with pytest's uncommitted fixture data.
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    # Use the real adapter so Temporal's activity context still crosses the boundary.
    adapter = telemetry.otel_sync_to_async
    monkeypatch.setattr(
        telemetry,
        "otel_sync_to_async",
        lambda fn, **kwargs: adapter(fn, thread_sensitive=True),
    )


def _run_attempt(fn, activity_input, *, attempt, run_id="run-1", activity_id="step-1"):
    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        workflow_run_id=run_id,
        activity_id=activity_id,
        attempt=attempt,
    )

    async def run():
        return await env.run(fn, activity_input)

    return async_to_sync(run)()


@pytest.mark.integration
@pytest.mark.usefixtures("use_fixture_thread")
def test_graph_setup_reuses_event_id_only_for_the_same_activity(
    graph_setup_input, emitted_events, workspace
):
    activity_input = SetupGraphScenarioInput(*graph_setup_input)
    for attempt, run_id, activity_id in (
        (1, "run-1", "step-1"),
        (2, "run-1", "step-1"),
        (1, "run-2", "step-1"),
        (1, "run-1", "step-2"),
    ):
        result = _run_attempt(
            activities.setup_graph_scenario_activity,
            activity_input,
            attempt=attempt,
            run_id=run_id,
            activity_id=activity_id,
        )
        assert result.status == "COMPLETED", result.error

    assert [event["properties"]["source"] for event in emitted_events] == [
        "simulate_graph_scenario_setup"
    ] * 4
    assert all(
        event["properties"]["workspace_id"] == str(workspace.id)
        for event in emitted_events
    )
    first, retry, new_run, new_activity = (
        event.get("event_id") for event in emitted_events
    )
    assert first is not None
    assert retry == first
    assert new_run is not None and new_run != first
    assert new_activity is not None and new_activity != first


@pytest.mark.integration
@pytest.mark.usefixtures("use_fixture_thread")
def test_prepare_retry_reuses_setup_event_id_when_the_graph_is_regenerated(
    graph_setup_input, emitted_events, monkeypatch
):
    monkeypatch.setattr(activities, "_extract_intents_sync", Mock(return_value={}))
    branches = Mock(side_effect=RuntimeError("Example branch failure"))
    monkeypatch.setattr(activities, "_get_branches_sync", branches)
    activity_input = PrepareScenarioInput(*graph_setup_input)

    for attempt in (1, 2):
        result = _run_attempt(
            activities.prepare_scenario_activity, activity_input, attempt=attempt
        )
        assert result.status == "FAILED"
        assert result.error == "Scenario preparation failed: Example branch failure"
        assert len(emitted_events) == attempt
        assert emitted_events[-1]["properties"]["source"] == (
            "simulate_graph_scenario_setup"
        )

    first_call, second_call = branches.call_args_list
    assert first_call.args[0] != second_call.args[0], "Setup must regenerate the graph"
    first, retry = (event.get("event_id") for event in emitted_events)
    assert first is not None
    assert retry == first


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
async def test_temporal_retry_after_setup_publish_reuses_setup_event_id(
    graph_setup_input, emitted_events, monkeypatch
):
    class InterruptedPreparation(BaseException):
        """Reach the worker instead of returning FAILED as activity result data."""

    observed_attempts = []
    monkeypatch.setattr(activities, "_extract_intents_sync", lambda *a, **kw: {})
    monkeypatch.setattr(
        activities,
        "_get_branches_sync",
        lambda *args: {"status": "COMPLETED", "branches": [{"name": "example"}]},
    )
    monkeypatch.setattr(
        activities,
        "_process_single_branch_sync",
        lambda branch, graph_id, *a, **kw: {
            "status": "COMPLETED",
            "branch_metadata": {"graph_id": graph_id},
        },
    )

    def select_branches(metadata, *_):
        # Unlike branch processing, selection runs on the activity's sync thread.
        info = activity.info()
        observed_attempts.append(
            (
                (info.workflow_run_id, info.activity_id),
                info.attempt,
                metadata[0]["graph_id"],
                len(emitted_events),
            )
        )
        if len(observed_attempts) == 1:
            raise InterruptedPreparation("Example interruption after graph setup")
        return {"status": "COMPLETED", "selected_metadata": []}

    monkeypatch.setattr(activities, "_select_branches_sync", select_branches)

    @activity.defn
    async def generate_cases_for_intent_activity(_):
        return {"status": "COMPLETED", "cases": [{"example": "case"}]}

    @activity.defn
    async def validate_and_enrich_cases_activity(arg):
        return {"status": "COMPLETED", "validated_cases": arg["cases"]}

    @activity.defn
    async def create_scenario_dataset_activity(_):
        return {"status": "COMPLETED", "dataset_id": "example-dataset"}

    @activity.defn
    async def finalize_graph_scenario_activity(arg):
        return {"status": "COMPLETED", "dataset_id": arg["dataset_id"]}

    server_options = {}
    if path := os.environ.get("TEMPORAL_TEST_SERVER"):
        server_options["test_server_existing_path"] = path
    scenario_id, validated_data = graph_setup_input
    workflow_id = f"graph-setup-{uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(**server_options) as env:
        async with Worker(
            env.client,
            task_queue=workflow_id,
            workflows=[CreateGraphScenarioWorkflow],
            activities=[
                activities.prepare_scenario_activity,
                generate_cases_for_intent_activity,
                validate_and_enrich_cases_activity,
                create_scenario_dataset_activity,
                finalize_graph_scenario_activity,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            for expected_publishes in (2, 3):
                result = await env.client.execute_workflow(
                    CreateGraphScenarioWorkflow.run,
                    CreateGraphScenarioWorkflowInput(
                        scenario_id=scenario_id, validated_data=validated_data
                    ),
                    id=workflow_id,
                    task_queue=workflow_id,
                    execution_timeout=timedelta(seconds=30),
                )
                assert result.status == "COMPLETED", result.error
                assert len(emitted_events) == expected_publishes

    scopes, attempt_numbers, graph_ids, publish_counts = zip(
        *observed_attempts, strict=True
    )
    assert attempt_numbers == (1, 2, 1)
    assert publish_counts == (1, 2, 3)
    assert scopes[0] == scopes[1], "Temporal must retry the same scheduled activity"
    assert graph_ids[0] != graph_ids[1], "Setup must regenerate the graph"
    assert scopes[0][0] != scopes[2][0], "The same workflow ID must have a new run ID"

    assert [event["properties"]["source"] for event in emitted_events] == [
        "simulate_graph_scenario_setup"
    ] * 3
    first_id, retry_id, new_id = (event.get("event_id") for event in emitted_events)
    assert first_id is not None, "Graph setup must publish an event ID"
    assert retry_id == first_id, "A retry must reuse the setup event ID"
    assert new_id is not None and new_id != first_id

    # Model the consumer: the first event for each ID wins; unkeyed events are fresh.
    recorded = {}
    for event in emitted_events:
        recorded.setdefault(event.get("event_id") or uuid4(), event)
    assert list(recorded.values()) == [emitted_events[0], emitted_events[2]]


@pytest.mark.integration
@pytest.mark.usefixtures("use_fixture_thread")
def test_graph_setup_outside_an_activity_still_emits_without_an_event_id(
    graph_setup_input, emitted_events
):
    result = activities._setup_graph_scenario_sync(*graph_setup_input)

    assert result["status"] == "COMPLETED"
    (event,) = emitted_events
    assert event["properties"]["source"] == "simulate_graph_scenario_setup"
    assert "event_id" not in event
