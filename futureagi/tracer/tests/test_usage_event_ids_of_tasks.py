"""Usage that a tracer task reports has an id, and keeps it when the task runs again.

An event without one is lost when Redis does not take it, and a second try of
the task would bill the same work again.
"""

from dataclasses import replace
from types import SimpleNamespace

import pytest

# Break the tracer.utils.eval / model_hub.tasks import cycle for test-time
# imports, as in test_eval_credits_emit.py.
import model_hub.tasks  # noqa: F401
from evaluations.tests.activity_usage_support import given_ids, ids_by_run, in_activity
from evaluations.tests.usage_step_support import jev_evaluator
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.external_eval_config import ExternalEvalConfig, StatusChoices
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.utils.external_eval import _emit_external_eval_usage
from tracer.utils.trace_scanner import _emit_scanner_billing

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

SOURCES = {"tracer", "tracer_composite", "feedback", "trace_scanner"}


@pytest.fixture
def events(monkeypatch):
    """The usage events of the work itself, without those for stored bytes."""
    seen: list = []
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event: event.properties.get("source") in SOURCES and seen.append(event),
    )
    return seen


@pytest.fixture
def observation_span(project, trace, settings):
    """A span kept in Postgres alone: where it is read from has no part in the
    ids, so these tests need no ClickHouse."""
    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    return ObservationSpan.objects.create(
        id="span-of-the-usage-ids",
        project=project,
        trace=trace,
        name="Test span",
        observation_type="llm",
        input={"prompt": "hello"},
        output={"answer": "world"},
    )


@pytest.fixture
def evaluate(
    trace,
    observation_span,
    trace_session,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    """Evaluates a span, a trace or a session, whose earlier result is gone: a
    task that ends between its usage event and its result runs again."""
    from tracer.utils import eval as tracer_eval

    params = {"input": "hello", "output": "world", "text": "[1]"}

    def run(target, feedback_id=None, evaluation=custom_eval_config):
        EvalLogger.objects.filter(custom_eval_config=evaluation).delete()
        common = {
            "eval_task_id": None,
            "run_params": params,
            "feedback_id": feedback_id,
        }
        if target == "span":
            tracer_eval._execute_evaluation(
                observation_span_id=observation_span.id,
                custom_eval_config_id=evaluation.id,
                type=tracer_eval.OBSERVE,
                project_id=observation_span.project_id,
                **common,
            )
        elif target == "trace":
            tracer_eval._execute_evaluation_for_trace(
                trace=trace,
                anchor_span=observation_span,
                custom_eval_config=evaluation,
                **common,
            )
        else:
            tracer_eval._execute_evaluation_for_session(
                trace_session=trace_session,
                custom_eval_config=evaluation,
                **common,
            )

    return run


@pytest.mark.parametrize("target", ["span", "trace", "session"])
def test_an_evaluation(evaluate, events, target):
    ids = ids_by_run(lambda: evaluate(target), events)
    assert ids.first_try == ids.second_try
    assert len(ids.first_try | ids.scheduled_once_more | ids.new_run) == 3
    assert None not in ids.first_try | ids.scheduled_once_more | ids.new_run
    assert ids.outside == {None}


def test_other_evaluations_of_one_activity_never_share_an_id(
    evaluate, custom_eval_config, events
):
    """A shared id would bill several evaluations as one."""
    another = CustomEvalConfig.objects.create(
        name="Another evaluation",
        project=custom_eval_config.project,
        eval_template=custom_eval_config.eval_template,
        config=custom_eval_config.config,
        mapping=custom_eval_config.mapping,
        filters={},
    )

    def several():
        for target in ("span", "trace", "session"):
            evaluate(target)
            evaluate(target, evaluation=another)
        evaluate("span", feedback_id="5b5b3f0e-6d5b-4bb7-9b57-5a3f4d9f2f10")

    in_activity(several)
    ids = given_ids(events)
    assert None not in ids
    assert len(ids) == len(events) == 7


@pytest.fixture
def composite(custom_eval_config, organization, workspace):
    """An evaluation by a composite of two checks."""

    def template(name, **fields):
        return EvalTemplate.objects.create(
            name=name, organization=organization, workspace=workspace, **fields
        )

    parent = template("both-checks", template_type="composite", config={})
    for order, name in enumerate(("first-check", "second-check")):
        child = template(
            name,
            eval_type="code",
            config={
                "eval_type_id": "IsJson",
                "output": "Pass/Fail",
                "required_keys": ["text"],
                "config": {},
            },
        )
        CompositeEvalChild.objects.create(
            parent=parent, child=child, order=order, weight=1.0, config={}
        )
    return CustomEvalConfig.objects.create(
        name="Composite evaluation",
        project=custom_eval_config.project,
        eval_template=parent,
        config={},
        mapping=custom_eval_config.mapping,
        filters={},
    )


@pytest.mark.parametrize("target", ["span", "trace", "session"])
def test_the_children_of_a_composite(evaluate, composite, events, target):
    """A second try runs every child again, also those that had finished."""
    ids = ids_by_run(lambda: evaluate(target, evaluation=composite), events)
    assert len(events) == 2
    assert ids.first_try == ids.second_try
    assert None not in ids.first_try | ids.scheduled_once_more | ids.new_run
    assert len(ids.first_try | ids.scheduled_once_more | ids.new_run) == 6
    assert ids.outside == {None}


def test_composites_of_one_activity_never_share_an_id(evaluate, composite, events):
    def several():
        for target in ("span", "trace", "session"):
            evaluate(target, evaluation=composite)
        evaluate(
            "span",
            feedback_id="5b5b3f0e-6d5b-4bb7-9b57-5a3f4d9f2f10",
            evaluation=composite,
        )

    in_activity(several)
    ids = given_ids(events)
    assert None not in ids
    assert len(ids) == len(events) == 8


@pytest.fixture
def jev_charges(monkeypatch, stub_run_eval):
    """What the Jev evaluations charged, as (event id, credits)."""
    from evaluations import engine

    run_eval = engine.run_eval
    monkeypatch.setattr(
        "evaluations.engine.run_eval",
        lambda request: replace(run_eval(request), evaluator=jev_evaluator()),
    )
    charges: list = []
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event: (
            event.event_type == "jev_evaluator"
            and event.amount
            and charges.append((event.event_id, event.amount))
        ),
    )
    return charges


@pytest.mark.parametrize("target", ["span", "trace", "session"])
def test_a_jev_evaluation(evaluate, jev_charges, target):
    """Each try logs a row of its own, which must not make it another charge."""
    in_activity(lambda: evaluate(target))
    in_activity(lambda: evaluate(target), attempt=2)
    first, second = jev_charges
    assert first == second
    in_activity(lambda: evaluate(target), activity_id="activity-2")
    in_activity(lambda: evaluate(target), run="run-2")
    # Outside an activity each run is known by its row.
    evaluate(target)
    evaluate(target)
    assert len({event_id for event_id, _ in jev_charges}) == 5
    assert len(jev_charges) == 6


def _scan(project, *trace_ids):
    scanner = SimpleNamespace(
        total_cost_usd=0.01,
        token_usage={},
        model_config=SimpleNamespace(model_name="scan-model"),
    )
    results = [SimpleNamespace(trace_id=trace_id, issues=[]) for trace_id in trace_ids]
    _emit_scanner_billing(scanner, str(project.id), results, list(trace_ids))


def test_a_scan_of_traces(project, events):
    ids = ids_by_run(lambda: _scan(project, "trace-1", "trace-2"), events)
    assert ids.first_try == ids.second_try
    assert len(ids.first_try | ids.scheduled_once_more | ids.new_run) == 3
    assert None not in ids.first_try | ids.scheduled_once_more | ids.new_run
    assert ids.outside == {None}
    assert events
    assert all(
        event.properties["workspace_id"] == str(project.workspace_id)
        for event in events
    )


def test_a_second_try_that_scans_the_traces_that_are_left(project, events):
    """What the first try has stored is left out, so it is another scan."""
    in_activity(lambda: _scan(project, "trace-1", "trace-2"))
    in_activity(lambda: _scan(project, "trace-2", "trace-1"), attempt=2)
    in_activity(lambda: _scan(project, "trace-2"), attempt=2)
    both, both_again, rest = (event.event_id for event in events)
    assert both == both_again != rest


def test_an_evaluation_for_another_platform(user, workspace, eval_template, events):
    def config(name):
        return ExternalEvalConfig.objects.create(
            organization=user.organization,
            workspace=workspace,
            eval_template=eval_template,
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

    one, other = config("one"), config("other")
    ids = ids_by_run(lambda: _emit_external_eval_usage(one), events)
    assert ids.first_try == ids.second_try
    assert len(ids.first_try | ids.scheduled_once_more | ids.new_run) == 3
    assert None not in ids.first_try | ids.scheduled_once_more | ids.new_run
    assert ids.outside == {None}
    events.clear()
    in_activity(lambda: _emit_external_eval_usage(other))
    assert {event.event_id for event in events}.isdisjoint(ids.first_try)
