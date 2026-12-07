from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core.llm.llm import LLM
from ee.agenthub.rag_eval_agent.rag_evaluation_agent import DataProcessor
from ee.agenthub.text_eval_agent.eval_text_llm import EvalTextLLM


def test_empty_rag_judge_raises_instead_of_scoring_zero():
    history = [
        {"role": "user", "content": "Where?", "context": ["North"]},
        {"role": "assistant", "content": "North"},
    ]
    choice = SimpleNamespace(message=SimpleNamespace(content=None))
    upstream = SimpleNamespace(choices=[choice])
    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_try_gateway_completion", return_value=upstream) as create,
        patch("agentic_eval.core.llm.llm.litellm.completion") as direct,
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
    ):
        client = LLM()
        with pytest.raises(EmptyCompletionError):
            EvalTextLLM(llm=client).get_score_rag(["Is it grounded?"], history)
        create.assert_called_once()
        # The same client's generation calls remain non-strict.
        assert client._get_completion_content(history) == ""
    direct.assert_not_called()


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
