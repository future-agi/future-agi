from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core.llm.llm import LLM
from ee.evals.futureagi.eval_ranking.evaluator import RankingEvaluator


def _reply(content):
    message = SimpleNamespace(content=content)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


@pytest.mark.parametrize("blank", [None, " \n\t "], ids=["no-choices", "whitespace"])
@pytest.mark.parametrize("empty_stage", ["subqueries", "gain"])
def test_empty_ranking_judge_produces_no_scored_result(empty_stage, blank):
    responses = []
    if empty_stage == "gain":
        responses.append(_reply('[{"subquery":"Where?","relevance":1}]'))
    responses.append(SimpleNamespace(choices=[]) if blank is None else _reply(blank))

    with (
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_requires_managed_transport", return_value=True),
        patch.object(LLM, "_try_gateway_completion", side_effect=responses) as judge,
        patch.object(LLM, "_update_token_usage") as usage,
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
    # The blank reply is neither scored nor counted towards usage.
    assert usage.call_count == len(responses) - 1
    summarize.assert_not_called()
