"""A mapping that lacks a required template variable says what to map.

The custom prompt evaluator used to raise "Missing required key in kwargs:
context", which a failed dataset run records only as "Please retry". It now
names every missing key in the shape failed_evaluation_reason records as the
run's reason, and the reason cell shows it too (OME-2648). The judge is never
called. Synthetic data only.
"""

from unittest.mock import Mock

import pytest

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from model_hub.views.eval_runner import _failed_reason_cell_text
from model_hub.views.utils.evals import (
    EVALUATION_FAILED_REASON,
    MISSING_INPUT_MESSAGE,
    failed_evaluation_reason,
)

MISSING_CONTEXT = (
    "Missing required input(s) for eval: context. "
    "Required keys: ['output', 'input', 'context']. Optional keys: []. "
    "Mapped inputs: ['output', 'input']. Map each missing key to a field "
    "in this evaluator's variable mapping."
)


@pytest.fixture
def judge(monkeypatch):
    # No provider clients or network calls: only the provider boundary is replaced.
    monkeypatch.setattr(LLM, "__init__", lambda self, **kwargs: None)
    evaluator = CustomPromptEvaluator(
        rule_prompt="Is {{output}} grounded in {{context}} for {{input}}?",
        model="test-model",
        provider="openai",
    )
    provider_call = Mock(return_value='{"result": "Pass", "explanation": "ok"}')
    monkeypatch.setattr(evaluator, "call_llm", provider_call)
    return evaluator, provider_call


def test_a_missing_key_is_named_in_the_recorded_reason(judge):
    evaluator, provider_call = judge

    with pytest.raises(ValueError) as raised:
        evaluator._evaluate(
            required_keys=["output", "input", "context"],
            output="Synthetic answer.",
            input="Synthetic question?",
        )

    assert str(raised.value) == MISSING_CONTEXT
    assert MISSING_INPUT_MESSAGE.fullmatch(str(raised.value))
    assert failed_evaluation_reason(raised.value) == MISSING_CONTEXT
    provider_call.assert_not_called()


def test_every_missing_key_is_named_at_once(judge):
    evaluator, provider_call = judge

    with pytest.raises(ValueError) as raised:
        evaluator._evaluate(
            required_keys=["output", "input", "context"], output="Synthetic."
        )

    assert str(raised.value).startswith(
        "Missing required input(s) for eval: input, context. "
    )
    assert failed_evaluation_reason(raised.value) == str(raised.value)
    provider_call.assert_not_called()


def test_the_values_of_mapped_inputs_are_never_quoted(judge):
    evaluator, _ = judge
    secret = "synthetic-row-value-5c1e"

    with pytest.raises(ValueError) as raised:
        evaluator._evaluate(required_keys=["output", "context"], output=secret)

    assert secret not in str(raised.value)


def test_a_key_that_is_not_an_identifier_gets_the_fixed_reason(judge):
    evaluator, _ = judge

    with pytest.raises(ValueError) as raised:
        evaluator._evaluate(required_keys=["output", "user context"], output="x")

    assert failed_evaluation_reason(raised.value) == EVALUATION_FAILED_REASON


def test_the_reason_cell_shows_the_missing_mapping():
    assert _failed_reason_cell_text(ValueError(MISSING_CONTEXT)) == MISSING_CONTEXT


@pytest.mark.parametrize(
    "error",
    [ValueError("judge said no"), RuntimeError(MISSING_CONTEXT)],
    ids=["other-value-error", "not-a-value-error"],
)
def test_any_other_failure_asks_for_a_rerun_in_the_reason_cell(error):
    assert (
        _failed_reason_cell_text(error)
        == "No reasoning available. Please rerun the evaluation."
    )


def test_the_declared_optional_keys_are_named(judge):
    evaluator, _ = judge

    with pytest.raises(ValueError) as raised:
        evaluator._evaluate(
            required_keys=["output", "input", "context"],
            optional_keys=["input"],
            output="Synthetic.",
            input="Synthetic?",
        )

    assert "Optional keys: ['input']." in str(raised.value)
    assert failed_evaluation_reason(raised.value) == str(raised.value)


def test_an_unmapped_optional_key_does_not_raise(judge):
    evaluator, provider_call = judge
    # LLM.__init__ is stubbed out, so set the usage it would have set.
    evaluator.token_usage = {
        "total_tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
    }
    evaluator.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}

    evaluator._evaluate(
        required_keys=["output", "input", "context"],
        optional_keys=["context"],
        output="Synthetic answer.",
        input="Synthetic question?",
    )

    provider_call.assert_called_once()


def test_a_non_string_key_still_raises_a_value_error(judge):
    evaluator, _ = judge

    with pytest.raises(ValueError) as raised:
        evaluator._evaluate(required_keys=["output", 7], output="Synthetic.")

    assert failed_evaluation_reason(raised.value) == EVALUATION_FAILED_REASON
