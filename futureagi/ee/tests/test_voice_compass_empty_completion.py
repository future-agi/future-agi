from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core.llm.llm import LLM
from ee.agenthub.traceerroragent import voice_compass


@pytest.mark.parametrize("blank", [None, " \n\t "], ids=["empty", "whitespace"])
@pytest.mark.parametrize("empty_stage", ["category", "scorer"])
def test_empty_voice_verdict_is_not_saved(empty_stage, blank):
    span = SimpleNamespace(
        id="span",
        project=SimpleNamespace(id="project"),
        eval_attributes={},
        start_time=None,
        end_time=None,
    )
    contents = [
        '{"selected_categories":["Response Quality"],"call_summary":"Summary"}',
        blank if empty_stage == "category" else '{"errors_detected":[]}',
        blank if empty_stage == "scorer" else '{"overall_score":5}',
    ]
    choices = [SimpleNamespace(message=SimpleNamespace(content=t)) for t in contents]
    responses = [SimpleNamespace(choices=[choice]) for choice in choices]
    agent = voice_compass.VoiceCompassAgent("trace")
    with (
        patch.object(agent, "_find_conversation_span", return_value=span),
        patch.object(voice_compass, "TraceErrorAnalysisService") as service,
        patch.object(LLM, "_init_client"),
        patch.object(LLM, "_try_gateway_completion", side_effect=responses) as create,
        patch("agentic_eval.core.llm.llm.litellm.completion") as direct,
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        pytest.raises(EmptyCompletionError),
    ):
        agent.summarize()
    assert create.call_count == (2 if empty_stage == "category" else 3)
    direct.assert_not_called()
    # A blank verdict must not reach the save with default 3/5 grades.
    service.return_value.save_analysis_result.assert_not_called()
