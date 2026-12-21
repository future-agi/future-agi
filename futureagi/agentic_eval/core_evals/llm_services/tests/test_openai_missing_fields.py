from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.llm_services.openai_api import OpenAiService


def test_chat_completion_missing_usage_raises_value_error_without_retry():
    choice = SimpleNamespace(
        message=SimpleNamespace(content="verdict", tool_calls=None),
        finish_reason="stop",
    )
    with (
        patch("agentic_eval.core_evals.llm_services.openai_api.OpenAI") as client,
        patch("agentic_eval.core_evals.llm_services.openai_api.calculate_total_cost"),
    ):
        create = client.return_value.chat.completions.create
        create.return_value = SimpleNamespace(choices=[choice], usage=None)
        service = OpenAiService("test-key")
        with pytest.raises(
            ValueError, match="OpenAI chat_completion returned no usage"
        ):
            service.chat_completion(messages=[], model="gpt-4o")
    create.assert_called_once()


@pytest.mark.parametrize(
    "logprobs_value",
    [None, SimpleNamespace(content=None)],
)
def test_log_probs_missing_logprobs_content_raises_value_error(logprobs_value):
    choice = SimpleNamespace(
        message=SimpleNamespace(content="verdict", tool_calls=None),
        finish_reason="stop",
        logprobs=logprobs_value,
    )
    with patch("agentic_eval.core_evals.llm_services.openai_api.OpenAI") as client:
        client.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[choice]
        )
        service = OpenAiService("test-key")
        with pytest.raises(
            ValueError, match="OpenAI log_probs returned no logprobs content"
        ):
            service.log_probs(messages=[], model="gpt-4o")


def test_log_probs_returns_token_logprobs_when_present():
    choice = SimpleNamespace(
        message=SimpleNamespace(content="verdict", tool_calls=None),
        finish_reason="stop",
        logprobs=SimpleNamespace(
            content=[SimpleNamespace(logprob=-0.1), SimpleNamespace(logprob=-0.25)]
        ),
    )
    with patch("agentic_eval.core_evals.llm_services.openai_api.OpenAI") as client:
        client.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[choice]
        )
        service = OpenAiService("test-key")
        assert service.log_probs(messages=[], model="gpt-4o") == [-0.1, -0.25]
