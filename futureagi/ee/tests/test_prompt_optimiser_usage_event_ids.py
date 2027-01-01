"""An eval of a prompt optimiser's scenario is billed once, also when Temporal
runs the scenario again."""

import importlib.util
import json
import sys
from unittest.mock import MagicMock

import pytest

from evaluations.tests.activity_usage_support import given_ids, ids_by_run, in_activity
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import RunTest, SimulateEvalConfig

# The evals run in threads, which see only what is committed.
pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_ee]

PROMPT = "Be helpful"


@pytest.fixture(autouse=True)
def optimiser_extras(monkeypatch):
    """The search libraries are an optional extra, and no eval here uses them."""
    for name in ("optuna", "gepa"):
        if name not in sys.modules and importlib.util.find_spec(name) is None:
            monkeypatch.setitem(sys.modules, name, MagicMock())
            if name == "gepa":
                monkeypatch.setitem(sys.modules, "gepa.optimize_anything", MagicMock())


@pytest.fixture
def events(monkeypatch):
    seen: list = []
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event: (
            event.properties.get("source") == "fix_your_agent" and seen.append(event)
        ),
    )
    return seen


@pytest.fixture
def eval_configs(organization, workspace):
    """Two checks that run for real."""
    run_test = RunTest.no_workspace_objects.create(
        name="Optimised run", organization=organization, workspace=workspace
    )
    return [
        SimulateEvalConfig.no_workspace_objects.create(
            name=name,
            eval_template=EvalTemplate.no_workspace_objects.create(
                name=name,
                organization=organization,
                workspace=workspace,
                eval_type="code",
                config={
                    "eval_type_id": "IsJson",
                    "output": "Pass/Fail",
                    "required_keys": ["text"],
                    "config": {},
                },
            ),
            run_test=run_test,
            mapping={"text": "transcript"},
            config={},
        )
        for name in ("first-check", "second-check")
    ]


def _scenario(call="call-1", prompt=PROMPT):
    return {
        "call_execution_id": call,
        "agent_prompt": prompt,
        "existing_transcript": '{"agent": "hi"}',
    }


@pytest.fixture
def evaluate_scenario(eval_configs, organization, workspace):
    """The scenario task, handed what Temporal hands it."""
    from tfc.temporal.agent_prompt_optimiser import eval_activities as tasks

    def run(**scenario):
        config = tasks.serialize_evaluator_config(
            eval_configs=eval_configs,
            issues=[],
            use_synthetic=False,
            initial_agent_prompt=scenario.get("prompt", PROMPT),
            organization=organization,
            workspace=workspace,
        )
        result = tasks.evaluate_scenario_task._original_func(
            json.loads(json.dumps(_scenario(**scenario))),
            json.loads(json.dumps(config)),
        )
        assert result["score"] == 1.0, result

    return run


def test_a_scenario_that_runs_again(evaluate_scenario, events):
    ids = ids_by_run(evaluate_scenario, events)
    assert len(events) == 2
    assert ids.first_try == ids.second_try
    assert None not in ids.first_try | ids.scheduled_once_more | ids.new_run
    assert len(ids.first_try | ids.scheduled_once_more | ids.new_run) == 6
    assert ids.outside == {None}


def test_other_scenarios_and_prompts_never_share_an_id(evaluate_scenario, events):
    def several():
        evaluate_scenario()
        evaluate_scenario(call="call-2")
        evaluate_scenario(prompt="Be brief")

    in_activity(several)
    ids = given_ids(events)
    assert None not in ids
    assert len(ids) == len(events) == 6


def test_only_a_scenario_of_its_own_activity_is_billed_once(
    evaluate_scenario, eval_configs, organization, workspace, events
):
    """An optimiser scores its best prompts again in each round: other work, in
    the same activity, with nothing to tell it apart by. A scenario task that
    runs again does the same work."""
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator

    evaluator = SimulationEvaluator(
        user_eval_configs=eval_configs,
        use_synthetic=False,
        initial_agent_prompt=PROMPT,
        organization=organization,
        workspace=workspace,
    )

    def billed(work):
        events.clear()
        work()
        assert len(events) == 4
        return len({event.event_id for event in events})

    def two_rounds():
        evaluator.evaluate([_scenario()])
        evaluator.evaluate([_scenario()])

    def two_tries():
        in_activity(evaluate_scenario)
        in_activity(evaluate_scenario, attempt=2)

    assert billed(lambda: in_activity(two_rounds)) == 4
    assert billed(two_tries) == 2
