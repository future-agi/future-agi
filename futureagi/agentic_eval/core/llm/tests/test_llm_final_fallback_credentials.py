"""Unit tests verifying final fallback strips all customer endpoint/credential/header fields."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentic_eval.core.llm import llm as llm_mod
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.model_config import ModelConfigs

_SAMPLE_MESSAGES = [{"role": "user", "content": "hi"}]
_SAMPLE_PAYLOAD = {"model": "gpt-4o-mini", "messages": _SAMPLE_MESSAGES}

_VERTEX = ModelConfigs.VERTEX_GEMINI_3_7_FLASH.model_name
_OPENAI = ModelConfigs.OPENAI_GPT_5_1.model_name
_ANTHROPIC = "anthropic/claude-sonnet-4-6"
_OPENROUTER = "openrouter/openai/gpt-4o-mini"

_BOTH = pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])


@pytest.fixture(autouse=True)
def _no_env_key_fallbacks(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


def _stub_llm(provider: str = "openai") -> LLM:
    instance = LLM.__new__(LLM)
    instance.provider = provider
    instance.model_name = "gpt-4o-mini"
    instance.max_tokens = 256
    instance.temperature = 0.0
    instance.is_judge = False
    instance.model_route = None
    instance.token_usage = {}
    instance.cost = {}
    instance._refuse_fallback_on_managed_route = MagicMock()
    instance._requires_managed_transport = MagicMock(return_value=False)
    instance._raise_if_non_retryable_client_error = MagicMock()
    instance._should_try_alternate_format = MagicMock(return_value=False)
    instance._record_call = MagicMock()
    return instance


def _ok_response(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")
        ],
        usage=None,
    )


def _run_fallback(
    instance: LLM,
    payload: dict,
    answers: dict[str, object],
    asynchronous: bool,
):
    calls: list[dict] = []

    def reply(**request):
        calls.append(dict(request))
        answer = answers.get(request["model"], RuntimeError("unavailable"))
        if isinstance(answer, Exception):
            raise answer
        return _ok_response(str(answer))

    transport = "acompletion" if asynchronous else "completion"
    mock_cls = AsyncMock if asynchronous else MagicMock
    with (
        patch.object(llm_mod.litellm, transport, mock_cls(side_effect=reply)),
        patch.object(
            llm_mod, "preprocess_messages_for_provider", side_effect=lambda m, _p: m
        ),
    ):
        try:
            if asynchronous:
                result = asyncio.run(
                    instance._handle_final_fallback_async(_SAMPLE_MESSAGES, payload)
                )
            else:
                result = instance._handle_final_fallback(_SAMPLE_MESSAGES, payload)
        except ValueError as err:
            result = err
    return result, calls


@_BOTH
def test_final_fallback_strips_all_custom_endpoint_credential_routing_and_header_fields(
    monkeypatch, asynchronous
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic")
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-openrouter")
    instance = _stub_llm(provider="azure")

    leaked_fields = {
        "api_key": "sk-customer-secret",
        "api_base": "https://customer-proxy.example/v1",
        "base_url": "https://customer-proxy-alias.example/v1",
        "apiBase": "https://customer-azure-alias.example",
        "azure_endpoint": "https://customer.openai.azure.com",
        "api_version": "2024-10-21",
        "api_type": "azure",
        "azure": True,
        "azure_ad_token": "eyJ-customer-azure-token",
        "azure_ad_token_provider": lambda: "tok",
        "custom_llm_provider": "azure",
        "deployment_id": "customer-deployment",
        "fallbacks": ["customer/other-model"],
        "model_list": [{"model_name": "customer-model"}],
        "organization": "org-customer-only",
        "vertex_location": "europe-west1",
        "vertex_project": "customer-gcp-project",
        "vertex_credentials": '{"type": "service_account"}',
        "aws_access_key_id": "AKIA_CUSTOMER",
        "aws_secret_access_key": "aws-secret-customer",
        "aws_region_name": "us-east-1",
        "aws_session_token": "aws-session-customer",
        "aws_role_name": "arn:aws:iam::123456789012:role/customer",
        "aws_session_name": "customer-session",
        "aws_external_id": "customer-ext-id",
        "aws_profile_name": "customer-profile",
        "aws_web_identity_token": "customer-jwt",
        "aws_sts_endpoint": "https://sts.customer.example",
        "aws_bedrock_runtime_endpoint": "https://bedrock.customer.example",
        "headers": {"X-Agentcc-Provider-Key": "sk-byok-header"},
        "extra_headers": {"Authorization": "Bearer customer-gateway-token"},
        "client": object(),
        "aclient": object(),
    }
    payload = {**_SAMPLE_PAYLOAD, **leaked_fields}
    original_snapshot = dict(payload)

    _, calls = _run_fallback(instance, payload, {}, asynchronous)

    assert [c["model"] for c in calls] == [_VERTEX, _OPENAI, _ANTHROPIC, _OPENROUTER]
    vertex, openai, anthropic, openrouter = calls

    assert set(vertex) & set(leaked_fields) == {"vertex_location"}
    assert (
        vertex["vertex_location"]
        == ModelConfigs.VERTEX_GEMINI_3_7_FLASH.vertex_location
    )
    assert not (set(openai) & set(leaked_fields))
    assert set(anthropic) & set(leaked_fields) == {"api_key"}
    assert anthropic["api_key"] == "env-anthropic"
    assert set(openrouter) & set(leaked_fields) == {"api_key"}
    assert openrouter["api_key"] == "env-openrouter"
    # Caller payload is not mutated.
    assert payload == original_snapshot


@_BOTH
@pytest.mark.parametrize(
    ("endpoint_key", "endpoint_value"),
    [
        ("api_base", "https://customer.example/v1"),
        ("base_url", "https://customer.example/v1"),
        ("apiBase", "https://customer.example/v1"),
        ("azure_endpoint", "https://customer.openai.azure.com"),
    ],
)
def test_same_provider_fallback_drops_customer_key_for_any_custom_endpoint_alias(
    asynchronous, endpoint_key, endpoint_value
):
    instance = _stub_llm(provider="openai")
    payload = {
        **_SAMPLE_PAYLOAD,
        "api_key": "sk-customer-custom-host",
        endpoint_key: endpoint_value,
    }

    _, (vertex, openai) = _run_fallback(instance, payload, {}, asynchronous)

    for call in (vertex, openai):
        assert "api_key" not in call
        assert endpoint_key not in call
        assert "api_base" not in call
        assert "base_url" not in call


@_BOTH
@pytest.mark.parametrize("via_init", [True, False], ids=["init", "raw_instance"])
def test_same_provider_fallback_drops_customer_key_when_instance_bound_to_base_url(
    monkeypatch, asynchronous, via_init
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-openai")
    cred = {
        "api_key": "sk-customer-private-proxy",
        "base_url": "https://private-proxy.example/v1",
    }
    if via_init:
        with (
            patch("agentic_eval.core.llm.llm.OpenAI", return_value=MagicMock()),
            patch("agentic_eval.core.llm.llm.AsyncOpenAI", return_value=MagicMock()),
        ):
            instance = LLM(provider="openai", model_name="gpt-4o-mini", api_key=cred)
        instance._refuse_fallback_on_managed_route = MagicMock()
        instance._record_call = MagicMock()
    else:
        instance = _stub_llm(provider="openai")
        instance.api_key = cred

    # Even when payload lacks api_base (e.g. caller passed base_url on api_key dict),
    # fallback must never send the custom-endpoint key to public OpenAI.
    payload = {**_SAMPLE_PAYLOAD, "api_key": "sk-customer-private-proxy"}
    _, (vertex, openai) = _run_fallback(instance, payload, {}, asynchronous)

    assert "api_key" not in vertex
    assert "api_key" not in openai
    assert "api_base" not in openai
    assert "base_url" not in openai


@_BOTH
@pytest.mark.parametrize("endpoint_key", ["api_base", "base_url"])
def test_completion_content_end_to_end_routes_primary_to_custom_host_and_strips_on_fallback(
    monkeypatch, asynchronous, endpoint_key
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-openai")
    cred = {
        "api_key": "sk-customer-proxy-key",
        endpoint_key: "https://customer-proxy.example/v1",
    }
    with (
        patch("agentic_eval.core.llm.llm.OpenAI", return_value=MagicMock()),
        patch("agentic_eval.core.llm.llm.AsyncOpenAI", return_value=MagicMock()),
    ):
        instance = LLM(provider="openai", model_name="gpt-4o-mini", api_key=cred)
    instance._try_gateway_completion = MagicMock(return_value=None)
    instance._try_gateway_completion_async = AsyncMock(return_value=None)
    instance._record_call = MagicMock()

    seen_calls: list[dict] = []

    def fake_litellm(**kwargs):
        seen_calls.append(dict(kwargs))
        if len(seen_calls) == 1:
            raise RuntimeError("customer proxy 502")
        if len(seen_calls) == 2:
            raise RuntimeError("vertex unavailable")
        return _ok_response("fallback-ok")

    transport = "acompletion" if asynchronous else "completion"
    mock_cls = AsyncMock if asynchronous else MagicMock
    with (
        patch.object(llm_mod, "MAX_RETRIES", 1),
        patch.object(llm_mod.litellm, transport, mock_cls(side_effect=fake_litellm)),
        patch.object(
            llm_mod, "preprocess_messages_for_provider", side_effect=lambda m, _p: m
        ),
    ):
        if asynchronous:
            result = asyncio.run(
                instance._get_completion_content_async(
                    _SAMPLE_MESSAGES, model="gpt-4o-mini"
                )
            )
        else:
            result = instance._get_completion_content(
                _SAMPLE_MESSAGES, model="gpt-4o-mini"
            )

    assert result == "fallback-ok"
    assert len(seen_calls) == 3

    primary, vertex_fb, openai_fb = seen_calls
    assert primary["model"] == "gpt-4o-mini"
    assert primary["api_key"] == "sk-customer-proxy-key"
    assert primary["api_base"] == "https://customer-proxy.example/v1"

    assert vertex_fb["model"] == _VERTEX
    assert "api_key" not in vertex_fb
    assert "api_base" not in vertex_fb
    assert "base_url" not in vertex_fb

    assert openai_fb["model"] == _OPENAI
    assert "api_key" not in openai_fb
    assert "api_base" not in openai_fb
    assert "base_url" not in openai_fb


@_BOTH
def test_vertex_fallback_error_log_omits_stripped_credentials_and_headers(
    monkeypatch, asynchronous
):
    instance = _stub_llm(provider="openai")
    exc_log = MagicMock()
    monkeypatch.setattr(llm_mod.logger, "exception", exc_log)

    payload = {
        **_SAMPLE_PAYLOAD,
        "api_key": "sk-secret-never-log",
        "api_base": "https://customer.example/v1",
        "base_url": "https://customer-alias.example/v1",
        "headers": {"X-Agentcc-Provider-Key": "sk-header-secret"},
        "extra_headers": {"Authorization": "Bearer secret-tok"},
        "azure_ad_token": "eyJ-secret",
        "vertex_credentials": '{"private_key": "secret"}',
    }
    _run_fallback(instance, payload, {_OPENAI: "ok"}, asynchronous)

    assert exc_log.called
    vertex_log_payload = exc_log.call_args_list[0].kwargs["payload"]
    for forbidden in (
        "api_key",
        "api_base",
        "base_url",
        "headers",
        "extra_headers",
        "azure_ad_token",
        "vertex_credentials",
    ):
        assert forbidden not in vertex_log_payload


@_BOTH
def test_same_provider_plain_key_preserved_without_custom_endpoint(
    monkeypatch, asynchronous
):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-platform-openai")
    with (
        patch("agentic_eval.core.llm.llm.OpenAI", return_value=MagicMock()),
        patch("agentic_eval.core.llm.llm.AsyncOpenAI", return_value=MagicMock()),
    ):
        instance = LLM(
            provider="openai",
            model_name="gpt-4o-mini",
            api_key="sk-customer-plain-openai",
        )
    instance._refuse_fallback_on_managed_route = MagicMock()
    instance._record_call = MagicMock()

    payload = {**_SAMPLE_PAYLOAD, "api_key": "sk-customer-plain-openai"}
    _, (vertex, openai) = _run_fallback(instance, payload, {}, asynchronous)

    assert "api_key" not in vertex
    assert openai["api_key"] == "sk-customer-plain-openai"


@_BOTH
def test_same_provider_vertex_fallback_drops_credentials_when_custom_endpoint_set(
    asynchronous,
):
    instance = _stub_llm(provider="vertex_ai")
    payload = {
        **_SAMPLE_PAYLOAD,
        "base_url": "https://vertex-proxy.example/v1",
        "vertex_credentials": '{"type": "service_account"}',
        "vertex_project": "customer-gcp-project",
        "vertex_location": "europe-west1",
    }

    _, (vertex, openai) = _run_fallback(instance, payload, {}, asynchronous)

    assert "base_url" not in vertex
    assert "vertex_credentials" not in vertex
    assert "vertex_project" not in vertex
    assert (
        vertex["vertex_location"]
        == ModelConfigs.VERTEX_GEMINI_3_7_FLASH.vertex_location
    )
    assert "base_url" not in openai
    assert "vertex_credentials" not in openai
    assert "vertex_project" not in openai
    assert "vertex_location" not in openai
