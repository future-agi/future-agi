"""Unit tests for cached token reporting on simulator LLM replies."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services.futureagi_chat.llm_client import generate_simulator_response
from simulate.services.types.chat import LLMUsage


def _response_with_usage(usage):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))
        ],
        usage=usage,
        model="claude-3-7-sonnet",
    )


@pytest.mark.unit
class TestSimulatorLlmCachedTokens:
    @patch("simulate.services.futureagi_chat.llm_client.LLM")
    @patch(
        "simulate.services.futureagi_chat.llm_client.ModelConfigs.get_provider",
        return_value="anthropic",
    )
    def test_reports_openai_style_prompt_tokens_details_cached_tokens(
        self, _mock_provider, mock_llm_cls
    ):
        usage = SimpleNamespace(
            prompt_tokens=1200,
            completion_tokens=45,
            total_tokens=1245,
            prompt_tokens_details=SimpleNamespace(
                cached_tokens=900, cache_creation_tokens=150
            ),
        )
        mock_llm_cls.return_value._get_completion_with_tools.return_value = (
            _response_with_usage(usage)
        )

        result = generate_simulator_response(
            messages=[{"role": "assistant", "content": "Hi"}],
            system_prompt="You are a customer.",
            model="claude-3-7-sonnet",
            temperature=0.7,
            max_tokens=200,
        )

        assert result["usage"] == LLMUsage(
            input_tokens=1200,
            output_tokens=45,
            total_tokens=1245,
            cached_tokens=900,
            cache_creation_tokens=150,
        )

    @patch("simulate.services.futureagi_chat.llm_client.LLM")
    @patch(
        "simulate.services.futureagi_chat.llm_client.ModelConfigs.get_provider",
        return_value="anthropic",
    )
    def test_reports_anthropic_style_cache_read_and_creation_tokens(
        self, _mock_provider, mock_llm_cls
    ):
        usage = SimpleNamespace(
            prompt_tokens=800,
            completion_tokens=30,
            total_tokens=830,
            cache_read_input_tokens=640,
            cache_creation_input_tokens=160,
        )
        mock_llm_cls.return_value._get_completion_with_tools.return_value = (
            _response_with_usage(usage)
        )

        result = generate_simulator_response(
            messages=[{"role": "assistant", "content": "Hi"}],
            system_prompt="You are a customer.",
            model="claude-3-7-sonnet",
            temperature=0.7,
            max_tokens=200,
        )

        assert result["usage"] == LLMUsage(
            input_tokens=800,
            output_tokens=30,
            total_tokens=830,
            cached_tokens=640,
            cache_creation_tokens=160,
        )

    @patch("simulate.services.futureagi_chat.llm_client.LLM")
    @patch(
        "simulate.services.futureagi_chat.llm_client.ModelConfigs.get_provider",
        return_value="openai",
    )
    def test_defaults_cached_tokens_to_zero_when_absent_or_non_positive(
        self, _mock_provider, mock_llm_cls
    ):
        usage = SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            prompt_tokens_details={"cached_tokens": None, "cache_creation_tokens": -5},
        )
        mock_llm_cls.return_value._get_completion_with_tools.return_value = (
            _response_with_usage(usage)
        )

        result = generate_simulator_response(
            messages=[{"role": "assistant", "content": "Hi"}],
            system_prompt="You are a customer.",
            model="gpt-4o",
            temperature=0.7,
            max_tokens=200,
        )

        assert result["usage"].cached_tokens == 0
        assert result["usage"].cache_creation_tokens == 0
