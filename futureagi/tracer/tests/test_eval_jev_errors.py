"""A failed Jev run on a span, trace or session records the fixed text for its
typed code: never the bare code, never the key or TypeSafe's response body."""

from __future__ import annotations

import pytest

# Breaks the tracer.utils.eval <-> model_hub.tasks import cycle, as in test_eval_task_runtime.py.
import model_hub.tasks  # noqa: F401
from tracer.models.observation_span import EvalLogger

pytestmark = pytest.mark.requires_ee

RUN_PARAMS = {"input": "hello", "output": "world"}
KEY_INVALID = (
    "TypeSafe rejected the API key saved under Settings → AI Providers. "
    "Update the key and try again."
)


@pytest.fixture
def observation_span(db, project, trace):
    """The span the eval reads, from Postgres (the default read source) only:
    nothing here needs it in ClickHouse."""
    from tracer.models.observation_span import ObservationSpan

    return ObservationSpan.objects.create(
        id="span_jev_errors",
        project=project,
        trace=trace,
        name="Test Span",
        observation_type="llm",
        input={"messages": [{"role": "user", "content": "Hello"}]},
        output={"choices": [{"message": {"content": "Hi there"}}]},
        status="OK",
    )


@pytest.fixture
def rejected_key(monkeypatch):
    from ee.jev.client import JevGatewayError

    def _reject(_request):
        error = JevGatewayError("JEV_KEY_INVALID")
        error.args = ("org-key-CANARY upstream body",)
        raise error

    monkeypatch.setattr("evaluations.engine.run_eval", _reject, raising=False)
    monkeypatch.setattr("evaluations.engine.runner.run_eval", _reject, raising=False)


def _run_span(observation_span, custom_eval_config, **_):
    from tracer.utils.eval import OBSERVE, _execute_evaluation

    _execute_evaluation(
        observation_span_id=observation_span.id,
        custom_eval_config_id=custom_eval_config.id,
        eval_task_id=None,
        type=OBSERVE,
        run_params=dict(RUN_PARAMS),
        project_id=observation_span.project_id,
    )


def _run_trace(observation_span, custom_eval_config, trace, **_):
    from tracer.utils.eval import _execute_evaluation_for_trace

    _execute_evaluation_for_trace(
        trace=trace,
        anchor_span=observation_span,
        custom_eval_config=custom_eval_config,
        eval_task_id=None,
        run_params=dict(RUN_PARAMS),
    )


def _run_session(custom_eval_config, trace_session, **_):
    from tracer.utils.eval import _execute_evaluation_for_session

    _execute_evaluation_for_session(
        trace_session=trace_session,
        custom_eval_config=custom_eval_config,
        eval_task_id=None,
        run_params=dict(RUN_PARAMS),
    )


@pytest.mark.django_db
@pytest.mark.parametrize("run", [_run_span, _run_trace, _run_session])
def test_a_failed_jev_run_records_its_message(
    run,
    organization,
    workspace,
    project,
    trace,
    observation_span,
    trace_session,
    custom_eval_config,
    stub_cost_log,
    rejected_key,
):
    run(
        observation_span=observation_span,
        custom_eval_config=custom_eval_config,
        trace=trace,
        trace_session=trace_session,
    )
    eval_log = (
        EvalLogger.objects.filter(custom_eval_config=custom_eval_config)
        .order_by("-created_at")
        .first()
    )
    assert eval_log is not None
    assert eval_log.error is True
    assert eval_log.error_message == f"Error during evaluation: {KEY_INVALID}"
    assert eval_log.output_metadata["error"] == KEY_INVALID
    assert "CANARY" not in str(eval_log.eval_explanation)


@pytest.mark.django_db
@pytest.mark.parametrize("run", [_run_span, _run_trace, _run_session])
def test_a_jev_template_is_logged_as_a_jev_run(
    run,
    monkeypatch,
    organization,
    workspace,
    project,
    trace,
    observation_span,
    trace_session,
    eval_template,
    custom_eval_config,
    stub_cost_log,
    rejected_key,
):
    """The config names no model and the saved template runs Jev: the legacy
    log, and so the per-call rate limit, use jev_evaluator, not Turing Large."""
    eval_template.config = {**eval_template.config, "model": "jev-latest"}
    eval_template.save(update_fields=["config"])
    seen = []

    def _record(**kwargs):
        seen.append(kwargs["api_call_type"])
        return stub_cost_log(**kwargs)

    monkeypatch.setattr(
        "tracer.utils.eval.log_and_deduct_cost_for_api_request", _record
    )
    run(
        observation_span=observation_span,
        custom_eval_config=custom_eval_config,
        trace=trace,
        trace_session=trace_session,
    )
    assert seen == ["jev_evaluator"]


@pytest.mark.django_db
@pytest.mark.parametrize("run", [_run_span, _run_trace, _run_session])
def test_a_run_refused_for_two_models_emits_no_usage_event(
    run,
    monkeypatch,
    organization,
    workspace,
    project,
    trace,
    observation_span,
    trace_session,
    eval_template,
    custom_eval_config,
):
    """The binding's column names a Jev model, the template and the run
    setting an ordinary one, and the evaluator picks a model: the engine
    refuses it. The row records the refusal with nothing deducted, and no
    usage event goes out."""
    from unittest.mock import patch

    from ee.usage.models.usage import APICallLog, APICallStatusChoices

    eval_template.config = {
        "eval_type_id": "CustomPromptEvaluator",
        "rule_prompt": "Is {{output}} polite?",
        "output": "Pass/Fail",
        "model": "gpt-4o",
    }
    eval_template.save(update_fields=["config"])
    custom_eval_config.model = "jev-latest"
    custom_eval_config.config = {"run_config": {"model": "gpt-4o"}}
    custom_eval_config.save(update_fields=["model", "config"])
    before = set(APICallLog.objects.values_list("log_id", flat=True))
    with (
        patch("tfc.ee_gates._jev_denied_off_cloud", return_value=False),
        patch("tfc.capabilities.service.check_or_raise"),
        patch("httpx.post") as post,
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
        )
    post.assert_not_called()
    emit.assert_not_called()
    [log] = APICallLog.objects.exclude(log_id__in=before)
    assert log.status == APICallStatusChoices.ERROR.value
    assert float(log.deducted_cost) == 0
    eval_log = (
        EvalLogger.objects.filter(custom_eval_config=custom_eval_config)
        .order_by("-created_at")
        .first()
    )
    assert eval_log is not None and eval_log.error is True


@pytest.mark.django_db
@pytest.mark.parametrize("run", [_run_span, _run_trace, _run_session])
def test_a_run_is_logged_by_the_model_it_is_configured_with(
    run,
    monkeypatch,
    organization,
    workspace,
    project,
    trace,
    observation_span,
    trace_session,
    eval_template,
    custom_eval_config,
    stub_cost_log,
    rejected_key,
):
    """The binding's column names a Jev model and its run setting an ordinary
    one, on a code evaluator, which is handed no model: the run is logged under
    the ordinary label."""
    eval_template.config = {
        "eval_type_id": "CustomCodeEval",
        "code": "def evaluate(**kwargs):\n    return True\n",
    }
    eval_template.save(update_fields=["config"])
    custom_eval_config.model = "jev-latest"
    custom_eval_config.config = {"run_config": {"model": "gpt-4o"}}
    custom_eval_config.save(update_fields=["model", "config"])
    seen = []

    def _record(**kwargs):
        seen.append(kwargs["api_call_type"])
        return stub_cost_log(**kwargs)

    monkeypatch.setattr(
        "tracer.utils.eval.log_and_deduct_cost_for_api_request", _record
    )
    run(
        observation_span=observation_span,
        custom_eval_config=custom_eval_config,
        trace=trace,
        trace_session=trace_session,
    )
    assert seen == ["turing_large_evaluator"]
