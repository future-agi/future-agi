"""A mapping that lacks a required template variable says what to map.

The custom prompt evaluator used to raise "Missing required key in kwargs:
context", which a failed dataset run records only as "Please retry". It now
names every missing key in the shape failed_evaluation_reason records as the
run's reason, and the reason cell shows it too (OME-2648). The judge is never
called. Synthetic data only.
"""

import pickle
from unittest.mock import Mock

import pytest

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from agentic_eval.core_evals.fi_utils.exceptions import MissingRequiredInputError
from model_hub.views.eval_runner import _failed_reason_cell_text
from model_hub.views.utils.evals import (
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
    assert raised.value.missing == ("context",)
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


@pytest.mark.parametrize(
    "name", ["user context", "user.name", "agent-answer", "größe", "回答", "answer?"]
)
def test_a_missing_key_is_named_whatever_it_is_called(judge, name):
    """Such a name got "Please retry", which never helped."""
    evaluator, _ = judge

    with pytest.raises(ValueError) as raised:
        evaluator._evaluate(required_keys=["output", name], output="x")

    assert raised.value.missing == (name,)
    for said in (failed_evaluation_reason, _failed_reason_cell_text):
        assert f"Missing required input(s) for eval: {name}." in said(raised.value)


def test_the_error_survives_the_way_to_another_process():
    error = MissingRequiredInputError.of(["größe"], required=["größe"])
    other = pickle.loads(pickle.dumps(error))

    assert (str(other), other.missing) == (str(error), ("größe",))


def test_the_reason_cell_shows_the_missing_mapping():
    error = MissingRequiredInputError(MISSING_CONTEXT)

    assert _failed_reason_cell_text(error) == MISSING_CONTEXT


@pytest.mark.parametrize(
    "error",
    [ValueError("judge said no"), ValueError(MISSING_CONTEXT)],
    ids=["other-value-error", "only-the-same-text"],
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

    assert "for eval: 7." in failed_evaluation_reason(raised.value)
