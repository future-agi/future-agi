"""Ground-truth and feedback examples stay on for every caller that does not ask
otherwise.

``run_eval_func`` takes ``with_examples`` (default True) and the evaluation runner
has ``examples_from_feedback`` (default True). Only the ask over saved calls passes
``with_examples=False``, because it measured the evaluator's message before
sending it. Every other caller sends what it sent before: examples injected and
few-shot examples looked up.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import model_hub.views.utils.evals as evals_module
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views.eval_runner import EvaluationRunner

# --- the runner ---------------------------------------------------------------------


def _runner(**attrs):
    runner = EvaluationRunner.__new__(EvaluationRunner)
    for name, value in attrs.items():
        setattr(runner, name, value)
    return runner


@pytest.mark.unit
def test_a_runner_looks_up_feedback_examples_unless_told_not_to(monkeypatch):
    looked_up = MagicMock(return_value=[{"input": "past", "output": "Pass"}])
    monkeypatch.setattr(EvaluationRunner, "get_few_shot_examples", looked_up)

    assert EvaluationRunner.examples_from_feedback is True
    assert _runner()._feedback_examples(["input"], ["input"]) == [
        {"input": "past", "output": "Pass"}
    ]
    looked_up.assert_called_once_with(["input"], ["input"])

    looked_up.reset_mock()
    assert _runner(examples_from_feedback=False)._feedback_examples(["input"]) == []
    looked_up.assert_not_called()


@pytest.mark.unit
def test_every_few_shot_lookup_of_the_runner_goes_through_the_switch():
    import inspect

    source = inspect.getsource(EvaluationRunner)
    # The only direct call left is the switch's own.
    assert source.count("self.get_few_shot_examples(") == 1
    assert source.count("self._feedback_examples(") == 2


# --- run_eval_func ---------------------------------------------------------------------


@pytest.fixture
def template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="examples-switch-judge",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "v1",
            "output": "Pass/Fail",
            "config": {},
        },
    )


@pytest.fixture
def evaluation(monkeypatch):
    """run_eval_func with the evaluator, billing and mapping faked (copied from
    test_run_eval_func_config_isolation); records each runner and each injection."""
    from tfc.constants.api_calls import APICallStatusChoices

    class FakeEvaluator:
        def __init__(self, **kwargs):
            pass

        def run(self, **_kwargs):
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": {"input": "hello"},
                        "failure": None,
                        "reason": "ok",
                        "runtime": 0.01,
                        "model": "turing_large",
                        "metrics": None,
                        "metadata": None,
                    }
                ]
            )

    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        return SimpleNamespace(
            log_id="log-001",
            config=json.dumps(config or {}),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )

    monkeypatch.setattr(evals_module, "CustomPromptEvaluator", FakeEvaluator)
    monkeypatch.setattr(
        evals_module, "log_and_deduct_cost_for_api_request", _fake_log_and_deduct
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"input": "hello"},
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.format_output",
        lambda *_args, **_kwargs: 0.9,
    )
    monkeypatch.setattr(
        "model_hub.utils.eval_input_validation.validate_eval_inputs",
        lambda template, run_kwargs, **_kw: (None, run_kwargs),
    )

    runners = []

    class RecordedRunner(evals_module.EvaluationRunner):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            runners.append(self)

    monkeypatch.setattr(evals_module, "EvaluationRunner", RecordedRunner)
    injected = MagicMock()
    monkeypatch.setattr(evals_module.GroundTruthService, "inject_context", injected)
    return SimpleNamespace(runners=runners, injected=injected)


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_a_caller_that_says_nothing_still_gets_its_examples(
    template, organization, workspace, evaluation
):
    evals_module.run_eval_func(
        {"config": {}, "run_config": {}},
        {"input": "x"},
        template,
        organization,
        workspace=workspace,
    )

    [runner] = evaluation.runners
    assert runner.examples_from_feedback is True
    evaluation.injected.assert_called_once()


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_a_caller_that_measured_its_message_turns_both_kinds_of_example_off(
    template, organization, workspace, evaluation
):
    evals_module.run_eval_func(
        {"config": {}, "run_config": {}},
        {"input": "x"},
        template,
        organization,
        workspace=workspace,
        with_examples=False,
    )

    [runner] = evaluation.runners
    assert runner.examples_from_feedback is False
    evaluation.injected.assert_not_called()
