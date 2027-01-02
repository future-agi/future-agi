"""Uncached intent extraction identifies usage by the scheduled activity."""

import asyncio
import os
import sys
from dataclasses import replace
from datetime import timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from temporalio import activity, workflow
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from simulate.models import Scenarios
from simulate.models.scenario_graph import ScenarioGraph
from tfc.temporal.simulate import activities
from tfc.temporal.simulate.types import (
    CreateGraphScenarioWorkflowInput,
    ExtractIntentsInput,
    ExtractIntentsOutput,
    PrepareScenarioInput,
)
from tfc.temporal.simulate.workflows import (
    LLM_RETRY_POLICY,
    CreateGraphScenarioWorkflow,
)

INTENTS = {"0": "Check delivery status"}
BRANCH = {"start_node": "start", "end_node": "end"}


@pytest.fixture
def intent_events(monkeypatch, settings):
    """Record emitted kwargs without importing generation or usage services."""
    events = []
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "intent-extraction-usage-event-id",
        }
    }
    cache.clear()

    def stub_module(name, **attrs):
        module = ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)

    stub_module(
        "ee.agenthub.scenario_graph.graph_generator",
        ConversationGraphGenerator=lambda **kwargs: SimpleNamespace(
            get_branches=lambda **kwargs: [BRANCH]
        ),
    )
    stub_module("ee.agenthub.scenario_graph.prompt", USER_INTENT_PROMPT="{transcript}")
    stub_module(
        "ee.usage.schemas.event_types",
        BillingEventType=SimpleNamespace(SYNTHETIC_DATA_GENERATION="synthetic"),
    )
    stub_module("ee.usage.schemas.events", UsageEvent=dict)
    stub_module("ee.usage.services.emitter", emit=events.append)
    stub_module(
        "ee.usage.services.config",
        BillingConfig=SimpleNamespace(
            get=lambda: SimpleNamespace(calculate_ai_credits=lambda amount: 1)
        ),
    )
    stub_module(
        "ee.usage.services.metering",
        check_usage=lambda *args: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr(
        "agentic_eval.core.llm.llm.LLM",
        lambda **kwargs: SimpleNamespace(cost={"total_cost": 0.01}, token_usage={}),
    )
    monkeypatch.setattr(activities, "token_usage_properties", lambda usage: {})
    monkeypatch.setattr(
        activities,
        "propose_use_cases_covering_workflows",
        lambda **kwargs: [{"use_case_id": 0, "user_intent": INTENTS["0"]}],
        raising=False,
    )
    yield events
    cache.clear()


@pytest.fixture
def thread_visible_lookups(monkeypatch):
    """Stub only the ORM lookups made from worker threads."""
    row = SimpleNamespace(
        organization=SimpleNamespace(id="org-1"),
        scenario=SimpleNamespace(workspace_id="ws-1"),
    )
    monkeypatch.setattr(ScenarioGraph.objects, "get", lambda **kwargs: row)
    monkeypatch.setattr(Scenarios.objects, "get", lambda **kwargs: row)


def _run_attempt(env, activity_fn, activity_input, *, run_id, activity_id, attempt):
    # Even on a retry the cache may be cold; it is not an emission receipt.
    cache.clear()
    env.info = replace(
        env.info, workflow_run_id=run_id, activity_id=activity_id, attempt=attempt
    )
    return asyncio.run(env.run(activity_fn, activity_input))


@pytest.mark.unit
def test_extract_intents_retry_reuses_id_only_within_scheduled_activity(
    intent_events, thread_visible_lookups
):
    env = ActivityEnvironment()
    activity_input = ExtractIntentsInput(
        scenario_id="scenario-1", graph_id="graph-1", agent_definition_data={}
    )
    for run_id, activity_id, attempt in (
        ("run-1", "activity-1", 1),
        ("run-1", "activity-1", 2),
        ("run-2", "activity-1", 1),
        ("run-1", "activity-2", 1),
    ):
        result = _run_attempt(
            env,
            activities.extract_intents_activity,
            activity_input,
            run_id=run_id,
            activity_id=activity_id,
            attempt=attempt,
        )
        assert result.status == "COMPLETED", result.error
        assert result.intent_dict == INTENTS

    first, retry, new_run, new_activity = [
        event.get("event_id") for event in intent_events
    ]
    assert first is not None
    assert retry == first
    assert new_run is not None and new_run != first
    assert new_activity is not None and new_activity != first
    assert all(event["properties"]["workspace_id"] == "ws-1" for event in intent_events)


@pytest.mark.unit
def test_prepare_scenario_retry_reuses_intent_id_after_graph_changes(
    monkeypatch, intent_events, thread_visible_lookups
):
    env = ActivityEnvironment()
    activity_input = PrepareScenarioInput(scenario_id="scenario-1", validated_data={})
    monkeypatch.setattr(
        activities,
        "_setup_graph_scenario_sync",
        Mock(
            side_effect=[
                {"status": "COMPLETED", "graph_id": graph_id}
                for graph_id in ("graph-1", "graph-2", "graph-2")
            ]
        ),
    )
    monkeypatch.setattr(
        activities,
        "_get_branches_sync",
        lambda *args: {"status": "COMPLETED", "branches": [BRANCH]},
    )
    monkeypatch.setattr(
        activities,
        "_process_single_branch_sync",
        lambda *args, **kwargs: {"status": "COMPLETED", "branch_metadata": BRANCH},
    )
    monkeypatch.setattr(
        activities,
        "_select_branches_sync",
        lambda *args: {"status": "COMPLETED", "selected_metadata": [BRANCH]},
    )
    # The first attempt extracts intents and emits before storing its output fails.
    payload_module = ModuleType("tfc.utils.payload_storage")
    payload_module.payload_storage = SimpleNamespace(
        store_json=Mock(
            side_effect=[
                RuntimeError("output store unavailable"),
                "payload-2",
                "payload-3",
            ]
        )
    )
    monkeypatch.setitem(sys.modules, payload_module.__name__, payload_module)
    for run_id, attempt in (("run-1", 1), ("run-1", 2), ("run-2", 1)):
        result = _run_attempt(
            env,
            activities.prepare_scenario_activity,
            activity_input,
            run_id=run_id,
            activity_id="prepare-1",
            attempt=attempt,
        )
        if (run_id, attempt) == ("run-1", 1):
            assert result.status == "FAILED"
            assert result.error == "output store unavailable"
        else:
            assert result.status == "COMPLETED", result.error
            assert result.intent_dict == INTENTS

    assert [event["properties"]["source_id"] for event in intent_events] == [
        "graph-1",
        "graph-2",
        "graph-2",
    ]
    first, retry, new_run = [event.get("event_id") for event in intent_events]
    assert first is not None
    assert retry == first
    assert new_run is not None and new_run != first


class LostIntentAttempt(BaseException):
    """Escape the activity handler, which returns ordinary exceptions as data."""


@workflow.defn
class ExtractIntentsRetryWorkflow:
    """Schedule the standalone activity as the v2 graph workflow does."""

    @workflow.run
    async def run(self, argument: ExtractIntentsInput) -> ExtractIntentsOutput:
        return await workflow.execute_activity(
            "extract_intents_activity",
            argument,
            result_type=ExtractIntentsOutput,
            start_to_close_timeout=timedelta(minutes=30),
            heartbeat_timeout=timedelta(minutes=5),
            retry_policy=LLM_RETRY_POLICY,
        )


def _completed_activity(name, **fields):
    @activity.defn(name=name)
    async def complete(_argument):
        return {"status": "COMPLETED", **fields}

    return complete


def _stub_v3_workflow(monkeypatch, attempts):
    def generate_graph(_scenario_id, _validated_data):
        attempts.append(activity.info())
        graph_id = "graph-1" if len(attempts) == 1 else "graph-2"
        return {"status": "COMPLETED", "graph_id": graph_id}

    monkeypatch.setattr(activities, "_setup_graph_scenario_sync", generate_graph)
    monkeypatch.setattr(
        activities,
        "_get_branches_sync",
        lambda *args: {"status": "COMPLETED", "branches": [BRANCH]},
    )
    monkeypatch.setattr(
        activities,
        "_process_single_branch_sync",
        lambda *args, **kwargs: {"status": "COMPLETED", "branch_metadata": BRANCH},
    )
    monkeypatch.setattr(
        activities,
        "_select_branches_sync",
        lambda *args: {"status": "COMPLETED", "selected_metadata": [BRANCH]},
    )
    payload_module = ModuleType("tfc.utils.payload_storage")
    payload_module.payload_storage = SimpleNamespace(
        store_json=lambda data, *, ttl: "payload-1"
    )
    monkeypatch.setitem(sys.modules, payload_module.__name__, payload_module)

    @activity.defn(name="generate_cases_for_intent_activity")
    async def generate_cases(argument):
        assert {argument["intent_id"]: argument["intent_value"]} == INTENTS
        return {"status": "COMPLETED", "cases": [{}]}

    return [
        activities.prepare_scenario_activity,
        generate_cases,
        _completed_activity("validate_and_enrich_cases_activity", validated_cases=[{}]),
        _completed_activity("create_scenario_dataset_activity", dataset_id="dataset-1"),
        _completed_activity("finalize_graph_scenario_activity", dataset_id="dataset-1"),
    ]


@pytest.mark.integration
@pytest.mark.parametrize("version", ["v3", "v2"])
async def test_temporal_retry_reuses_intent_event_id(
    monkeypatch, intent_events, thread_visible_lookups, version
):
    attempts = []
    if version == "v3":
        workflow_type = CreateGraphScenarioWorkflow
        argument = CreateGraphScenarioWorkflowInput(
            scenario_id="scenario-1", validated_data={}
        )
        worker_activities = _stub_v3_workflow(monkeypatch, attempts)
        graph_ids = ["graph-1", "graph-2", "graph-2"]
    else:
        lookup = ScenarioGraph.objects.get

        def lookup_graph(**kwargs):
            attempts.append(activity.info())
            return lookup(**kwargs)

        monkeypatch.setattr(ScenarioGraph.objects, "get", lookup_graph)
        workflow_type = ExtractIntentsRetryWorkflow
        argument = ExtractIntentsInput(
            scenario_id="scenario-1", graph_id="graph-1", agent_definition_data={}
        )
        worker_activities = [activities.extract_intents_activity]
        graph_ids = ["graph-1"] * 3

    cache_set = LocMemCache.set

    def lose_first_cache_write(backend, key, *args, **kwargs):
        # The real extractor has already published, but the cache is still cold.
        if key.startswith("intent_cache:") and len(intent_events) == 1:
            raise LostIntentAttempt("intent attempt interrupted after publish")
        return cache_set(backend, key, *args, **kwargs)

    monkeypatch.setattr(LocMemCache, "set", lose_first_cache_write)

    server_path = os.environ.get("TEMPORAL_TEST_SERVER")
    options = {"test_server_existing_path": server_path} if server_path else {}
    queue = f"intent-extraction-{uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[workflow_type],
            activities=worker_activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            run_ids = []
            for expected_event_count in (2, 3):
                cache.clear()
                # Reuse the workflow ID; each execution still has a new run ID.
                handle = await env.client.start_workflow(
                    workflow_type.run, argument, id=queue, task_queue=queue
                )
                run_ids.append(handle.first_execution_run_id)
                result = await asyncio.wait_for(handle.result(), timeout=30)
                assert result.status == "COMPLETED", result.error
                if version == "v2":
                    assert result.intent_dict == INTENTS
                assert len(intent_events) == expected_event_count

    assert [info.attempt for info in attempts] == [1, 2, 1]
    first, retry, new_run = attempts
    assert first.activity_id and first.activity_id == retry.activity_id
    assert first.workflow_run_id == retry.workflow_run_id == run_ids[0]
    assert new_run.workflow_run_id == run_ids[1] != run_ids[0]
    assert [event["properties"]["source"] for event in intent_events] == [
        "simulate_extract_intents"
    ] * 3
    assert [event["properties"]["source_id"] for event in intent_events] == graph_ids

    first_id, retry_id, new_run_id = [event.get("event_id") for event in intent_events]
    assert first_id is not None, "intent usage from attempt 1 has no event_id"
    assert retry_id == first_id
    assert new_run_id is not None and new_run_id != first_id

    # The consumer keeps the first event for each ID (and assigns IDs if absent).
    recorded = {}
    for event in intent_events:
        event_id = event.get("event_id")
        recorded.setdefault(event_id if event_id is not None else uuid4(), event)
    assert list(recorded.values()) == [intent_events[0], intent_events[2]]


@pytest.mark.integration
def test_extract_intents_without_activity_still_emits(
    db, organization, workspace, intent_events
):
    scenario = Scenarios.objects.create(
        name="Delivery scenario",
        source="Delivery assistant",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=organization,
        workspace=workspace,
    )
    graph = ScenarioGraph.objects.create(
        name="Delivery graph", scenario=scenario, organization=organization
    )

    assert activities._extract_intents_sync(str(graph.id), {}, None) == {
        "intent_dict": INTENTS
    }

    (event,) = intent_events
    assert event["properties"]["source"] == "simulate_extract_intents"
    assert "event_id" not in event
