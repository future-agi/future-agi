"""A graph scenario completes only when every intent generates its cases.

Runs the current workflow against scripted activities, and replays histories
recorded with and without the failed-intents marker on the current code.
"""

import asyncio
import uuid
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import WorkflowHistory
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import (
    Replayer,
    UnsandboxedWorkflowRunner,
    Worker,
    WorkflowReplayResult,
)

from tfc.temporal.simulate import workflows
from tfc.temporal.simulate.types import (
    CreateGraphScenarioWorkflowInput,
    CreateGraphScenarioWorkflowOutput,
    CreateScenarioDatasetInput,
    FinalizeGraphScenarioInput,
    GenerateCasesForIntentInput,
    PrepareScenarioInput,
    ValidateAndEnrichCasesInput,
)
from tfc.temporal.simulate.workflows import (
    FAILED_INTENTS_PATCH,
    CreateGraphScenarioWorkflow,
    failed_intents_error,
)

TASK_QUEUE = "test-graph-scenario-failed-intents"
SCENARIO_ID = "scenario-1"
DATASET_ID = "dataset-1"
INTENTS = {"refund": "Ask for a refund", "track": "Track an order"}
PREPARED_KEYS = ["selected-key", "lookup-key"]

PREPARE = "prepare_scenario_activity"
GENERATE = "generate_cases_for_intent_activity"
VALIDATE = "validate_and_enrich_cases_activity"
CREATE_DATASET = "create_scenario_dataset_activity"
FINALIZE = "finalize_graph_scenario_activity"


class FakeActivities:
    """Scripted stand-ins for the activities the graph scenario workflow runs.

    ``outcomes`` maps an intent ID to the result fields its generation returns,
    or to the exception it raises. Other intents complete with a Redis key.
    """

    def __init__(
        self,
        outcomes: dict[str, dict[str, Any] | Exception] | None = None,
        *,
        no_of_rows: int = 4,
    ) -> None:
        self.outcomes = outcomes or {}
        self.no_of_rows = no_of_rows
        self.validated: list[ValidateAndEnrichCasesInput] = []
        self.finalized: list[FinalizeGraphScenarioInput] = []

    @activity.defn(name=PREPARE)
    async def prepare(self, input: PrepareScenarioInput) -> dict[str, Any]:
        return {
            "scenario_id": input.scenario_id,
            "status": "COMPLETED",
            "graph_id": "graph-1",
            "agent_context": {"organization_id": "org-1"},
            "agent_definition_data": {},
            "no_of_rows": self.no_of_rows,
            "intent_dict": INTENTS,
            "num_branches": 1,
            "selected_metadata_redis_key": PREPARED_KEYS[0],
            "branch_metadata_lookup_redis_key": PREPARED_KEYS[1],
        }

    @activity.defn(name=GENERATE)
    async def generate(self, input: GenerateCasesForIntentInput) -> dict[str, Any]:
        outcome = self.outcomes.get(input.intent_id)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return {"intent_id": input.intent_id, **outcome}
        return {
            "status": "COMPLETED",
            "intent_id": input.intent_id,
            "cases_redis_key": f"cases-{input.intent_id}",
            "categorized_branches": {input.intent_id: "happy_path"},
        }

    @activity.defn(name=VALIDATE)
    async def validate(self, input: ValidateAndEnrichCasesInput) -> dict[str, Any]:
        self.validated.append(input)
        return {"status": "COMPLETED", "validated_cases_redis_key": "validated-key"}

    @activity.defn(name=CREATE_DATASET)
    async def create_dataset(self, input: CreateScenarioDatasetInput) -> dict[str, Any]:
        return {"status": "COMPLETED", "dataset_id": DATASET_ID}

    @activity.defn(name=FINALIZE)
    async def finalize(self, input: FinalizeGraphScenarioInput) -> dict[str, Any]:
        self.finalized.append(input)
        if not input.dataset_id:
            return {"scenario_id": input.scenario_id, "status": "FAILED"}
        return {
            "scenario_id": input.scenario_id,
            "dataset_id": input.dataset_id,
            "status": "COMPLETED",
        }

    def all(self) -> list[Any]:
        return [
            self.prepare,
            self.generate,
            self.validate,
            self.create_dataset,
            self.finalize,
        ]


async def _run(
    acts: FakeActivities, options: dict[str, Any]
) -> tuple[CreateGraphScenarioWorkflowOutput, WorkflowHistory]:
    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[CreateGraphScenarioWorkflow],
            activities=acts.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                CreateGraphScenarioWorkflow.run,
                CreateGraphScenarioWorkflowInput(
                    validated_data={"name": "Orders"}, scenario_id=SCENARIO_ID
                ),
                id=f"graph-scenario-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
            )
            result = await asyncio.wait_for(handle.result(), timeout=60)
        return result, await handle.fetch_history()


async def _replay(history: WorkflowHistory) -> WorkflowReplayResult:
    return await Replayer(
        workflows=[CreateGraphScenarioWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history, raise_on_replay_failure=False)


def _failed_intents_markers(history: WorkflowHistory) -> int:
    return sum(
        any(
            FAILED_INTENTS_PATCH.encode() in payload.data
            for detail in event.marker_recorded_event_attributes.details.values()
            for payload in detail.payloads
        )
        for event in history.events
        if event.HasField("marker_recorded_event_attributes")
    )


def _scheduled_activities(history: WorkflowHistory) -> list[str]:
    return [
        event.activity_task_scheduled_event_attributes.activity_type.name
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    ]


FAILED_OUTCOMES = [
    pytest.param(
        {"status": "FAILED", "error": "model unavailable"},
        "model unavailable",
        id="returned-failure",
    ),
    pytest.param({"status": "FAILED"}, "unknown error", id="failure-without-error"),
    pytest.param(
        ApplicationError("usage check unavailable", non_retryable=True),
        "usage check unavailable",
        id="raised-exception",
    ),
]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("failed_intent", list(INTENTS))
@pytest.mark.parametrize(("outcome", "reason"), FAILED_OUTCOMES)
async def test_failed_intent_fails_the_scenario(
    temporal_test_server_options, outcome, reason, failed_intent
):
    acts = FakeActivities({failed_intent: outcome})
    result, history = await _run(acts, temporal_test_server_options)

    assert result.status == "FAILED"
    assert result.dataset_id is None
    assert result.error is not None
    assert result.error.startswith(
        f"Case generation failed for 1 of 2 intents: {failed_intent}: "
    )
    assert reason in result.error
    assert _scheduled_activities(history) == [PREPARE, GENERATE, GENERATE, FINALIZE]

    # The scenario is closed without a dataset, and the cases the other intent
    # stored are cleaned up with the prepared payloads.
    (surviving_intent,) = set(INTENTS) - {failed_intent}
    (finalized,) = acts.finalized
    assert finalized.scenario_id == SCENARIO_ID
    assert finalized.dataset_id == ""
    assert finalized.redis_keys_to_cleanup == [
        *PREPARED_KEYS,
        f"cases-{surviving_intent}",
    ]

    assert _failed_intents_markers(history) == 1
    assert (await _replay(history)).replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_every_failed_intent_is_reported(temporal_test_server_options):
    acts = FakeActivities(
        {
            "refund": {"status": "FAILED", "error": "first reason"},
            "track": {"status": "FAILED", "error": "second reason"},
        }
    )
    result, history = await _run(acts, temporal_test_server_options)

    assert result.status == "FAILED"
    assert result.error == (
        "Case generation failed for 2 of 2 intents: "
        "refund: first reason; track: second reason"
    )
    assert _scheduled_activities(history) == [PREPARE, GENERATE, GENERATE, FINALIZE]
    assert (await _replay(history)).replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("no_of_rows", "generated"),
    [
        pytest.param(4, ["refund", "track"], id="all-intents"),
        # An intent with no rows to generate is not started, so it cannot fail.
        pytest.param(1, ["refund"], id="fewer-rows-than-intents"),
    ],
)
async def test_successful_intents_complete_without_a_marker(
    temporal_test_server_options, no_of_rows, generated
):
    acts = FakeActivities(no_of_rows=no_of_rows)
    result, history = await _run(acts, temporal_test_server_options)

    assert result == CreateGraphScenarioWorkflowOutput(
        scenario_id=SCENARIO_ID, dataset_id=DATASET_ID, status="COMPLETED"
    )
    assert _scheduled_activities(history) == [
        PREPARE,
        *([GENERATE] * len(generated)),
        VALIDATE,
        CREATE_DATASET,
        FINALIZE,
    ]
    (validated,) = acts.validated
    assert validated.case_redis_keys == [f"cases-{intent}" for intent in generated]
    assert _failed_intents_markers(history) == 0
    assert (await _replay(history)).replay_failure is None


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", [pytest.param(case.values[0], id=case.id) for case in FAILED_OUTCOMES]
)
async def test_history_without_the_marker_replays(
    temporal_test_server_options, monkeypatch, outcome
):
    """A run recorded without the marker keeps its commands and its result."""
    acts = FakeActivities({"refund": outcome})
    real_patched = workflows.workflow.patched

    def patched(patch_id: str) -> bool:
        return patch_id != FAILED_INTENTS_PATCH and real_patched(patch_id)

    with monkeypatch.context() as recording:
        recording.setattr(workflows.workflow, "patched", patched)
        result, history = await _run(acts, temporal_test_server_options)

    assert result.status == "COMPLETED"
    assert result.dataset_id == DATASET_ID
    assert _scheduled_activities(history) == [
        PREPARE,
        GENERATE,
        GENERATE,
        VALIDATE,
        CREATE_DATASET,
        FINALIZE,
    ]
    (validated,) = acts.validated
    assert validated.case_redis_keys == ["cases-track"]
    assert _failed_intents_markers(history) == 0

    # The unmodified workflow replays the recorded history.
    assert (await _replay(history)).replay_failure is None


def test_failed_intents_error_is_bounded():
    failures = [(str(i) * 100, "x" * 1000) for i in range(7)]

    error = failed_intents_error(failures, 9)

    reported = [f"{str(i) * 64}: {'x' * 200}" for i in range(5)]
    assert error == "Case generation failed for 7 of 9 intents: " + "; ".join(
        [*reported, "and 2 more"]
    )
