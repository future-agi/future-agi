"""What the evaluation of a dataset row is counted as, and that a task which
Temporal runs again does not bill the rows it had finished a second time."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from evaluations.tests.activity_usage_support import ids_by_run
from evaluations.usage_step import scheduled_activity
from model_hub.models.develop_dataset import Row
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.tasks.composite_runner import CompositeEvaluationRunner
from model_hub.tests import test_composite_wiring_phase_b as composite_tests
from model_hub.views.eval_runner import EvaluationRunner
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = pytest.mark.requires_ee

child_a = composite_tests.child_a
child_b = composite_tests.child_b
composite_parent = composite_tests.composite_parent
dataset = composite_tests.dataset
input_column = composite_tests.input_column
row = composite_tests.row
composite_metric = composite_tests.composite_metric


@pytest.fixture
def events(monkeypatch):
    seen = []
    config = Mock()
    config.get_eval_per_run_fee.return_value = 0.0005
    config.calculate_ai_credits.side_effect = lambda usd: float(usd) * 100
    monkeypatch.setattr("ee.usage.services.config.BillingConfig.get", lambda: config)
    monkeypatch.setattr("ee.usage.services.emitter.emit", seen.append)
    return seen


def _log_row():
    """The row a call is logged in: a new one each time."""
    return SimpleNamespace(
        log_id=uuid.uuid4(),
        config="{}",
        status=APICallStatusChoices.PROCESSING.value,
        input_token_count=0,
        save=MagicMock(),
    )


# --- one evaluator ------------------------------------------------------------


def _cell_runner(**template):
    run = EvaluationRunner.__new__(EvaluationRunner)
    run.user_eval_metric_id = "metric-1"
    run.user_eval_metric = SimpleNamespace(
        id="metric-1",
        model="turing_large",
        config=None,
        template=SimpleNamespace(id="template-1"),
        organization=SimpleNamespace(id="org-1"),
    )
    run.organization_id = "org-1"
    run.eval_template = SimpleNamespace(
        **{"name": "a check", "eval_type": "llm", "config": {}, "model": None}
        | template
    )
    run.source = "dataset"
    run.source_id = "dataset-1"
    run.replace_column_id = "column-1"
    run.usage_column_id = "column-1"
    return run


def test_a_jev_cell_is_billed_once_when_its_task_runs_again(events):
    from ee.jev.tests.test_metering import instance

    # Ids of this test alone: the charge of a Jev run is remembered in Redis.
    rows = [SimpleNamespace(id=uuid.uuid4()) for _ in range(2)]

    def evaluate():
        run = _cell_runner()
        run.usage_scope = scheduled_activity()
        for one in rows:
            run._emit_cell_usage(instance(), _log_row(), one)
        # Only the answer is charged, not the attempt that failed before it.
        events[:] = [event for event in events if event.amount]

    ids = ids_by_run(evaluate, events)

    assert len(ids.first_try) == len(rows)
    assert ids.second_try == ids.first_try
    assert ids.new_run.isdisjoint(ids.first_try)
    assert ids.scheduled_once_more.isdisjoint(ids.first_try)
    # Without a known task each logged call is its own.
    assert len(ids.outside) == len(rows)
    assert ids.outside.isdisjoint(ids.first_try)


def _cell_event(events, evaluator=None, **template):
    evaluator = evaluator or SimpleNamespace(cost={}, token_usage={})
    _cell_runner(**template)._emit_cell_usage(
        evaluator, _log_row(), SimpleNamespace(id="row-1")
    )
    [event] = events
    return event


class CustomCodeEval:
    cost: dict = {}
    token_usage: dict = {}


@pytest.mark.parametrize(
    ("template", "evaluator"),
    [
        ({"config": {"function_eval": True}}, None),
        ({"config": {"eval_type_id": "CustomCodeEval"}}, None),
        ({}, CustomCodeEval()),
    ],
    ids=["made-from-a-function", "eval-type-id", "evaluator"],
)
def test_a_function_eval_of_a_row_is_a_code_check(events, template, evaluator):
    event = _cell_event(events, evaluator, **template)

    assert event.event_type == "code_evaluator"
    assert event.amount == 1
    assert event.properties["unit"] == "check"


def test_a_judge_named_like_a_check_stays_a_judge_run(events):
    event = _cell_event(
        events, name="contains", config={"eval_type_id": "CustomPromptEvaluator"}
    )

    assert event.event_type == "turing_large_evaluator"
    assert event.amount == 1
    assert event.properties["unit"] == "run"


# --- a composite --------------------------------------------------------------


@pytest.fixture
def judge():
    """The children run for real up to the judge's own answer."""
    from model_hub.views.utils import evals

    result = {
        "data": {"input": "hello"},
        "failure": None,
        "reason": "ok",
        "runtime": 1,
        "model": "turing_large",
        "metrics": None,
        "metadata": {},
    }
    evaluator = SimpleNamespace(
        cost={"total_cost": 0.01},
        token_usage={},
        run=lambda **_kwargs: SimpleNamespace(eval_results=[dict(result)]),
    )
    with (
        patch.object(
            evals, "log_and_deduct_cost_for_api_request", lambda **_kw: _log_row()
        ),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch.object(EvaluationRunner, "_create_eval_instance", return_value=evaluator),
        patch.object(EvaluationRunner, "map_fields", return_value={"input": "hello"}),
        patch.object(EvaluationRunner, "format_output", return_value=0.7),
    ):
        yield


@pytest.mark.django_db
def test_the_children_of_a_composite_are_billed_once_when_its_task_runs_again(
    events, judge, composite_metric, row, dataset
):
    Row.objects.create(dataset=dataset, order=1)
    children = 2 * 2  # two rows, two children

    ids = ids_by_run(
        lambda: CompositeEvaluationRunner(composite_metric.id).run_prompt(), events
    )

    assert None not in ids.first_try
    assert len(ids.first_try) == children
    assert ids.second_try == ids.first_try
    for another in (ids.new_run, ids.scheduled_once_more):
        assert len(another) == children
        assert another.isdisjoint(ids.first_try)
    # Without a known task an event gets a new id, as before.
    assert ids.outside == {None}


@pytest.mark.django_db
def test_two_metrics_of_one_composite_are_billed_apart(
    events, judge, composite_metric, row
):
    other = UserEvalMetric.objects.create(
        name="the same composite again",
        organization=composite_metric.organization,
        workspace=composite_metric.workspace,
        template=composite_metric.template,
        dataset=composite_metric.dataset,
        user=composite_metric.user,
        config=composite_metric.config,
    )

    def evaluate():
        for metric in (composite_metric, other):
            CompositeEvaluationRunner(metric.id).run_prompt()

    ids = ids_by_run(evaluate, events)

    assert None not in ids.first_try
    assert len(ids.first_try) == 2 * 2  # two metrics, two children
