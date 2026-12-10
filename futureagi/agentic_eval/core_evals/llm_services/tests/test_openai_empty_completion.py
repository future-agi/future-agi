import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from openai.types.completion_usage import CompletionUsage

from agentic_eval.core.llm.completion_result import EmptyCompletionError
from agentic_eval.core_evals.llm_services.openai_api import OpenAiService


@pytest.mark.parametrize(
    "method",
    ["chat_completion", "chat_completion_json", "json_completion", "log_probs"],
)
@pytest.mark.parametrize("contents", [[], [None, "unused"], [""], [" \n\t "]])
def test_legacy_empty_completion_fails_selected_model(method, contents):
    choices = [
        SimpleNamespace(
            message=SimpleNamespace(content=text, tool_calls=None),
            finish_reason="stop",
            logprobs=SimpleNamespace(content=[]),
        )
        for text in contents
    ]
    usage = CompletionUsage(completion_tokens=0, prompt_tokens=2, total_tokens=2)
    with (
        patch("agentic_eval.core_evals.llm_services.openai_api.OpenAI") as client,
        patch("agentic_eval.core_evals.llm_services.openai_api.calculate_total_cost"),
    ):
        service = OpenAiService("test-key")
        create = client.return_value.chat.completions.create
        create.return_value = SimpleNamespace(choices=choices, usage=usage)
        with pytest.raises(EmptyCompletionError, match="Empty response from model"):
            getattr(service, method)(messages=[], model="gpt-4o")
    create.assert_called_once()
    assert create.call_args.kwargs["model"] == "gpt-4o"


def test_tool_only_completion_returns_function_arguments():
    function = {"name": "record_grade", "arguments": '{"grade":"Pass"}'}
    tool_call = SimpleNamespace(model_dump=lambda: {"function": function})
    choice = SimpleNamespace(
        message=SimpleNamespace(content=None, tool_calls=[tool_call]),
        finish_reason="tool_calls",
    )
    usage = CompletionUsage(completion_tokens=1, prompt_tokens=2, total_tokens=3)
    with (
        patch("agentic_eval.core_evals.llm_services.openai_api.OpenAI") as client,
        patch("agentic_eval.core_evals.llm_services.openai_api.calculate_total_cost"),
    ):
        create = client.return_value.chat.completions.create
        create.return_value = SimpleNamespace(choices=[choice], usage=usage)
        result = OpenAiService("test-key").chat_completion(
            messages=[],
            model="gpt-4o",
            tools=[{"type": "function", "function": {"name": "record_grade"}}],
        )
    create.assert_called_once()
    assert json.loads(result["value"]) == [function]
    assert result["metadata"]["usage"]["total_tokens"] == 3


def test_legacy_completion_returns_content_and_metadata():
    text = "  verdict\n"
    usage = CompletionUsage(completion_tokens=1, prompt_tokens=2, total_tokens=3)
    with (
        patch("agentic_eval.core_evals.llm_services.openai_api.OpenAI") as client,
        patch("agentic_eval.core_evals.llm_services.openai_api.calculate_total_cost"),
    ):
        service = OpenAiService("test-key")
        choice = SimpleNamespace(
            message=SimpleNamespace(content=text), finish_reason="stop"
        )
        client.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[choice], usage=usage
        )
        result = service.chat_completion(messages=[], model="gpt-4o")
    assert result["value"] == text
    assert result["metadata"]["usage"]["total_tokens"] == 3
