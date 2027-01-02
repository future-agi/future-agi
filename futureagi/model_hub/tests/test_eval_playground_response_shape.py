"""Playground response shape stays canonical whether or not the metering helper is loaded (TH-6719)."""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from structlog.testing import capture_logs

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views.utils import evals as evals_module
from model_hub.views.utils.evals import run_eval_func
from tfc.constants.api_calls import APICallStatusChoices

_CANONICAL_KEYS = {
    "output",
    "reason",
    "model",
    "metadata",
    "output_type",
    "log_id",
}


class _FakeBatchResult:
    def __init__(self, results):
        self.eval_results = results


class _FakeEvalInstance:
    def __init__(self):
        self.cost = {"total_cost": 0.0}
        self.token_usage = {}

    def run(self, **_kwargs):
        return _FakeBatchResult(
            [
                {
                    "data": {"result": "Pass"},
                    "failure": False,
                    "reason": "not toxic",
                    "runtime": 42,
                    "model": "gpt-4.1",
                    "metrics": [{"id": "custom_eval_score", "value": "Pass"}],
                    "metadata": {},
                }
            ]
        )


@pytest.fixture
def pass_fail_template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="toxicity-shape-fixture",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input"],
            "template_format": "mustache",
        },
        eval_tags=["llm"],
        criteria="Is {{input}} toxic?",
        model="turing_large",
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )


def _patch_runner(monkeypatch, format_output_return):
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner._create_eval_instance",
        lambda *_args, **_kwargs: _FakeEvalInstance(),
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"input": "hello"},
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.format_output",
        lambda *_args, **_kwargs: format_output_return,
    )
    # Ground-truth preview call talks to CH; short-circuit it.
    # resolve_preview_examples returns None when GT is not configured on the
    # template; the canonical response omits the key in that case.
    monkeypatch.setattr(
        "model_hub.views.utils.evals.GroundTruthService.resolve_preview_examples",
        lambda **_kwargs: None,
    )


@pytest.mark.django_db
def test_response_shape_is_canonical_when_metering_helper_absent(
    monkeypatch, pass_fail_template, organization
):
    _patch_runner(monkeypatch, format_output_return="Passed")
    # Simulate the build where the metering entry point is not loaded.
    monkeypatch.setattr(evals_module, "log_and_deduct_cost_for_api_request", None)

    output = run_eval_func(
        {"config": {}, "params": {}},
        {"input": "hello"},
        pass_fail_template,
        organization,
        source="eval_playground",
    )

    assert set(output.keys()) >= _CANONICAL_KEYS
    assert output["output"] == "Passed", (
        "Canonical verdict from format_output must land in `output` "
        "regardless of whether an APICallLog row was created."
    )
    assert output["output_type"] == "Pass/Fail"
    assert output["log_id"] is None
    assert "ground_truth_examples" not in output
    assert output["reason"] == "not toxic"
    assert output["model"] == "gpt-4.1"
    # Old shape's fields must not leak through as top-level keys.
    for stale_key in (
        "data",
        "failure",
        "runtime",
        "metrics",
        "start_time",
        "end_time",
        "duration",
    ):
        assert stale_key not in output, (
            f"legacy raw-response key {stale_key!r} leaked into canonical output"
        )


@pytest.mark.django_db
def test_response_shape_is_canonical_when_metering_is_available(
    monkeypatch, pass_fail_template, organization
):
    _patch_runner(monkeypatch, format_output_return="Failed")

    log_row = SimpleNamespace(
        log_id="log-abc",
        config="{}",
        status=APICallStatusChoices.PROCESSING.value,
        input_token_count=0,
        save=lambda *a, **k: None,
    )
    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        lambda **_kwargs: log_row,
    )
    # Metering sub-imports called inside run_eval_func; stub the ones
    # that would otherwise hit real services.
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda _event: None,
    )

    output = run_eval_func(
        {"config": {}, "params": {}},
        {"input": "hello"},
        pass_fail_template,
        organization,
        source="eval_playground",
    )

    assert set(output.keys()) >= _CANONICAL_KEYS
    assert output["output"] == "Failed"
    assert output["output_type"] == "Pass/Fail"
    assert output["log_id"] == "log-abc"
    assert "ground_truth_examples" not in output


def _metered(monkeypatch):
    """The metered path, with the events it emits kept."""
    log_row = SimpleNamespace(
        log_id="log-abc",
        config="{}",
        status=APICallStatusChoices.PROCESSING.value,
        input_token_count=0,
        save=lambda *a, **k: None,
    )
    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        lambda **_kwargs: log_row,
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
    )
    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    return emitted


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.requires_ee
def test_error_localizer_dispatch_logs_only_ids_and_input_count(
    monkeypatch, pass_fail_template, organization
):
    mapping = {"prompt": "synthetic prompt", "input": "synthetic input"}
    _patch_runner(monkeypatch, format_output_return="synthetic output")
    _metered(monkeypatch)
    dispatch = Mock()
    monkeypatch.setattr(
        "model_hub.tasks.user_evaluation.trigger_error_localization_for_playground",
        dispatch,
    )

    with capture_logs() as logs:
        run_eval_func(
            {"config": {}, "params": {}},
            mapping,
            pass_fail_template,
            organization,
            error_localizer=True,
            with_examples=False,
        )

    dispatch.assert_called_once()
    sent = dispatch.call_args.kwargs
    assert sent["mapping"] == {"prompt": "synthetic prompt", "input": "synthetic input"}
    assert sent["value"] == "synthetic output"
    assert sent["eval_explanation"] == "not toxic"

    [event] = [e for e in logs if e.get("event") == "error_localizer_dispatch"]
    assert event == {
        "event": "error_localizer_dispatch",
        "log_level": "info",
        "log_id": "log-abc",
        "eval_template_id": str(pass_fail_template.id),
        "input_count": len(mapping),
    }


@pytest.mark.django_db
def test_a_caller_learns_what_the_eval_billed(
    monkeypatch, pass_fail_template, organization
):
    _patch_runner(monkeypatch, format_output_return="Passed")
    emitted = _metered(monkeypatch)
    billed = []

    run_eval_func(
        {"config": {}, "params": {}},
        {"input": "hello"},
        pass_fail_template,
        organization,
        source="fix_check_run",
        on_billed=billed.append,
    )

    [event] = emitted
    assert billed == [event.amount]


@pytest.mark.django_db
def test_a_caller_learns_what_jev_billed_and_nothing_is_billed_twice(
    monkeypatch, pass_fail_template, organization
):
    _patch_runner(monkeypatch, format_output_return="Passed")
    emitted = _metered(monkeypatch)
    monkeypatch.setattr(
        evals_module, "_emit_jev_usage_billed", lambda *_a, **_k: Decimal("3")
    )
    billed = []

    run_eval_func(
        {"config": {}, "params": {}},
        {"input": "hello"},
        pass_fail_template,
        organization,
        source="fix_check_run",
        on_billed=billed.append,
    )

    assert billed == [Decimal("3")]
    assert emitted == []


@pytest.mark.parametrize(
    "value",
    [
        0.7,
        "Good",
        ["A", "B"],
        {"score": 0.7, "choice": "Good"},
        {"score": 0.5, "choices": ["A", "B"]},
    ],
    ids=["float", "str-choice", "list-multi", "dict-single-pick", "dict-multi-choice"],
)
def test_response_output_preserves_polymorphic_shapes(
    monkeypatch, pass_fail_template, organization, value
):
    _patch_runner(monkeypatch, format_output_return=value)
    monkeypatch.setattr(evals_module, "log_and_deduct_cost_for_api_request", None)

    output = run_eval_func(
        {"config": {}, "params": {}},
        {"input": "hello"},
        pass_fail_template,
        organization,
        source="eval_playground",
    )
    assert output["output"] == value


class _FakeAgentEvalInstance(_FakeEvalInstance):
    """An agent run whose client ran on the managed model: its result names the
    configured model, and only the evaluator knows the model it ran on."""

    ran_on_model = "falcon_ai"

    def run(self, **_kwargs):
        return _FakeBatchResult(
            [
                {
                    "data": {"result": "Pass"},
                    "failure": False,
                    "reason": "grounded",
                    "runtime": 42,
                    "model": "gpt-4o",
                    "metrics": [{"id": "agent_eval_score", "value": "Pass"}],
                    "metadata": json.dumps(
                        {
                            "usage": {"total_tokens": 150},
                            "agent_metadata": {"model_used": "gpt-4o"},
                        }
                    ),
                }
            ]
        )


@pytest.mark.django_db
def test_response_does_not_show_the_model_an_agent_ran_on(
    monkeypatch, pass_fail_template, organization
):
    _patch_runner(monkeypatch, format_output_return="Passed")
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner._create_eval_instance",
        lambda *_args, **_kwargs: _FakeAgentEvalInstance(),
    )
    monkeypatch.setattr(evals_module, "log_and_deduct_cost_for_api_request", None)

    output = run_eval_func(
        {"config": {}, "params": {}},
        {"input": "hello"},
        pass_fail_template,
        organization,
        source="eval_playground",
    )

    body = json.dumps(output, default=str)
    assert "ran_on_model" not in body
    assert "falcon_ai" not in body
    assert output["model"] == "gpt-4o"
    assert "gpt-4o" in json.dumps(output["metadata"], default=str)
