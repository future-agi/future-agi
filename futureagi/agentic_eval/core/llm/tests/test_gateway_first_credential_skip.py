"""Tests for skipping direct provider SDK credential init when gateway is configured."""

from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core.llm.llm import LLM


class TestGatewayFirstCredentialSkip:
    def test_vertex_ai_skips_google_credentials_when_gateway_client_configured(
        self, monkeypatch
    ):
        monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
        monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
        gateway_sync = MagicMock()
        gateway_async = MagicMock()

        with (
            patch(
                "ee.usage.services.gateway_llm_client.get_gateway_client",
                return_value=gateway_sync,
            ),
            patch(
                "ee.usage.services.gateway_llm_client.get_async_gateway_client",
                return_value=gateway_async,
            ),
            patch("agentic_eval.core.llm.llm.genai.Client") as mock_genai,
        ):
            llm = LLM(
                provider="vertex_ai",
                model_name="vertex_ai/gemini-3.7-flash",
                temperature=0.3,
                max_tokens=400,
            )

        assert llm._gateway_client is gateway_sync
        assert llm._async_gateway_client is gateway_async
        assert llm.llm_client is None
        assert llm.llm_client_async is None
        mock_genai.assert_not_called()

    def test_openai_and_openrouter_skip_direct_sdk_init_when_gateway_configured(
        self, monkeypatch
    ):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        gateway_sync = MagicMock()
        gateway_async = MagicMock()

        with (
            patch(
                "ee.usage.services.gateway_llm_client.get_gateway_client",
                return_value=gateway_sync,
            ),
            patch(
                "ee.usage.services.gateway_llm_client.get_async_gateway_client",
                return_value=gateway_async,
            ),
            patch("agentic_eval.core.llm.llm.OpenAI") as mock_openai,
            patch("agentic_eval.core.llm.llm.AsyncOpenAI") as mock_async_openai,
        ):
            openai_llm = LLM(provider="openai", model_name="gpt-4o-mini")
            openrouter_llm = LLM(provider="openrouter", model_name="openrouter/auto")

        assert openai_llm._gateway_client is gateway_sync
        assert openai_llm.llm_client is None
        assert openrouter_llm._gateway_client is gateway_sync
        assert openrouter_llm.llm_client is None
        mock_openai.assert_not_called()
        mock_async_openai.assert_not_called()

    def test_vertex_ai_still_requires_credentials_without_gateway_client(
        self, monkeypatch
    ):
        monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
        monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)

        with (
            patch(
                "ee.usage.services.gateway_llm_client.get_gateway_client",
                return_value=None,
            ),
            patch(
                "ee.usage.services.gateway_llm_client.get_async_gateway_client",
                return_value=None,
            ),
            pytest.raises(ValueError, match="GOOGLE_APPLICATION_CREDENTIALS"),
        ):
            LLM(provider="vertex_ai", model_name="vertex_ai/gemini-3.7-flash")

    def test_explicit_byok_api_key_still_initializes_direct_sdk_client(
        self, monkeypatch
    ):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        gateway_sync = MagicMock()
        gateway_async = MagicMock()

        with (
            patch(
                "ee.usage.services.gateway_llm_client.get_gateway_client",
                return_value=gateway_sync,
            ),
            patch(
                "ee.usage.services.gateway_llm_client.get_async_gateway_client",
                return_value=gateway_async,
            ),
            patch("agentic_eval.core.llm.llm.OpenAI") as mock_openai,
            patch("agentic_eval.core.llm.llm.AsyncOpenAI") as mock_async_openai,
        ):
            LLM(
                provider="openai",
                model_name="gpt-4o-mini",
                api_key={"api_key": "customer-byok-test"},
            )

        mock_openai.assert_called_once_with(api_key="customer-byok-test")
        mock_async_openai.assert_called_once_with(api_key="customer-byok-test")
