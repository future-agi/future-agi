"""A failing issue judge must not be scored as a neutral 0.5."""

from unittest.mock import MagicMock, patch

import pytest


def _issue_score(judge):
    from ee.agenthub.fix_your_agent import fix_your_agent as module

    evaluator = module.SimulationEvaluator.__new__(module.SimulationEvaluator)
    evaluator.max_parallel_evals = 2
    evaluator.issues = [
        {"heading": "broken", "priority": "high"},
        {"heading": "fine", "priority": "low"},
    ]
    llm = MagicMock()
    llm._get_completion_content.side_effect = judge
    with patch.object(module, "LLM", return_value=llm):
        return evaluator._evaluate_against_issues_batch("prompt", "transcript")


def _judge(messages):
    if "Issue: broken" in messages[0]["content"]:
        raise RuntimeError("judge unavailable")
    return "0.9"


@pytest.mark.unit
def test_failed_issue_is_left_out_of_the_average():
    assert _issue_score(_judge) == pytest.approx(0.9)


@pytest.mark.unit
def test_all_issue_judges_failing_raises_instead_of_neutral_score():
    with pytest.raises(RuntimeError, match="no score"):
        _issue_score(RuntimeError("judge unavailable"))
