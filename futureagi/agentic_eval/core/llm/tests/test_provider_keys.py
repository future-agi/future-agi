"""Provider key selection for clients pointed at non-OpenAI endpoints.

Clients for OpenRouter and xAI are OpenAI SDK clients with a different
``base_url``. They must always be built with that provider's own key: a key
supplied by the caller first, the provider's env var second, and an error
when neither exists.
"""

import asyncio
from unittest.mock import patch

import pytest

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.llm.provider_keys import (
    ProviderKeyMissingError,
    optional_provider_key,
    required_provider_key,
)

PLATFORM_OPENAI_KEY = "test-platform-openai-key"

ENDPOINTS = {
    "openrouter": ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1"),
    "xai": ("XAI_API_KEY", "https://api.x.ai/v1"),
}


@pytest.fixture
def clean_env(monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GORQ_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def sdk_clients():
    with (
        patch.object(llm_module, "OpenAI") as sync_cls,
        patch.object(llm_module, "AsyncOpenAI") as async_cls,
    ):
        yield sync_cls, async_cls


def _build(provider, api_key):
    return LLM(provider=provider, model_name=f"{provider}-test-model", api_key=api_key)


class TestProviderKeyHelpers:
    def test_env_key_comes_first(self, clean_env):
        clean_env.setenv("XAI_API_KEY", "test-env-key")
        assert optional_provider_key("test-org-key", "XAI_API_KEY") == "test-env-key"

    def test_supplied_key_is_the_fallback(self, clean_env):
        assert optional_provider_key("test-org-key", "XAI_API_KEY") == "test-org-key"

    @pytest.mark.parametrize("supplied", [None, "", "   ", {"key": "x"}, 123])
    def test_unusable_supplied_values_are_ignored(self, clean_env, supplied):
        assert optional_provider_key(supplied, "XAI_API_KEY") is None

    def test_required_key_raises_naming_provider_and_env_var(self, clean_env):
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)
        with pytest.raises(ProviderKeyMissingError, match="'xai'.*XAI_API_KEY") as exc:
            required_provider_key("xai", None, "XAI_API_KEY")
        assert exc.value.provider == "xai"
        assert exc.value.env_var == "XAI_API_KEY"

    def test_gateway_byok_key_is_consulted_when_env_and_supplied_missing(
        self, clean_env
    ):
        with patch(
            "agentic_eval.core.llm.provider_keys._lookup_gateway_byok_key",
            return_value="test-gateway-byok-openrouter-key",
        ) as lookup:
            resolved = optional_provider_key(
                None,
                "OPENROUTER_API_KEY",
                provider="openrouter",
                organization_id="org-123",
                workspace_id="ws-456",
            )
        assert resolved == "test-gateway-byok-openrouter-key"
        lookup.assert_called_once_with(
            "openrouter", organization_id="org-123", workspace_id="ws-456"
        )

    def test_openrouter_client_populates_provider_slot_from_gateway_byok(
        self, clean_env, sdk_clients
    ):
        sync_cls, async_cls = sdk_clients
        with patch(
            "agentic_eval.core.llm.provider_keys._lookup_gateway_byok_key",
            return_value="test-gateway-byok-openrouter-key",
        ):
            llm = LLM(
                provider="openrouter",
                model_name="openrouter-test-model",
                api_key=None,
                org_id="org-123",
            )
        assert llm.provider_api_keys["openrouter"] == "test-gateway-byok-openrouter-key"
        assert llm.api_key == "test-gateway-byok-openrouter-key"
        for cls in (sync_cls, async_cls):
            cls.assert_called_once_with(
                base_url="https://openrouter.ai/api/v1",
                api_key="test-gateway-byok-openrouter-key",
            )


class TestEndpointClientKeys:
    @pytest.mark.parametrize("provider", sorted(ENDPOINTS))
    @pytest.mark.parametrize("api_key", [None, ""])
    def test_missing_provider_key_raises_without_building_client(
        self, clean_env, sdk_clients, provider, api_key
    ):
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)
        sync_cls, async_cls = sdk_clients

        with pytest.raises(ValueError, match=ENDPOINTS[provider][0]):
            _build(provider, api_key)

        sync_cls.assert_not_called()
        async_cls.assert_not_called()

    @pytest.mark.parametrize("provider", sorted(ENDPOINTS))
    def test_supplied_key_used_when_env_unset(self, clean_env, sdk_clients, provider):
        _, base_url = ENDPOINTS[provider]
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)
        sync_cls, async_cls = sdk_clients

        _build(provider, "test-org-provider-key")

        for cls in (sync_cls, async_cls):
            cls.assert_called_once_with(
                base_url=base_url, api_key="test-org-provider-key"
            )

    @pytest.mark.parametrize("provider", sorted(ENDPOINTS))
    def test_env_key_used_when_none_supplied(self, clean_env, sdk_clients, provider):
        env_var, base_url = ENDPOINTS[provider]
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)
        clean_env.setenv(env_var, "test-env-provider-key")
        sync_cls, async_cls = sdk_clients

        _build(provider, None)

        for cls in (sync_cls, async_cls):
            cls.assert_called_once_with(
                base_url=base_url, api_key="test-env-provider-key"
            )

    @pytest.mark.parametrize("provider", sorted(ENDPOINTS))
    def test_dict_credential_builds_no_direct_client(
        self, clean_env, sdk_clients, provider
    ):
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)
        sync_cls, async_cls = sdk_clients
        custom = {"key": "test-custom-key", "api_base": "https://custom.example"}

        llm = _build(provider, custom)

        sync_cls.assert_not_called()
        async_cls.assert_not_called()
        assert llm.llm_client is None
        assert llm.llm_client_async is None
        assert llm.api_key == custom

    @pytest.mark.parametrize("provider", sorted(ENDPOINTS))
    def test_dict_credential_with_env_key_builds_client_with_env_key(
        self, clean_env, sdk_clients, provider
    ):
        env_var, base_url = ENDPOINTS[provider]
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)
        clean_env.setenv(env_var, "test-env-provider-key")
        sync_cls, async_cls = sdk_clients
        custom = {"key": "test-custom-key", "api_base": "https://custom.example"}

        _build(provider, custom)

        for cls in (sync_cls, async_cls):
            cls.assert_called_once_with(
                base_url=base_url, api_key="test-env-provider-key"
            )

    def test_caller_key_only_fills_its_own_provider_slot(self, clean_env, sdk_clients):
        llm = _build("xai", "test-org-xai-key")

        assert llm.provider_api_keys["xai"] == "test-org-xai-key"
        for other in ("openai", "anthropic", "openrouter", "groq"):
            assert llm.provider_api_keys[other] is None

    def test_openai_slot_uses_env_for_placeholder_and_refuses_org_key_conflict(
        self, clean_env, sdk_clients
    ):
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)

        placeholder_llm = _build("openai", "api_key")
        assert placeholder_llm.provider_api_keys["openai"] == PLATFORM_OPENAI_KEY
        sdk_clients[0].assert_called_once_with(api_key=PLATFORM_OPENAI_KEY)

        sdk_clients[0].reset_mock()
        org_llm = _build("openai", "test-org-openai-key")
        assert org_llm.provider_api_keys["openai"] is None
        assert org_llm.llm_client is None
        sdk_clients[0].assert_not_called()

    def test_anthropic_slot_uses_caller_key_when_env_unset(self, clean_env):
        with (
            patch.object(llm_module.anthropic, "Client") as sync_cls,
            patch.object(llm_module, "AsyncAnthropic") as async_cls,
        ):
            llm = _build("anthropic", "test-org-anthropic-key")

        assert llm.provider_api_keys["anthropic"] == "test-org-anthropic-key"
        for cls in (sync_cls, async_cls):
            cls.assert_called_once_with(api_key="test-org-anthropic-key")


class TestDirectXaiRequestWithoutClient:
    def _keyless_xai(self, clean_env, sdk_clients):
        return _build("xai", {"key": "test-custom-key", "api_base": "https://x"})

    def test_sync_completion_raises_before_retrying(self, clean_env, sdk_clients):
        llm = self._keyless_xai(clean_env, sdk_clients)

        with (
            patch.object(LLM, "_prepare_completion_payload") as prepare,
            patch.object(llm_module.time, "sleep") as sleep,
            pytest.raises(ValueError, match="No API key configured for provider"),
        ):
            llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])

        prepare.assert_not_called()
        sleep.assert_not_called()

    def test_async_completion_raises_before_retrying(self, clean_env, sdk_clients):
        llm = self._keyless_xai(clean_env, sdk_clients)
        messages = [{"role": "user", "content": "hi"}]

        with (
            patch.object(LLM, "_prepare_completion_payload") as prepare,
            pytest.raises(ValueError, match="No API key configured for provider"),
        ):
            asyncio.run(llm._get_completion_content_async(messages=messages))

        prepare.assert_not_called()


class TestOpenAITranscriptionKey:
    def _llm_with_slots(self, openai_slot):
        llm = LLM.__new__(LLM)
        llm.provider_api_keys = {"openai": openai_slot}
        return llm

    def test_raises_without_building_client_when_no_key(self, clean_env, sdk_clients):
        llm = self._llm_with_slots(None)

        with pytest.raises(ValueError, match="OPENAI_API_KEY"):
            llm._try_openai_transcription(b"audio")

        sdk_clients[0].assert_not_called()

    def test_env_key_used_when_slot_empty(self, clean_env, sdk_clients):
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)
        llm = self._llm_with_slots(None)

        llm._try_openai_transcription(b"audio")

        sdk_clients[0].assert_called_once_with(api_key=PLATFORM_OPENAI_KEY)

    def test_env_key_comes_before_slot(self, clean_env, sdk_clients):
        clean_env.setenv("OPENAI_API_KEY", PLATFORM_OPENAI_KEY)
        llm = self._llm_with_slots("test-org-openai-key")

        llm._try_openai_transcription(b"audio")

        sdk_clients[0].assert_called_once_with(api_key=PLATFORM_OPENAI_KEY)

    def test_slot_key_used_when_env_unset(self, clean_env, sdk_clients):
        llm = self._llm_with_slots("test-org-openai-key")

        llm._try_openai_transcription(b"audio")

        sdk_clients[0].assert_called_once_with(api_key="test-org-openai-key")
