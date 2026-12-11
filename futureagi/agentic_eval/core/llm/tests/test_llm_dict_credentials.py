from unittest.mock import patch

from agentic_eval.core.llm.llm import LLM


def test_llm_extracts_api_key_from_dict_for_openai(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with (
        patch("agentic_eval.core.llm.llm.OpenAI") as openai_cls,
        patch("agentic_eval.core.llm.llm.AsyncOpenAI") as async_openai_cls,
    ):
        LLM(
            provider="openai",
            model_name="gpt-4o-mini",
            api_key={"api_key": "openai-test-key"},
        )

    openai_cls.assert_called_once_with(api_key="openai-test-key")
    async_openai_cls.assert_called_once_with(api_key="openai-test-key")


def test_llm_extracts_api_key_from_dict_for_anthropic(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with (
        patch("agentic_eval.core.llm.llm.anthropic.Client") as anthropic_cls,
        patch("agentic_eval.core.llm.llm.AsyncAnthropic") as async_anthropic_cls,
    ):
        LLM(
            provider="anthropic",
            model_name="claude-3-5-sonnet-latest",
            api_key={"api_key": "anthropic-test-key"},
        )

    anthropic_cls.assert_called_once_with(api_key="anthropic-test-key")
    async_anthropic_cls.assert_called_once_with(api_key="anthropic-test-key")
