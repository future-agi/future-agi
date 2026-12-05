from unittest.mock import patch

import pytest

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from ee.agenthub.rag_eval_agent.rag_evaluation_agent import DataProcessor


def test_empty_rag_judge_raises_instead_of_scoring_zero():
    item = {"question": "Where?", "answer": "North", "context": ["North"]}
    processor = DataProcessor([item], ["Is it grounded?"], fewshots=[], llm=object())

    with (
        patch.object(
            DataProcessor,
            "solve_template_problem_with_planning",
            side_effect=EmptyCompletionError(),
        ),
        pytest.raises(EmptyCompletionError),
    ):
        processor.process_data()


def test_other_rag_judge_errors_still_score_zero():
    item = {"question": "Where?", "answer": "North", "context": ["North"]}
    processor = DataProcessor([item], ["Is it grounded?"], fewshots=[], llm=object())

    with patch.object(
        DataProcessor,
        "solve_template_problem_with_planning",
        side_effect=RuntimeError("judge failed"),
    ):
        results = processor.process_data()

    assert [r["score"] for r in results] == [0]
    assert results[0]["judgment"] == "Error"
