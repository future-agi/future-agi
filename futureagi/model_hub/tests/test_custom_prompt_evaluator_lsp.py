"""Regression tests for CustomPromptEvaluator BaseEvaluator contract."""

from unittest.mock import patch

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.base_evaluator import BaseEvaluator
from agentic_eval.core_evals.fi_evals.eval_type import LlmEvalTypeId
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)


def test_custom_prompt_evaluator_implements_base_evaluator_contract():
    assert issubclass(CustomPromptEvaluator, BaseEvaluator)
    assert issubclass(CustomPromptEvaluator, LLM)
    assert CustomPromptEvaluator.__abstractmethods__ == frozenset()


def test_custom_prompt_evaluator_exposes_abstract_properties():
    with patch.object(LLM, "__init__", return_value=None):
        evaluator = CustomPromptEvaluator(
            rule_prompt="Grade {{input}} against {{output}}.",
            model="gpt-4o-mini",
        )

    assert isinstance(evaluator, BaseEvaluator)
    assert evaluator.metric_ids == [LlmEvalTypeId.CUSTOM_PROMPT_EVAL.value]
    assert evaluator.required_args == []
    assert evaluator.examples is None
