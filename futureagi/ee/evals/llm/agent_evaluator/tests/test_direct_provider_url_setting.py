"""Where the direct-provider fallback sends a saved OpenAI or Anthropic key.

The provider's public API by default. The Django setting
``AGENT_EVAL_DIRECT_PROVIDER_URLS`` can point a provider elsewhere (the E2E
image points OpenAI at its mock model); the process environment still never
picks the URL or the key.
"""

import pytest
from django.test import override_settings

from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.evals.llm.agent_evaluator.tests.test_managed_transport import (
    _OPERATOR_ENV,
    _make_org_and_workspace,
    _run_capturing_llm_client,
)
from tfc.middleware.workspace_context import clear_workspace_context


@pytest.mark.django_db
class TestDirectProviderUrlSetting:
    @pytest.fixture(autouse=True)
    def _clean_workspace_context(self):
        clear_workspace_context()
        yield
        clear_workspace_context()

    def _evaluator(self, user, monkeypatch, provider, key, model):
        from model_hub.models.api_key import ApiKey

        for env_key, env_val in _OPERATOR_ENV.items():
            monkeypatch.setenv(env_key, env_val)
        org, ws = _make_org_and_workspace(user, f"Direct-URL-{provider}")
        ApiKey.no_workspace_objects.create(
            organization=org, workspace=ws, provider=provider, key=key
        )
        return AgentEvaluator(
            rule_prompt="Check {{input}}.",
            model=model,
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )

    def test_setting_points_openai_at_its_url_with_the_saved_key(
        self, user, monkeypatch
    ):
        evaluator = self._evaluator(
            user, monkeypatch, "openai", "ws-openai-key", "gpt-4o"
        )
        urls = {"openai": "http://mock-llm:8080/"}
        with override_settings(AGENT_EVAL_DIRECT_PROVIDER_URLS=urls):
            client, _ = _run_capturing_llm_client(evaluator)

        assert client.provider == "openai"
        assert client.api_url == "http://mock-llm:8080"
        assert client.api_key == "ws-openai-key"
        assert client._openai_chat_completions_url() == (
            "http://mock-llm:8080/v1/chat/completions"
        )

    def test_provider_not_in_the_setting_keeps_its_public_api(self, user, monkeypatch):
        evaluator = self._evaluator(
            user, monkeypatch, "anthropic", "ws-anthropic-key", "claude-3-5-sonnet"
        )
        urls = {"openai": "http://mock-llm:8080", "anthropic": "  "}
        with override_settings(AGENT_EVAL_DIRECT_PROVIDER_URLS=urls):
            client, _ = _run_capturing_llm_client(evaluator)

        assert client.provider == "anthropic"
        assert client.api_url == "https://api.anthropic.com"
        assert client.api_key == "ws-anthropic-key"

    @pytest.mark.parametrize("configured", [None, {}, "http://mock-llm:8080"])
    def test_unset_or_malformed_setting_keeps_the_public_api(
        self, user, monkeypatch, configured
    ):
        evaluator = self._evaluator(
            user, monkeypatch, "openai", "ws-openai-key", "gpt-4o"
        )
        with override_settings(AGENT_EVAL_DIRECT_PROVIDER_URLS=configured):
            client, _ = _run_capturing_llm_client(evaluator)

        assert client.api_url == "https://api.openai.com"
        assert client.api_key == "ws-openai-key"
