from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core.llm.llm import LLM
from ee.evals.futureagi.eval_ranking.evaluator import RankingEvaluator


@pytest.mark.parametrize("empty_stage", ["subqueries", "gain"])
def test_empty_ranking_judge_produces_no_scored_result(empty_stage):
    responses = []
    if empty_stage == "gain":
        message = SimpleNamespace(content='[{"subquery":"Where?","relevance":1}]')
        responses.append(SimpleNamespace(choices=[SimpleNamespace(message=message)]))
    responses.append(SimpleNamespace(choices=[]))

    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=True),
        patch.object(LLM, "_try_gateway_completion", side_effect=responses) as judge,
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch(
            f"{RankingEvaluator.__module__}.get_summary_judgement_ragrank_v2",
            return_value="Summary",
        ) as summarize,
        pytest.raises(EmptyCompletionError),
    ):
        RankingEvaluator().run(
            input="Where?", context=["North", "South"], criteria="rank"
        )
    assert judge.call_count == len(responses)
    summarize.assert_not_called()
