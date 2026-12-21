"""Unit tests for eval_judge module and CustomPromptEvaluator failure dispatch."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from jinja2 import Environment

from agentic_eval.core.utils import eval_judge, llm_payloads
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)
from agentic_eval.core_evals.fi_utils.utils import PreserveUndefined


def _make_cpe(
    output_type: str,
    *,
    choices: list[str] | None = None,
    choice_scores: dict | None = None,
    pass_threshold: float = 0.5,
    multi_choice: bool = False,
    fractional_score_threshold: float | None = None,
) -> CustomPromptEvaluator:
    ev = CustomPromptEvaluator.__new__(CustomPromptEvaluator)
    ev.rule_prompt = "evaluate the input"
    ev.system_prompt = None
    ev._output_type = output_type
    ev._model = "stub-model"
    ev._effective_model = "stub-model"
    ev._choices = choices or []
    ev._multi_choice = multi_choice
    ev._choice_scores = choice_scores
    ev._pass_threshold = pass_threshold
    ev._fractional_score_threshold = fractional_score_threshold
    ev._few_shot_examples = None
    ev._messages = None
    ev.provider = "openai"
    ev._is_turing = False
    ev.system_template_value = ""
    ev.temperature = 0.0
    ev.max_tokens = 256
    ev.max_tokens_explicit = False
    ev.knowledge_base_id = None
    ev.check_internet = False
    ev.template_format = "mustache"
    ev.token_usage = {"completion_tokens": 0, "prompt_tokens": 0, "total_tokens": 0}
    ev.cost = {"total_cost": 0.0, "prompt_cost": 0.0, "completion_cost": 0.0}
    ev.env = Environment(
        variable_start_string="{{",
        variable_end_string="}}",
        undefined=PreserveUndefined,
    )
    return ev


def _run_cpe(ev: CustomPromptEvaluator, result_value) -> dict:
    payload = json.dumps({"result": result_value, "explanation": "reason"})
    with patch.object(ev, "call_llm", return_value=payload):
        return ev._evaluate()


def test_eval_judge_module_exports_and_llm_payloads_reexports() -> None:
    assert eval_judge.SUPPORTED_OUTPUT_TYPES == (
        "Pass/Fail",
        "score",
        "numeric",
        "choices",
    )
    for name in (
        "SUPPORTED_OUTPUT_TYPES",
        "PASS_FAIL_JUDGE_INSTRUCTIONS",
        "SCORE_JUDGE_INSTRUCTIONS",
        "response_format_schema",
        "choices_judge_instructions",
        "is_valid_choices_result",
        "compute_choices_failure",
        "compute_eval_failure",
    ):
        assert getattr(llm_payloads, name) is getattr(eval_judge, name)


def test_cpe_system_message_uses_shared_judge_instructions() -> None:
    pf = _make_cpe("Pass/Fail")
    assert pf._system_message().endswith(eval_judge.PASS_FAIL_JUDGE_INSTRUCTIONS)

    sc = _make_cpe("score")
    assert sc._system_message().endswith(eval_judge.SCORE_JUDGE_INSTRUCTIONS)


@pytest.mark.parametrize(
    "verdict,expected_failure",
    [
        ("Pass", False),
        ("Fail", True),
    ],
)
def test_cpe_pass_fail_failure_determination(verdict: str, expected_failure: bool):
    ev = _make_cpe("Pass/Fail")
    res = _run_cpe(ev, verdict)
    assert res["failure"] is expected_failure


@pytest.mark.parametrize("output_type", ["score", "numeric"])
@pytest.mark.parametrize(
    "score,threshold,expected_failure",
    [
        (0.8, 0.5, False),
        (0.5, 0.5, False),
        (0.4, 0.5, True),
        (0.7, 0.8, True),
    ],
)
def test_cpe_score_and_numeric_honor_pass_threshold(
    output_type: str, score: float, threshold: float, expected_failure: bool
) -> None:
    ev = _make_cpe(output_type, fractional_score_threshold=threshold)
    res = _run_cpe(ev, score)
    assert res["failure"] is expected_failure


@pytest.mark.parametrize("output_type", ["score", "numeric"])
def test_cpe_non_fractional_numeric_has_no_failure_threshold(output_type: str) -> None:
    ev = _make_cpe(output_type, fractional_score_threshold=None)
    res = _run_cpe(ev, 0.0)
    assert res["failure"] is False


def test_cpe_choices_single_and_multi_honor_choice_scores_and_ordinal() -> None:
    choices = ["Good", "Fair", "Poor"]
    scores = {"Good": 1.0, "Fair": 0.6, "Poor": 0.0}

    ev_scored = _make_cpe(
        "choices", choices=choices, choice_scores=scores, pass_threshold=0.7
    )
    assert _run_cpe(ev_scored, "Good")["failure"] is False
    assert _run_cpe(ev_scored, "Fair")["failure"] is True
    assert _run_cpe(ev_scored, "Poor")["failure"] is True

    ev_ordinal = _make_cpe("choices", choices=choices, choice_scores=None)
    assert _run_cpe(ev_ordinal, "Good")["failure"] is False
    assert _run_cpe(ev_ordinal, "Poor")["failure"] is True

    ev_multi = _make_cpe(
        "choices",
        choices=choices,
        choice_scores=scores,
        pass_threshold=0.7,
        multi_choice=True,
    )
    assert _run_cpe(ev_multi, ["Good", "Fair"])["failure"] is False
    assert _run_cpe(ev_multi, ["Fair", "Poor"])["failure"] is True
