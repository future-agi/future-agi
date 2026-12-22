"""A usage-check outage is retried where nothing has been written, and ends the scenario.

The dataset and script scenario activities check the usage limit before they
write anything, so an outage of a store the check reads fails the attempt and
Temporal retries it. When the retries run out, their workflows mark the scenario
FAILED, so it never stays in progress with nothing working on it. Preparing a
graph scenario no longer drops a branch because the check could not run.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from temporalio.client import WorkflowHistory
from temporalio.exceptions import ActivityError, CancelledError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

from model_hub.models.choices import StatusType
from simulate.models import Scenarios
from simulate.tests.test_usage_precheck import (
    _allow,
    _install_usage_modules,
    _refuse,
)
from tfc.temporal.simulate import activities, workflows
from tfc.temporal.simulate.types import (
    CreateDatasetScenarioWorkflowInput,
    CreateScriptScenarioWorkflowInput,
    FailUnfinishedScenarioInput,
)
from tfc.temporal.simulate.usage_precheck import UsageCheckUnavailable

FIXTURES = (
    Path(__file__).parents[2] / "tfc" / "temporal" / "simulate" / "tests" / "fixtures"
)


@pytest.fixture(autouse=True)
def async_guard_on(monkeypatch):
    """Other test files set this switch when they are imported; these tests need it off."""
    monkeypatch.delenv("DJANGO_ALLOW_ASYNC_UNSAFE", raising=False)


def _run_activity(fn, activity_input):
    return asyncio.run(ActivityEnvironment().run(fn, activity_input))


def _outage(*_):
    raise RedisConnectionError("redis is down")


@pytest.fixture
def scenario(organization, workspace):
    return Scenarios.objects.create(
        name="Scenario being created",
        source="source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        status=StatusType.PROCESSING.value,
    )


# ---------------------------------------------------------------------------
# The activities retry an outage and still return FAILED for a refusal
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestTheCreationActivities:
    @pytest.fixture
    def dataset_input(self, user, scenario):
        return CreateDatasetScenarioWorkflowInput(
            user_id=str(user.id), validated_data={}, scenario_id=str(scenario.id)
        )

    @pytest.fixture
    def script_input(self, scenario):
        return CreateScriptScenarioWorkflowInput(
            validated_data={}, scenario_id=str(scenario.id)
        )

    @pytest.fixture(autouse=True)
    def ee_modules(self, monkeypatch):
        """Stand in for the enterprise agents, whether or not ee/ is present."""
        agent = ModuleType("ee.agenthub.scenario_graph.enhanced_scenarios_agent")
        agent.EnhancedScenariosAgent = MagicMock()
        generator = ModuleType("ee.agenthub.scenario_graph.graph_generator")
        generator.ConversationGraphGenerator = MagicMock()
        for name, module in (
            ("ee.agenthub.scenario_graph.enhanced_scenarios_agent", agent),
            ("ee.agenthub.scenario_graph.graph_generator", generator),
        ):
            monkeypatch.setitem(sys.modules, name, module)
        monkeypatch.setattr(
            activities, "_resolve_scenario_agent", MagicMock(return_value=MagicMock())
        )

    def test_the_dataset_activity_fails_the_attempt_on_an_outage(
        self, monkeypatch, dataset_input, scenario
    ):
        _install_usage_modules(monkeypatch, _outage)

        with pytest.raises(UsageCheckUnavailable):
            _run_activity(activities.create_dataset_scenario_activity, dataset_input)

        # Left for the retry: the workflow ends it only once the retries are used up
        scenario.refresh_from_db()
        assert scenario.status == StatusType.PROCESSING.value

    def test_the_script_activity_fails_the_attempt_on_an_outage(
        self, monkeypatch, script_input, scenario
    ):
        _install_usage_modules(monkeypatch, _outage)

        with pytest.raises(UsageCheckUnavailable):
            _run_activity(activities.create_script_scenario_activity, script_input)

        scenario.refresh_from_db()
        assert scenario.status == StatusType.PROCESSING.value

    def test_the_dataset_activity_over_the_limit_still_comes_back_failed(
        self, monkeypatch, dataset_input, scenario
    ):
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Plan limit reached"))

        result = _run_activity(
            activities.create_dataset_scenario_activity, dataset_input
        )

        assert result.status == "FAILED"
        assert "Plan limit reached" in result.error
        scenario.refresh_from_db()
        assert scenario.status == StatusType.FAILED.value

    def test_the_script_activity_over_the_limit_still_comes_back_failed(
        self, monkeypatch, script_input, scenario
    ):
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Plan limit reached"))

        result = _run_activity(activities.create_script_scenario_activity, script_input)

        assert result.status == "FAILED"
        assert "Plan limit reached" in result.error
        scenario.refresh_from_db()
        assert scenario.status == StatusType.FAILED.value


# ---------------------------------------------------------------------------
# The cleanup activity
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestTheCleanupActivity:
    @pytest.mark.parametrize(
        "status", [StatusType.PROCESSING.value, StatusType.RUNNING.value]
    )
    def test_it_fails_a_scenario_still_being_created(self, scenario, status):
        Scenarios.objects.filter(id=scenario.id).update(status=status)

        _run_activity(
            activities.fail_unfinished_scenario_activity,
            FailUnfinishedScenarioInput(scenario_id=str(scenario.id)),
        )

        scenario.refresh_from_db()
        assert scenario.status == StatusType.FAILED.value

    @pytest.mark.parametrize(
        "status", [StatusType.COMPLETED.value, StatusType.FAILED.value]
    )
    def test_it_leaves_a_scenario_that_has_ended(self, scenario, status):
        Scenarios.objects.filter(id=scenario.id).update(status=status)

        _run_activity(
            activities.fail_unfinished_scenario_activity,
            FailUnfinishedScenarioInput(scenario_id=str(scenario.id)),
        )

        scenario.refresh_from_db()
        assert scenario.status == status

    def test_it_is_registered_with_the_worker(self):
        assert activities.fail_unfinished_scenario_activity in activities.ALL_ACTIVITIES
        assert "fail_unfinished_scenario_activity" in activities.__all__


# ---------------------------------------------------------------------------
# The workflows end the scenario once the activity has failed for good
# ---------------------------------------------------------------------------

KINDS = {
    "dataset": (
        workflows.CreateDatasetScenarioWorkflow,
        "create_dataset_scenario_activity",
        CreateDatasetScenarioWorkflowInput(
            user_id="user-1", validated_data={}, scenario_id="scenario-1"
        ),
    ),
    "script": (
        workflows.CreateScriptScenarioWorkflow,
        "create_script_scenario_activity",
        CreateScriptScenarioWorkflowInput(validated_data={}, scenario_id="scenario-1"),
    ),
}


def _run_workflow(kind, execute_activity, patched=True):
    workflow_class, _name, workflow_input = KINDS[kind]
    with (
        patch.object(workflows.workflow, "execute_activity", execute_activity),
        patch.object(workflows.workflow, "patched", return_value=patched),
    ):
        return asyncio.run(workflow_class().run(workflow_input))


def _activity_error():
    return ActivityError(
        "cleanup failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="fail_unfinished_scenario_activity",
        activity_id="2",
        retry_state=None,
    )


@pytest.mark.parametrize("kind", ["dataset", "script"])
class TestTheCreationWorkflows:
    def test_a_failed_activity_is_followed_by_the_cleanup_and_the_same_error(
        self, kind
    ):
        calls = []

        async def execute_activity(name, activity_input, **kwargs):
            calls.append((name, activity_input, kwargs))
            if name == KINDS[kind][1]:
                raise RuntimeError("redis is down")

        with pytest.raises(RuntimeError, match="redis is down"):
            _run_workflow(kind, execute_activity)

        assert [c[0] for c in calls] == [
            KINDS[kind][1],
            "fail_unfinished_scenario_activity",
        ]
        assert calls[1][1].scenario_id == "scenario-1"
        assert calls[1][2]["start_to_close_timeout"].total_seconds() == 120
        # The activity's own retries are unchanged and happen before the cleanup
        assert calls[0][2]["retry_policy"].maximum_attempts == 3

    def test_a_workflow_that_succeeds_runs_no_cleanup(self, kind):
        execute_activity = AsyncMock(
            return_value=SimpleNamespace(status="COMPLETED", scenario_id="scenario-1")
        )

        result = _run_workflow(kind, execute_activity)

        assert result.status == "COMPLETED"
        assert [c.args[0] for c in execute_activity.await_args_list] == [KINDS[kind][1]]

    def test_a_cleanup_that_fails_does_not_replace_the_activitys_error(self, kind):
        async def execute_activity(name, activity_input, **kwargs):
            if name == KINDS[kind][1]:
                raise RuntimeError("redis is down")
            raise _activity_error()

        with pytest.raises(RuntimeError, match="redis is down"):
            _run_workflow(kind, execute_activity)

    def test_a_run_started_before_the_cleanup_existed_replays_as_it_did(self, kind):
        execute_activity = AsyncMock(side_effect=RuntimeError("redis is down"))

        with pytest.raises(RuntimeError, match="redis is down"):
            _run_workflow(kind, execute_activity, patched=False)

        assert execute_activity.await_count == 1


def _cancelled_activity_error():
    """What the workflow sees when its activity is cancelled between retries."""
    error = ActivityError(
        "activity cancelled",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="create_scenario_activity",
        activity_id="1",
        retry_state=None,
    )
    error.__cause__ = CancelledError("activity cancelled")
    return error


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["dataset", "script"])
def test_a_cancelled_creation_ends_the_scenario_failed(kind, scenario):
    """A cancel arrives as an ActivityError with a CancelledError cause.

    The workflow catches it like any failed activity, runs the cleanup once, and
    raises the cancel's error, so a cancelled creation is not left in progress.
    """
    scenario_id = str(scenario.id)
    workflow_class, activity_name, workflow_input = KINDS[kind]
    workflow_input = type(workflow_input)(
        **{**workflow_input.__dict__, "scenario_id": scenario_id}
    )
    cancelled = _cancelled_activity_error()
    cleanups = []

    async def execute_activity(name, activity_input, **kwargs):
        if name == activity_name:
            raise cancelled
        assert name == "fail_unfinished_scenario_activity"
        cleanups.append(activity_input.scenario_id)
        await asyncio.to_thread(activities._fail_unfinished_scenario, scenario_id)

    async def run():
        with (
            patch.object(workflows.workflow, "execute_activity", execute_activity),
            patch.object(workflows.workflow, "patched", return_value=True),
        ):
            return await workflow_class().run(workflow_input)

    with pytest.raises(ActivityError) as raised:
        asyncio.run(run())

    assert raised.value is cancelled
    assert cleanups == [scenario_id]
    scenario.refresh_from_db()
    assert scenario.status == StatusType.FAILED.value


@pytest.mark.parametrize(
    "fixture",
    [
        "create-dataset-failed-dev.json",
        "create-dataset-completed-dev.json",
        "create-script-failed-dev.json",
        "create-script-completed-dev.json",
    ],
)
async def test_replays_a_history_recorded_before_the_cleanup_step(fixture):
    """Recorded by running the workflow code on dev, over a fake activity."""
    history = WorkflowHistory.from_json(
        "recorded-on-dev", (FIXTURES / fixture).read_text()
    )
    workflow_class = (
        workflows.CreateDatasetScenarioWorkflow
        if "dataset" in fixture
        else workflows.CreateScriptScenarioWorkflow
    )

    await Replayer(
        workflows=[workflow_class], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(history)


# ---------------------------------------------------------------------------
# Preparing a graph scenario: an outage is not a failed branch, and no retry
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestPreparingAScenario:
    @pytest.fixture
    def pipeline(self, monkeypatch, scenario):
        """The steps around the per-branch loop, replaced by fixed answers."""
        monkeypatch.setattr(
            activities,
            "_setup_graph_scenario_sync",
            lambda *_: {
                "status": "COMPLETED",
                "graph_id": "graph-1",
                "agent_context": {"organization_id": str(scenario.organization_id)},
                "agent_definition_data": {},
                "no_of_rows": 2,
            },
        )
        monkeypatch.setattr(
            activities, "_extract_intents_sync", lambda *_, **__: {"intent_dict": {}}
        )
        monkeypatch.setattr(
            activities,
            "_get_branches_sync",
            lambda *_: {
                "status": "COMPLETED",
                "branches": [{"n": 0}, {"n": 1}, {"n": 2}],
            },
        )
        monkeypatch.setattr(
            activities,
            "_select_branches_sync",
            lambda metadata, *_: {
                "status": "COMPLETED",
                "selected_metadata": metadata,
                "branch_metadata_lookup": {},
            },
        )
        _install_usage_modules(monkeypatch, lambda *_: _allow())

    def _branch(self, fail_on):
        def process(branch, *_, **__):
            if branch["n"] == fail_on:
                raise UsageCheckUnavailable("the usage check could not run")
            return {"status": "COMPLETED", "branch_metadata": {"n": branch["n"]}}

        return process

    def test_an_outage_in_one_branch_comes_back_failed_and_is_not_retried(
        self, monkeypatch, pipeline, scenario
    ):
        """Setup has generated the graph by then, so a retry would generate it again."""
        monkeypatch.setattr(activities, "_process_single_branch_sync", self._branch(1))

        result = activities._prepare_scenario_sync(str(scenario.id), {})

        assert result["status"] == "FAILED"
        assert "the usage check could not run" in result["error"]
        assert "selected_metadata" not in result

    def test_a_branch_that_fails_for_its_own_reason_is_still_dropped(
        self, monkeypatch, pipeline, scenario
    ):
        def process(branch, *_, **__):
            if branch["n"] == 1:
                raise ValueError("this branch cannot be processed")
            return {"status": "COMPLETED", "branch_metadata": {"n": branch["n"]}}

        monkeypatch.setattr(activities, "_process_single_branch_sync", process)

        result = activities._prepare_scenario_sync(str(scenario.id), {})

        assert result["status"] == "COMPLETED"
        assert sorted(m["n"] for m in result["selected_metadata"]) == [0, 2]

    def test_a_branch_processing_step_hit_by_an_outage_raises_and_is_not_failed(
        self, monkeypatch
    ):
        graph_generator = ModuleType("ee.agenthub.scenario_graph.graph_generator")
        graph_generator.ConversationGraphGenerator = MagicMock()
        branch_metadata = ModuleType(
            "ee.agenthub.scenario_graph.services.branch_metadata"
        )
        branch_metadata.create_branch_metadata_dict = MagicMock()
        monkeypatch.setitem(
            sys.modules, "ee.agenthub.scenario_graph.graph_generator", graph_generator
        )
        monkeypatch.setitem(
            sys.modules,
            "ee.agenthub.scenario_graph.services.branch_metadata",
            branch_metadata,
        )
        _install_usage_modules(monkeypatch, _outage)

        with pytest.raises(UsageCheckUnavailable):
            activities._process_single_branch_sync(
                {"n": 0}, "graph-1", {"organization_id": "org-1"}, "voice"
            )
