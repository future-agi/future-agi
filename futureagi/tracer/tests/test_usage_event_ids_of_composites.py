"""What the children of a composite evaluation bill in a task has an id, and keeps
it when the task runs again.

Each child bills itself in ``run_eval_func``, under the id of the step it is given.
Without a step its usage is lost when Redis does not take it, and a second try of
the task bills the same children again.
"""

import uuid
from types import SimpleNamespace

import pytest

# Break the tracer.utils.eval / model_hub.tasks import cycle for test-time
# imports, as in test_eval_credits_emit.py.
import model_hub.tasks  # noqa: F401
from evaluations.tests.activity_usage_support import ids_by_run, in_activity
from evaluations.usage_step import step_event_id
from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    UserEvalMetric,
)
from model_hub.tasks.composite_runner import CompositeEvaluationRunner
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.external_eval_config import ExternalEvalConfig, StatusChoices
from tracer.utils import eval as tracer_eval
from tracer.utils.external_eval import _execute_composite_on_external_platform

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]


@pytest.fixture
def children(monkeypatch):
    """What the children bill, as events. Only the evaluators are replaced."""
    billed: list = []

    def run_eval_func(config, mapping, template, org, **kwargs):
        event_id = step_event_id(kwargs.get("usage_step"))
        billed.append({"event_id": event_id} if event_id else {})
        return {"output": 1.0, "reason": "ok", "output_type": "score"}

    monkeypatch.setattr("model_hub.views.utils.evals.run_eval_func", run_eval_func)
    return billed


@pytest.fixture
def composite(organization, workspace):
    """A composite evaluation of two children."""

    def template(name, **fields):
        return EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            **fields,
        )

    parent = template(
        "composite",
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={},
    )
    for order, name in enumerate(("child-a", "child-b")):
        child = template(
            name,
            config={"output": "score", "eval_type_id": "DeterministicEvaluator"},
            output_type_normalized="percentage",
        )
        CompositeEvalChild.objects.create(parent=parent, child=child, order=order)
    return parent


def _assert_each_kept(ids, children_run):
    assert ids.first_try == ids.second_try
    every = ids.first_try | ids.scheduled_once_more | ids.new_run
    assert None not in every and len(every) == 3 * children_run
    assert ids.outside == {None}


@pytest.fixture
def configs(composite, custom_eval_config):
    def config(name):
        return CustomEvalConfig.objects.create(
            name=name,
            project=custom_eval_config.project,
            eval_template=composite,
            config={},
            mapping={"input": "input"},
            filters={},
        )

    return [config("one"), config("other")]


@pytest.fixture
def evaluate(trace, observation_span, trace_session, configs):
    def run(target, feedback_id=None, which=0):
        common = {"eval_task_id": None, "run_params": {}, "feedback_id": feedback_id}
        if target == "span":
            result = tracer_eval._execute_composite_on_span(
                observation_span.id,
                configs[which].id,
                observation_span=observation_span,
                **common,
            )
        elif target == "trace":
            result = tracer_eval._execute_composite_on_trace(
                trace=trace,
                anchor_span=observation_span,
                custom_eval_config=configs[which],
                **common,
            )
        else:
            result = tracer_eval._execute_composite_on_session(
                trace_session=trace_session,
                custom_eval_config=configs[which],
                **common,
            )
        assert not result.get("error")

    return run


@pytest.mark.parametrize("target", ["span", "trace", "session"])
def test_a_composite_on_traces(evaluate, children, target):
    _assert_each_kept(ids_by_run(lambda: evaluate(target), children), 2)


def test_other_composites_of_one_activity_never_share_an_id(evaluate, children):
    """A shared id would bill several evaluations as one."""

    def several():
        for target in ("span", "trace", "session"):
            evaluate(target)
            evaluate(target, which=1)
        evaluate("span", feedback_id=str(uuid.uuid4()))

    in_activity(several)
    ids = {event.get("event_id") for event in children}
    assert None not in ids
    assert len(ids) == len(children) == 14


def test_a_composite_stored_in_several_tags_runs_once_per_span(
    observation_span, configs, children, settings, monkeypatch
):
    """Its copies would share the ids, so all but one would run without being billed."""
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    # An activity called directly would close the connection of this test.
    monkeypatch.setattr(
        "tfc.temporal.drop_in.decorator.close_old_connections", lambda: None
    )
    tags = [
        {
            "type": "OBSERVATION_SPAN_TYPE",
            "value": observation_span.observation_type,
            "custom_eval_config_id": str(config.id),
        }
        for config in configs
    ]

    def run(eval_tags):
        children.clear()
        in_activity(
            lambda: tracer_eval.eval_observation_span_runner._original_func(
                observation_span.id, eval_tags
            )
        )
        return [event.get("event_id") for event in children]

    copies = run([tags[0]] * 10)
    assert len(copies) == 2  # the children of one run
    both = run(tags * 2)
    assert len(both) == 4
    assert None not in both and len(set(both)) == 4


@pytest.fixture
def cells(organization, workspace, user, composite):
    dataset = Dataset.objects.create(
        name="Composite", organization=organization, workspace=workspace
    )
    rows = [Row.objects.create(dataset=dataset, order=order) for order in range(2)]
    metrics = [
        UserEvalMetric.objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            template=composite,
            dataset=dataset,
            user=user,
            config={"mapping": {}},
        )
        for name in ("one", "other")
    ]
    return SimpleNamespace(rows=rows, metrics=metrics)


def test_a_composite_on_a_dataset(cells, children):
    """The first try makes the column of the results and the second one finds it."""

    def work():
        CompositeEvaluationRunner(str(cells.metrics[0].id)).run_prompt()

    _assert_each_kept(ids_by_run(work, children), 2 * len(cells.rows))


def test_other_cells_of_one_activity_never_share_an_id(cells, children):
    def work():
        for metric in cells.metrics:
            CompositeEvaluationRunner(str(metric.id)).run_prompt()

    in_activity(work)
    ids = {event.get("event_id") for event in children}
    assert None not in ids
    assert len(ids) == len(children) == 2 * 2 * len(cells.rows)


def test_a_composite_for_another_platform(
    user, workspace, composite, children, monkeypatch
):
    monkeypatch.setattr("tracer.utils.external_eval._send_eval_result", lambda *_: None)
    monkeypatch.setattr(
        "tracer.utils.external_eval._log_and_deduct_cost_for_external_eval",
        lambda *_, **__: None,
    )
    one, other = (
        ExternalEvalConfig.objects.create(
            organization=user.organization,
            workspace=workspace,
            eval_template=composite,
            name=name,
            config={},
            mapping={"input": "hello"},
            model="gpt-4o",
            platform="langfuse",
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "http://langfuse.test",
            },
            status=StatusChoices.PENDING,
        )
        for name in ("one", "other")
    )
    ids = ids_by_run(lambda: _execute_composite_on_external_platform(one), children)
    _assert_each_kept(ids, 2)
    children.clear()
    in_activity(lambda: _execute_composite_on_external_platform(other))
    assert {event.get("event_id") for event in children}.isdisjoint(
        ids.first_try | {None}
    )
