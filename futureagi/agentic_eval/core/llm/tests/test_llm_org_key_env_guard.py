"""Guard tests ensuring a caller-supplied org API key never silently builds an env-key client."""

from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core.llm.llm import LLM

ENV_FIRST_PROVIDERS = [
    ("groq", "GORQ_API_KEY", "llama-3.3-70b-versatile"),
    ("openai", "OPENAI_API_KEY", "gpt-4o-mini"),
    ("anthropic", "ANTHROPIC_API_KEY", "claude-3-5-sonnet-20241022"),
    ("openrouter", "OPENROUTER_API_KEY", "openrouter/auto"),
    ("xai", "XAI_API_KEY", "grok-2"),
]


@pytest.fixture
def clean_provider_env(monkeypatch):
    for _, env_var, _ in ENV_FIRST_PROVIDERS:
        monkeypatch.delenv(env_var, raising=False)


@pytest.mark.parametrize(("provider", "env_var", "model"), ENV_FIRST_PROVIDERS)
def test_org_key_with_platform_env_never_stores_or_binds_platform_key(
    clean_provider_env, monkeypatch, provider, env_var, model
):
    platform_key = f"sk-platform-{provider}-secret"
    org_key = f"sk-org-{provider}-custom"
    monkeypatch.setenv(env_var, platform_key)

    with (
        patch("agentic_eval.core.llm.llm.OpenAI") as mock_openai,
        patch("agentic_eval.core.llm.llm.AsyncOpenAI") as mock_async_openai,
        patch("agentic_eval.core.llm.llm.anthropic.Client") as mock_anthropic,
        patch("agentic_eval.core.llm.llm.AsyncAnthropic") as mock_async_anthropic,
    ):
        llm = LLM(provider=provider, model_name=model, api_key=org_key)

    # Platform key must never be stored in provider_api_keys or passed to any SDK client.
    assert llm.provider_api_keys.get(provider) != platform_key
    assert getattr(llm, "llm_client", None) is None
    assert getattr(llm, "llm_client_async", None) is None
    for cls in (mock_openai, mock_async_openai, mock_anthropic, mock_async_anthropic):
        for call in cls.call_args_list:
            assert call.kwargs.get("api_key") != platform_key


def test_direct_client_and_transcription_refuse_when_org_key_and_platform_env_conflict(
    clean_provider_env, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-openai")
    monkeypatch.setenv("XAI_API_KEY", "sk-platform-xai")

    with (
        patch("agentic_eval.core.llm.llm.OpenAI") as mock_openai,
        patch("agentic_eval.core.llm.llm.AsyncOpenAI"),
    ):
        openai_llm = LLM(
            provider="openai", model_name="gpt-4o-mini", api_key="sk-org-openai"
        )
        with pytest.raises(ValueError, match="platform"):
            openai_llm._try_openai_transcription(b"RIFF\x00\x00\x00\x00WAVEfmt ")
        mock_openai.assert_not_called()

    xai_llm = LLM(provider="xai", model_name="grok-2", api_key="sk-org-xai")
    with pytest.raises(ValueError, match="platform"):
        xai_llm._require_direct_client("llm_client")


def test_placeholder_api_key_still_allows_platform_env(clean_provider_env, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-openai")

    with (
        patch(
            "agentic_eval.core.llm.llm.OpenAI", return_value=MagicMock()
        ) as mock_openai,
        patch("agentic_eval.core.llm.llm.AsyncOpenAI", return_value=MagicMock()),
    ):
        llm = LLM(provider="openai", model_name="gpt-4o-mini", api_key="api_key")

    assert llm.provider_api_keys["openai"] == "sk-platform-openai"
    mock_openai.assert_called_once_with(api_key="sk-platform-openai")
