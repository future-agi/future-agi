"""Span, trace and session evals inherit the template's data_injection.

An attachment saved without a ``run_config.data_injection`` override must
hand the judge the context its template asks for (for example ``{{span.name}}``),
while an explicit attachment override still wins, as it does in the engine.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

# Breaks the tracer.utils.eval <-> model_hub.tasks import cycle, as in test_eval_task_runtime.py.
import model_hub.tasks  # noqa: F401
from evaluations.constants import AGENT_EVALUATOR_TYPE_ID

RUN_PARAMS = {"input": "hello", "output": "world"}
RUBRIC = "Pass only if {{span.name}} is checkout"


@pytest.fixture
def checkout_span(db, project, trace):
    """A span named ``checkout``."""
    from tracer.models.observation_span import ObservationSpan
    from tracer.tests._tdb_seed import seed_span

    span = ObservationSpan.objects.create(
        id="span_checkout_data_injection",
        project=project,
        trace=trace,
        name="checkout",
        observation_type="llm",
        input={"messages": [{"role": "user", "content": "Hello"}]},
        output={"choices": [{"message": {"content": "Hi there"}}]},
        status="OK",
    )
    seed_span(span)
    return span


def _span_context_template(eval_template):
    eval_template.config = {
        **(eval_template.config or {}),
        "eval_type_id": AGENT_EVALUATOR_TYPE_ID,
        "rule_prompt": RUBRIC,
        "data_injection": {"span_context": True},
    }
    eval_template.save(update_fields=["config"])


def _attach(custom_eval_config, config):
    custom_eval_config.config = config
    custom_eval_config.save(update_fields=["config"])


def _run_span_eval(span, custom_eval_config):
    from tracer.utils.eval import OBSERVE, _execute_evaluation

    _execute_evaluation(
        observation_span_id=span.id,
        custom_eval_config_id=custom_eval_config.id,
        eval_task_id=None,
        type=OBSERVE,
        run_params=dict(RUN_PARAMS),
        project_id=span.project_id,
    )


def _engine_inputs(stub_run_eval):
    assert stub_run_eval.requests, "the engine was never reached"
    return stub_run_eval.requests[-1].inputs


@pytest.mark.django_db
@pytest.mark.parametrize("attachment_config", [{}, {"run_config": {}}])
def test_span_eval_without_override_hands_the_template_span_context_to_the_judge(
    attachment_config,
    checkout_span,
    eval_template,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    _span_context_template(eval_template)
    _attach(custom_eval_config, attachment_config)

    _run_span_eval(checkout_span, custom_eval_config)

    span_context = _engine_inputs(stub_run_eval)["span_context"]
    assert span_context["name"] == "checkout"
    assert span_context["id"] == checkout_span.id


@pytest.mark.django_db
def test_span_eval_explicit_attachment_override_still_wins(
    checkout_span,
    eval_template,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    _span_context_template(eval_template)
    _attach(
        custom_eval_config,
        {"run_config": {"data_injection": {"span_context": False}}},
    )

    _run_span_eval(checkout_span, custom_eval_config)

    assert "span_context" not in _engine_inputs(stub_run_eval)


@pytest.mark.django_db
def test_trace_eval_without_override_hands_the_anchor_span_to_the_judge(
    checkout_span,
    trace,
    eval_template,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    from tracer.utils.eval import _execute_evaluation_for_trace

    _span_context_template(eval_template)
    _attach(custom_eval_config, {})

    _execute_evaluation_for_trace(
        trace=trace,
        anchor_span=checkout_span,
        custom_eval_config=custom_eval_config,
        eval_task_id=None,
        run_params=dict(RUN_PARAMS),
    )

    assert _engine_inputs(stub_run_eval)["span_context"]["name"] == "checkout"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("attachment", "template", "expected"),
    [
        pytest.param(None, {"span_context": True}, True, id="no-config"),
        pytest.param({}, {"spanContext": True}, True, id="legacy-template-key"),
        pytest.param({"run_config": None}, {"span_context": True}, True, id="null"),
        pytest.param(
            {"run_config": {"data_injection": {}}},
            {"span_context": True},
            False,
            id="explicit-empty-override",
        ),
        pytest.param(
            {"run_config": {"data_injection": {"span_context": True}}},
            {},
            True,
            id="override-on",
        ),
        pytest.param({}, None, False, id="nothing-set"),
    ],
)
def test_effective_data_injection_precedence(attachment, template, expected):
    from tracer.utils.eval import _effective_data_injection

    flags = _effective_data_injection(
        SimpleNamespace(config=attachment),
        SimpleNamespace(config={"data_injection": template}),
    )
    assert flags["span_context"] is expected
