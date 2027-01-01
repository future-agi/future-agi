"""Unit tests for internal platform prompt generation / improvement LLM resolution."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.conf import settings

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from ee.agenthub.prompt_generate_agent.prompt_generate import (
    PromptGenerator,
    PromptSuggestionGenerator,
)
from model_hub.models.api_key import ApiKey
from model_hub.utils import async_generate_prompt_runner, async_improve_prompt_runner
from model_hub.utils.direct_prompt_settlement import PROVIDER_REFUSED_MESSAGE
from model_hub.utils.prompt_generate_llm import (
    DEFAULT_PLATFORM_MODEL,
    DEFAULT_PLATFORM_PROVIDER,
    PromptGenerateCredentialsError,
    configure_prompt_generator_llm,
    resolve_prompt_generate_llm_config,
)


def _clear_provider_env(monkeypatch):
    monkeypatch.delattr(settings, "AGENTCC_INTERNAL_API_KEY", raising=False)
    monkeypatch.setattr(settings, "EE_LICENSE_KEY", "", raising=False)
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: False
    )
    for var in (
        "AGENTCC_INTERNAL_API_KEY",
        "EE_LICENSE_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "PROMPT_GENERATE_MODEL",
        "PROMPT_GENERATE_PROVIDER",
        "BEDROCK_SONNET_ARN",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def test_prompt_generators_default_to_internal_gemini_3_8_flash(monkeypatch):
    _clear_provider_env(monkeypatch)
    assert PromptGenerator._config == ModelConfigs.VERTEX_GEMINI_3_8_FLASH
    assert PromptSuggestionGenerator._config == ModelConfigs.VERTEX_GEMINI_3_8_FLASH
    assert (
        ModelConfigs.VERTEX_GEMINI_3_8_FLASH.model_name == "vertex_ai/gemini-3.8-flash"
    )
    assert ModelConfigs.VERTEX_GEMINI_4_NEON.model_name == "vertex_ai/gemini-4-neon"
    assert ModelConfigs.VERTEX_GEMINI_4_NEON.vertex_location == "global"

    # Construction succeeds even without gateway or Vertex credentials so
    # configure_prompt_generator_llm() can attach a self-hosted fallback.
    gen = PromptGenerator()
    sug = PromptSuggestionGenerator()
    assert gen.llm is None
    assert sug.llm is None


def test_resolve_uses_platform_gemini_flash_on_internal_gateway(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")
    # Even if a stale Bedrock ARN is present in env, hosted platform gateway
    # uses FutureAGI's internal Vertex Gemini Flash directly.
    monkeypatch.setenv(
        "BEDROCK_SONNET_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/stale",
    )

    resolved = resolve_prompt_generate_llm_config(
        default_model_name=DEFAULT_PLATFORM_MODEL,
        default_provider=DEFAULT_PLATFORM_PROVIDER,
        organization_id=str(uuid.uuid4()),
    )

    assert resolved.source == "platform_default"
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-3.8-flash"
    assert resolved.api_key is None


def test_resolve_supports_gemini_4_neon_via_env_override_on_platform_gateway(
    monkeypatch,
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "vertex_ai/gemini-4-neon")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-attach-on-gateway")

    resolved = resolve_prompt_generate_llm_config(organization_id=str(uuid.uuid4()))

    assert resolved.source == "env_override"
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-4-neon"
    assert resolved.api_key is None


def test_resolve_uses_explicit_env_override_on_self_hosted(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "openrouter/openai/gpt-4o-mini")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")

    resolved = resolve_prompt_generate_llm_config()

    assert resolved.source == "env_override"
    assert resolved.provider == "openrouter"
    assert resolved.model_name == "openrouter/openai/gpt-4o-mini"
    assert resolved.api_key == "or-test-key"


def test_resolve_uses_direct_vertex_creds_and_ignores_empty_or_malformed_json(
    monkeypatch, tmp_path
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "futureagiprimary")

    for bad_content in ("{}", "{ }", "not-json", "[]"):
        bad_creds = tmp_path / "bad.json"
        bad_creds.write_text(bad_content, encoding="utf-8")
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(bad_creds))
        with pytest.raises(PromptGenerateCredentialsError):
            resolve_prompt_generate_llm_config(default_model_name="")

    real_creds = tmp_path / "vertex.json"
    real_creds.write_text('{"type": "service_account"}', encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(real_creds))

    resolved = resolve_prompt_generate_llm_config()
    assert resolved.source == "platform_default"
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-3.8-flash"
    assert resolved.api_key is None


def test_resolve_env_override_without_gateway_requires_matching_deployment_key(
    monkeypatch,
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "openrouter/openai/gpt-4o-mini")
    with pytest.raises(PromptGenerateCredentialsError, match="OPENROUTER_API_KEY"):
        resolve_prompt_generate_llm_config()

    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "vertex_ai/gemini-4-neon")
    with pytest.raises(
        PromptGenerateCredentialsError, match="GOOGLE_APPLICATION_CREDENTIALS"
    ):
        resolve_prompt_generate_llm_config()


def test_prompt_generators_construct_lazily_even_when_vertex_env_vars_are_set(
    monkeypatch, tmp_path
):
    """PromptGenerator / PromptSuggestionGenerator must not eagerly fail in __init__
    even if GOOGLE_APPLICATION_CREDENTIALS and GOOGLE_CLOUD_PROJECT are set."""
    _clear_provider_env(monkeypatch)
    creds = tmp_path / "placeholder.json"
    creds.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "futureagiprimary")

    gen = PromptGenerator()
    sug = PromptSuggestionGenerator()
    assert gen.llm is None
    assert sug.llm is None
    assert hasattr(gen, "organization_id")
    assert hasattr(sug, "organization_id")


def test_cloud_openai_and_openrouter_overrides_construct_and_use_gateway(monkeypatch):
    """Cloud overrides for OpenAI (no local key) and OpenRouter (with env key)
    both initialize cleanly and route through the internal gateway."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env-should-not-bypass-gw")

    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=MagicMock(),
        ),
    ):
        llm_openai: Any = LLM(
            provider="openai",
            model_name="gpt-5.1",
            api_key=None,
            org_id=None,
        )
        assert llm_openai.llm_client is None
        assert llm_openai._uses_caller_api_key() is False

        llm_openrouter: Any = LLM(
            provider="openrouter",
            model_name="openrouter/openai/gpt-4o-mini",
            api_key=None,
            org_id=None,
        )
        assert llm_openrouter._uses_caller_api_key() is False

        # Gateway-backed openrouter and xai without vendor keys must also construct cleanly.
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        monkeypatch.delenv("XAI_API_KEY", raising=False)
        llm_openrouter_keyless: Any = LLM(
            provider="openrouter",
            model_name="openrouter/openai/gpt-4o-mini",
            api_key=None,
            org_id=None,
        )
        llm_xai_keyless: Any = LLM(
            provider="xai",
            model_name="grok-3",
            api_key=None,
            org_id=None,
        )
        assert llm_openrouter_keyless.llm_client is None
        assert llm_xai_keyless.llm_client is None


def test_resolve_keeps_bedrock_fallback_on_self_hosted_without_gateway(monkeypatch):
    _clear_provider_env(monkeypatch)
    arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test"
    monkeypatch.setenv("BEDROCK_SONNET_ARN", arn)

    resolved = resolve_prompt_generate_llm_config()

    assert resolved.source == "bedrock_default"
    assert resolved.provider == "aws_bedrock_anthropic"
    assert resolved.model_name == arn
    assert resolved.api_key is None


@pytest.mark.django_db
def test_resolve_never_uses_customer_byok_keys(monkeypatch, organization, workspace):
    _clear_provider_env(monkeypatch)
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key="sk-customer-byok-key",
    )

    with pytest.raises(PromptGenerateCredentialsError):
        resolve_prompt_generate_llm_config(
            default_model_name="",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )

    # On platform gateway, customer BYOK is still completely ignored.
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")
    resolved = resolve_prompt_generate_llm_config(
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )
    assert resolved.source == "platform_default"
    assert resolved.provider == "vertex_ai"
    assert resolved.model_name == "vertex_ai/gemini-3.8-flash"
    assert resolved.api_key is None


def test_resolve_falls_back_to_env_provider_keys_in_deterministic_order(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")

    resolved = resolve_prompt_generate_llm_config(default_model_name="")

    assert resolved.source == "env_fallback"
    assert resolved.provider == "openai"
    assert resolved.model_name == "gpt-4o-mini"
    assert resolved.api_key == "sk-env-openai"


def test_resolve_raises_actionable_error_when_no_credentials_exist(monkeypatch):
    _clear_provider_env(monkeypatch)

    with pytest.raises(PromptGenerateCredentialsError) as exc_info:
        resolve_prompt_generate_llm_config(default_model_name="")

    assert "No platform LLM credentials are configured" in str(exc_info.value)


def test_configure_prompt_generator_llm_omits_org_id_on_llm_and_keeps_billing_org(
    monkeypatch,
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")

    generator = SimpleNamespace(
        _config=ModelConfigs.VERTEX_GEMINI_3_8_FLASH,
        llm=None,
        organization_id=None,
    )
    fake_llm_instance = MagicMock()
    org_id = str(uuid.uuid4())

    with patch(
        "agentic_eval.core.llm.llm.LLM", return_value=fake_llm_instance
    ) as mock_llm:
        resolved = configure_prompt_generator_llm(generator, organization_id=org_id)

    assert resolved.source == "platform_default"
    assert resolved.model_name == "vertex_ai/gemini-3.8-flash"
    assert resolved.provider == "vertex_ai"
    assert resolved.api_key is None
    assert generator.llm is fake_llm_instance
    assert generator.organization_id == org_id
    mock_llm.assert_called_once_with(
        model_name="vertex_ai/gemini-3.8-flash",
        temperature=0.2,
        max_tokens=50000,
        provider="vertex_ai",
        api_key=None,
        org_id=None,
        require_gateway=False,
    )


def test_configure_prompt_generator_llm_replaces_empty_model_with_env_fallback(
    monkeypatch,
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")

    generator = SimpleNamespace(
        _config=SimpleNamespace(
            provider="aws_bedrock_anthropic",
            model_name="",
            temperature=0.2,
            max_tokens=8100,
        ),
        llm=None,
        organization_id=None,
    )
    fake_llm_instance = MagicMock()
    org_id = str(uuid.uuid4())

    with patch(
        "agentic_eval.core.llm.llm.LLM", return_value=fake_llm_instance
    ) as mock_llm:
        resolved = configure_prompt_generator_llm(generator, organization_id=org_id)

    assert resolved.model_name == "gpt-4o-mini"
    assert generator.llm is fake_llm_instance
    assert generator._config.model_name == "gpt-4o-mini"
    assert generator._config.provider == "openai"
    assert generator.organization_id == org_id
    mock_llm.assert_called_once_with(
        model_name="gpt-4o-mini",
        temperature=0.2,
        max_tokens=8100,
        provider="openai",
        api_key="sk-env-openai",
        org_id=None,
        require_gateway=False,
    )


@pytest.mark.asyncio
async def test_gateway_streaming_works_for_direct_prompt_and_records_cost(monkeypatch):
    """Streaming stages on Cloud route through the internal gateway without X-Org-Id
    and record exact usage for AI credit deduction without needing Vertex creds."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _FakeAsyncStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

        async def aclose(self):
            self.closed = True

    stream_chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="You are "),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="helpful."),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=1000, completion_tokens=500, total_tokens=1500
            ),
        ),
    ]
    fake_stream = _FakeAsyncStream(stream_chunks)
    captured_kwargs = {}

    async def fake_create(**kwargs):
        captured_kwargs.update(kwargs)
        return fake_stream

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )

    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            temperature=0.2,
            max_tokens=50000,
            api_key=None,
            org_id=None,
        )

    direct_job = SimpleNamespace(
        kind="generate",
        job_id=f"generate_{uuid.uuid4()}",
        calls=[],
        partial_text=None,
        partial_activity=None,
        partial_position=None,
        denied=False,
        stop_requested=False,
        outcome=None,
    )
    ws_manager = AsyncMock(direct_job=direct_job)

    with patch(
        "agentic_eval.core.llm.llm.litellm.acompletion",
        side_effect=AssertionError("litellm should not be called"),
    ):
        text = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a support prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-1",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )

    assert text == "You are helpful."
    assert fake_stream.closed is True
    assert captured_kwargs["model"] == "vertex_ai/gemini-3.8-flash"
    assert captured_kwargs["stream"] is True
    assert captured_kwargs["stream_options"] == {"include_usage": True}
    assert "X-Org-Id" not in (captured_kwargs["extra_headers"] or {})
    assert captured_kwargs["extra_headers"] == {
        "x-agentcc-config": '{"fallback":{"enabled":false}}'
    }
    expected_cost = calculate_total_cost(
        "vertex_ai/gemini-3.8-flash",
        {"prompt_tokens": 1000, "completion_tokens": 500},
        platform=True,
    )["total_cost"]
    assert len(direct_job.calls) == 1
    assert direct_job.calls[0]["model"] == "vertex_ai/gemini-3.8-flash"
    assert direct_job.calls[0]["actual_cost"] == pytest.approx(expected_cost)
    assert direct_job.calls[0]["actual_cost"] > 0


@pytest.mark.asyncio
async def test_gateway_streaming_mid_stream_failure_is_terminal_no_replay(monkeypatch):
    """A mid-stream failure after emitting frames must NOT retry, replay WS frames,
    or fall back to Gemini 3.7."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    open_count = 0

    class _FailingStream:
        def __init__(self):
            self.step = 0
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.step == 0:
                self.step += 1
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="Partial "),
                            finish_reason=None,
                        )
                    ],
                    usage=None,
                )
            raise RuntimeError("mid-stream disconnect")

        async def aclose(self):
            self.closed = True

    async def fake_create(**_kwargs):
        nonlocal open_count
        open_count += 1
        return _FailingStream()

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    direct_job = SimpleNamespace(
        kind="generate",
        job_id=f"generate_{uuid.uuid4()}",
        calls=[],
        partial_text=None,
        partial_activity=None,
        partial_position=None,
        denied=False,
        stop_requested=False,
        outcome=None,
    )
    ws_manager = AsyncMock(direct_job=direct_job)

    with (
        patch.object(
            LLM,
            "_handle_final_fallback_async",
            side_effect=AssertionError("fallback must not run after stream started"),
        ),
        pytest.raises(RuntimeError, match="mid-stream disconnect"),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-mid",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )

    assert open_count == 1
    statuses = [
        call.kwargs["status"]
        for call in ws_manager.send_generate_prompt_activity_message.await_args_list
    ]
    assert statuses == ["started", "running"]


@pytest.mark.asyncio
async def test_gateway_guardrail_refusal_and_cloud_failure_fail_closed(monkeypatch):
    """Gateway policy refusals and Cloud gateway errors never escape to direct LiteLLM."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-local-should-never-be-used")

    class _GuardrailRefusal(Exception):
        status_code = 403
        body = {
            "error": {
                "code": "guardrail_blocked",
                "type": "permission_error",
                "message": "Blocked by gateway guardrail",
            }
        }

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=_GuardrailRefusal("blocked"))
            )
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="openai",
            model_name="gpt-5.1",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    with (
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            side_effect=AssertionError(
                "litellm must not be called on guardrail refusal"
            ),
        ),
        pytest.raises(ProviderRequestRefusalError),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-guardrail",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )


@pytest.mark.asyncio
async def test_non_direct_ws_stream_stop_records_usage_and_cancels(monkeypatch):
    """Stopping a non-direct WS stream cancels cleanly without emitting completed."""
    import asyncio

    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _StopStream:
        def __init__(self):
            self.closed = False
            self._chunks = [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="First part"),
                            finish_reason=None,
                        )
                    ],
                    usage=SimpleNamespace(
                        prompt_tokens=50, completion_tokens=10, total_tokens=60
                    ),
                ),
            ]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

        async def aclose(self):
            self.closed = True

    stream = _StopStream()
    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=stream))
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    ws_manager.is_generate_prompt_stopped = AsyncMock(return_value=True)

    with pytest.raises(asyncio.CancelledError):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-stop",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )

    assert stream.closed is True
    assert llm.token_usage["prompt_tokens"] == 50
    statuses = [
        call.kwargs["status"]
        for call in ws_manager.send_generate_prompt_activity_message.await_args_list
    ]
    assert statuses == ["started", "stopped"]


@pytest.mark.asyncio
async def test_gateway_preserves_calculated_max_tokens_for_vertex_models(monkeypatch):
    """Vertex gateway calls keep _prepare_completion_payload's capped max_tokens."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    captured = {}

    async def fake_create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="OK"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10, completion_tokens=2, total_tokens=12
            ),
        )

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            max_tokens=50000,
            api_key=None,
            org_id=None,
        )

    with patch.object(
        LLM,
        "_prepare_completion_payload",
        return_value={
            "model": "vertex_ai/gemini-3.8-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 4096,
            "temperature": 0.2,
        },
    ):
        result = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "hi"}]
        )

    assert result == "OK"
    assert captured["max_tokens"] == 4096


@pytest.mark.asyncio
async def test_gateway_streaming_non_direct_ws_records_usage_and_closes_stream(
    monkeypatch,
):
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _FakeAsyncStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

        async def aclose(self):
            self.closed = True

    fake_stream = _FakeAsyncStream(
        [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="Refined prompt"),
                        finish_reason="stop",
                    )
                ],
                usage=SimpleNamespace(
                    prompt_tokens=200, completion_tokens=100, total_tokens=300
                ),
            ),
            SimpleNamespace(choices=[], usage=None),
        ]
    )
    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=fake_stream))
        )
    )

    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    ws_manager.is_improve_prompt_stopped = AsyncMock(return_value=False)

    with patch(
        "agentic_eval.core.llm.llm.litellm.acompletion",
        side_effect=AssertionError("litellm should not be called"),
    ):
        text = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Refine this"}],
            streaming=True,
            type="improve_id",
            uuid="imp-1",
            current_activity="generate_refined_prompt",
            ws_manager=ws_manager,
        )

    assert text == "Refined prompt"
    assert fake_stream.closed is True
    assert llm.token_usage["prompt_tokens"] == 200
    assert llm.token_usage["completion_tokens"] == 100


@pytest.mark.asyncio
async def test_async_generate_prompt_runner_emits_error_when_credentials_missing(
    monkeypatch,
):
    from model_hub.utils.async_generate_prompt_runner import generate_prompt_async

    _clear_provider_env(monkeypatch)
    org_id = str(uuid.uuid4())
    org = SimpleNamespace(id=org_id)
    ws_manager = MagicMock()
    ws_manager.send_generate_prompt_error_message = AsyncMock()

    fake_generator = MagicMock()
    fake_generator._config = SimpleNamespace(
        provider="aws_bedrock_anthropic",
        model_name="",
        temperature=0.2,
        max_tokens=8100,
    )
    fake_generator._generate_prompt_async = AsyncMock()

    with (
        patch(
            "model_hub.utils.async_generate_prompt_runner.Organization.objects.get",
            return_value=org,
        ),
        patch(
            "model_hub.utils.async_generate_prompt_runner.PromptGenerator",
            return_value=fake_generator,
        ),
        patch(
            "model_hub.utils.async_generate_prompt_runner.log_and_deduct_cost_for_api_request",
            None,
        ),
        patch("ee.usage.services.metering.check_usage", None, create=True),
    ):
        await generate_prompt_async(
            description="Write a support prompt",
            generation_id="gen-1",
            organization_id=org_id,
            user_id=str(uuid.uuid4()),
            uid=None,
            workspace=None,
            ws_manager=ws_manager,
        )

    ws_manager.send_generate_prompt_error_message.assert_awaited_once()
    call_kwargs = ws_manager.send_generate_prompt_error_message.call_args.kwargs
    assert call_kwargs["generation_id"] == "gen-1"
    assert "No platform LLM credentials" in call_kwargs["error"]
    fake_generator._generate_prompt_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_llm_given_key_arguments_forwards_byok_key_to_litellm_acompletion(
    monkeypatch,
):
    """Explicit api_key on LLM still forwards to litellm.acompletion."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    llm = LLM(
        provider="openrouter",
        model_name="openrouter/openai/gpt-4o-mini",
        api_key="sk-or-byok-only-key",
    )
    assert llm._given_key_arguments() == {"api_key": "sk-or-byok-only-key"}

    captured = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Improved system prompt"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10, completion_tokens=5, total_tokens=15
            ),
        )

    with patch(
        "agentic_eval.core.llm.llm.litellm.acompletion", side_effect=fake_acompletion
    ):
        result = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Improve this"}],
            response_format=None,
        )

    assert result == "Improved system prompt"
    assert captured["api_key"] == "sk-or-byok-only-key"
    assert captured["model"] == "openrouter/openai/gpt-4o-mini"


def test_llm_given_key_arguments_handles_dict_and_empty_key():
    from agentic_eval.core.llm.llm import LLM

    llm_dict = LLM(
        provider="openai",
        model_name="gpt-4o-mini",
        api_key={"api_key": "sk-dict-key", "api_base": "https://proxy.example/v1"},
    )
    assert llm_dict._given_key_arguments() == {
        "api_key": "sk-dict-key",
        "api_base": "https://proxy.example/v1",
    }

    llm_none = LLM.__new__(LLM)
    llm_none.api_key = None
    assert llm_none._given_key_arguments() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner", "kind", "request_fields"),
    [
        (
            async_generate_prompt_runner,
            "generate",
            {"description": "Write a prompt", "generation_id": "run-1"},
        ),
        (
            async_improve_prompt_runner,
            "improve",
            {
                "original_prompt": "Answer",
                "improvement_suggestions": "Shorter",
                "examples": None,
                "improve_id": "run-1",
            },
        ),
    ],
    ids=["generate", "improve"],
)
async def test_runner_never_sends_the_words_of_a_provider_refusal(
    runner, kind, request_fields
):
    refusal = ProviderRequestRefusalError(
        "not allowed for arn:aws:bedrock:us-east-1:123456789012:inference-profile/x",
        status_code=400,
    )
    generator = SimpleNamespace(
        **{f"_{kind}_prompt_async": AsyncMock(side_effect=refusal)}
    )
    ws_manager = AsyncMock(direct_job=None)

    with (
        patch.object(
            runner.Organization.objects, "get", return_value=SimpleNamespace(id="org-1")
        ),
        patch.object(runner, "close_old_connections"),
        patch("channels.db.close_old_connections"),
        patch.object(runner, "log_and_deduct_cost_for_api_request", None),
        patch.object(runner, "PromptGenerator", return_value=generator),
        patch("model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm"),
        patch("ee.usage.services.metering.check_usage", None, create=True),
    ):
        await getattr(runner, f"{kind}_prompt_async")(
            organization_id="org-1",
            user_id="user-1",
            uid=None,
            workspace=None,
            ws_manager=ws_manager,
            **request_fields,
        )

    send = getattr(ws_manager, f"send_{kind}_prompt_error_message")
    send.assert_awaited_once()
    assert send.await_args.kwargs["error"] == PROVIDER_REFUSED_MESSAGE


@pytest.mark.asyncio
async def test_cloud_gateway_stream_error_fails_closed_without_litellm_escape(
    monkeypatch,
):
    """On Cloud, a gateway failure on streaming must NOT escape to local LiteLLM
    or Gemini 3.7 fallback even if local credentials exist."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-local-must-not-run")

    fake_gw_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=RuntimeError("gateway 502"))
            )
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw_client,
        ),
    ):
        llm = LLM(
            provider="openai",
            model_name="gpt-5.1",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            side_effect=AssertionError("litellm must not run on Cloud gateway failure"),
        ),
        patch.object(
            LLM,
            "_handle_final_fallback_async",
            side_effect=AssertionError(
                "final fallback must not run on Cloud gateway failure"
            ),
        ),
        pytest.raises(RuntimeError, match="gateway 502"),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write a prompt"}],
            streaming=True,
            type="generation_id",
            uuid="gen-cloud-502",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )


@pytest.mark.django_db(transaction=True)
def test_analyze_prompt_admits_emits_credits_and_refunds_on_failure(
    auth_client, organization, workspace, monkeypatch
):
    """Prompt Suggestions (analyze-prompt) checks usage, logs APICallLog,
    emits AI credit UsageEvent on success, and refunds on failure."""
    from ee.usage.models.usage import APICallLog

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")

    emitted: list[Any] = []

    class _FakeSuggestionAgent:
        def __init__(self):
            self.organization_id = None
            self.llm = SimpleNamespace(
                cost={"total_cost": 0.012},
                token_usage={"prompt_tokens": 100, "completion_tokens": 50},
                model_name="vertex_ai/gemini-3.8-flash",
            )

        def _prompt_suggestion(self, payload):
            return f"Make {payload['prompt']} stricter."

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _FakeSuggestionAgent,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda agent, organization_id=None, workspace_id=None: setattr(
            agent, "organization_id", organization_id
        ),
    )

    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ) as mock_check,
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        resp = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )

    assert resp.status_code == 200
    assert mock_check.called
    assert len(emitted) == 1
    assert emitted[0].org_id == str(organization.id)
    assert emitted[0].properties["source"] == "analyze_prompt"
    assert emitted[0].properties["raw_cost_usd"] == "0.012"
    assert APICallLog.objects.filter(
        organization=organization, source="analyze_prompt", status="success"
    ).exists()

    # Failure path marks call_log_row ERROR and refunds deducted cost.
    class _FailingSuggestionAgent(_FakeSuggestionAgent):
        def _prompt_suggestion(self, payload):
            raise RuntimeError("suggestion failed")

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _FailingSuggestionAgent,
    )
    fake_row = MagicMock(status="processing", deducted_cost=1.5)
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=fake_row,
        ),
        patch("ee.usage.utils.usage_entries.refund_cost_for_api_call") as mock_refund,
    ):
        fail_resp = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )

    assert fail_resp.status_code == 400
    assert fake_row.status == "error"
    mock_refund.assert_called_once_with(fake_row)


def test_cloud_without_gateway_key_fails_closed_instead_of_env_fallback(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-must-not-run-on-cloud")
    monkeypatch.setenv(
        "BEDROCK_SONNET_ARN",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test",
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: True
    )

    with pytest.raises(
        PromptGenerateCredentialsError, match="AGENTCC_INTERNAL_API_KEY"
    ):
        resolve_prompt_generate_llm_config()


def test_sync_cloud_gateway_and_503_guardrail_fail_closed(monkeypatch):
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _GuardrailUnavailable(Exception):
        status_code = 503
        body = {
            "error": {
                "code": "guardrail_unavailable",
                "type": "service_unavailable",
                "message": "Guardrail service unavailable",
            }
        }

    fake_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=MagicMock(side_effect=_GuardrailUnavailable("down"))
            )
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=fake_gw,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=MagicMock(),
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch.object(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0)),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion",
            side_effect=AssertionError("litellm must not run on guardrail 503"),
        ),
        patch.object(
            LLM,
            "_handle_final_fallback",
            side_effect=AssertionError("Gemini 3.7 fallback must not run on 503"),
        ),
        pytest.raises(_GuardrailUnavailable),
    ):
        llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])

    # Generic gateway 500 on Cloud with require_gateway=True must also fail closed
    # on both sync and non-direct async paths (never escaping to direct LiteLLM).
    sync_500_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=MagicMock(side_effect=RuntimeError("gateway 500"))
            )
        )
    )
    async_500_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=RuntimeError("async gateway 500"))
            )
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=sync_500_gw,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=async_500_gw,
        ),
    ):
        cloud_llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch.object(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0)),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion",
            side_effect=AssertionError("sync litellm must not run on Cloud"),
        ),
        patch.object(
            LLM,
            "_handle_final_fallback",
            side_effect=AssertionError("sync fallback must not run on Cloud"),
        ),
        pytest.raises(RuntimeError, match="gateway 500"),
    ):
        cloud_llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch.object(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0)),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            side_effect=AssertionError("async litellm must not run on Cloud"),
        ),
        patch.object(
            LLM,
            "_handle_final_fallback_async",
            side_effect=AssertionError("async fallback must not run on Cloud"),
        ),
        pytest.raises(RuntimeError, match="async gateway 500"),
    ):
        asyncio.run(
            cloud_llm._get_completion_content_async(
                messages=[{"role": "user", "content": "hi"}],
                streaming=False,
                ws_manager=None,
            )
        )


@pytest.mark.asyncio
async def test_direct_job_does_not_retry_past_unresolved_attempt(monkeypatch):
    """Once a direct_job call records actual_cost=None, retries stop immediately
    so a subsequent success can never settle done with zero usage events."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    attempts = 0

    async def flaky_create(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("transient timeout")
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Plan"),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10, completion_tokens=5, total_tokens=15
            ),
        )

    fake_gw = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=flaky_create))
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    direct_job = SimpleNamespace(
        kind="generate",
        job_id=f"generate_{uuid.uuid4()}",
        calls=[],
        partial_text=None,
        partial_activity=None,
        partial_position=None,
        denied=False,
        stop_requested=False,
        outcome=None,
    )
    ws_manager = AsyncMock(direct_job=direct_job)

    with (
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch.object(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0)),
        pytest.raises(TimeoutError),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Plan"}],
            streaming=False,
            ws_manager=ws_manager,
        )

    assert attempts == 1
    assert len(direct_job.calls) == 1
    assert direct_job.calls[0]["actual_cost"] is None


@pytest.mark.asyncio
async def test_non_direct_gateway_stream_without_usage_fails_and_generator_never_publishes_empty(
    monkeypatch,
):
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    class _NoUsageStream:
        def __init__(self):
            self.closed = False
            self._chunks = [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="Prompt text"),
                            finish_reason="stop",
                        )
                    ],
                    usage=None,
                )
            ]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._chunks:
                raise StopAsyncIteration
            return self._chunks.pop(0)

        async def aclose(self):
            self.closed = True

    stream = _NoUsageStream()
    fake_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=stream))
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_gw,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
        )

    ws_manager = AsyncMock(direct_job=None)
    ws_manager.is_generate_prompt_stopped = AsyncMock(return_value=False)

    with pytest.raises(ValueError, match="billable usage"):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Write"}],
            streaming=True,
            type="generation_id",
            uuid="gen-no-usage",
            current_activity="generate_initial_prompt",
            ws_manager=ws_manager,
        )

    assert stream.closed is True
    statuses = [
        call.kwargs["status"]
        for call in ws_manager.send_generate_prompt_activity_message.await_args_list
    ]
    assert statuses == ["started", "running", "error"]

    # Non-direct PromptGenerator must never send completed on an empty generation stage.
    gen: Any = PromptGenerator.__new__(PromptGenerator)
    gen.llm = None
    gen.organization_id = "org-1"
    gen._get_analysis_and_planning_async = AsyncMock(return_value="plan")
    gen._generate_prompt_content_async = AsyncMock(return_value="")
    gen_ws = AsyncMock(direct_job=None)
    with pytest.raises(ValueError, match="stage returned no text"):
        await gen._generate_prompt_async(
            description="Write a prompt",
            generation_id="gen-empty",
            organization_id="org-1",
            ws_manager=gen_ws,
        )
    gen_ws.send_generate_prompt_completed_message.assert_not_awaited()


@pytest.mark.django_db(transaction=True)
def test_analyze_prompt_rejects_incomplete_usage_and_billing_errors_without_success(
    auth_client, organization, workspace, monkeypatch
):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")

    class _IncompleteUsageAgent:
        def __init__(self):
            self.organization_id = None
            self.llm = SimpleNamespace(
                _call_counts={"calls": 3, "own_key": 0, "missing_usage": 1},
                cost={"total_cost": 0.008, "pricing_source": "available_models"},
                token_usage={"prompt_tokens": 100, "completion_tokens": 50},
                model_name="vertex_ai/gemini-3.8-flash",
            )

        def _prompt_suggestion(self, payload):
            return "Suggestion"

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _IncompleteUsageAgent,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda agent, organization_id=None, workspace_id=None: setattr(
            agent, "organization_id", organization_id
        ),
    )

    fake_row = MagicMock(status="processing", deducted_cost=1.0, config="{}")
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=fake_row,
        ),
        patch("ee.usage.services.emitter.emit") as mock_emit,
        patch("ee.usage.utils.usage_entries.refund_cost_for_api_call") as mock_refund,
    ):
        resp = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )

    assert resp.status_code == 400
    assert fake_row.status == "error"
    mock_emit.assert_not_called()
    mock_refund.assert_called_once_with(fake_row)


@pytest.mark.parametrize("provider_override", ["vllm", "xai"])
@pytest.mark.asyncio
async def test_cloud_vllm_and_xai_overrides_route_via_gateway_never_direct(
    monkeypatch, provider_override
):
    """Cloud require_gateway=True must route vllm/xai overrides through the
    internal gateway instead of bypassing to direct provider clients."""
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    gw_response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="Gateway answer"),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=8, total_tokens=20),
    )
    fake_sync_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=MagicMock(return_value=gw_response))
        )
    )
    fake_async_gw = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(return_value=gw_response))
        )
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=fake_sync_gw,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=fake_async_gw,
        ),
    ):
        llm = LLM(
            provider=provider_override,
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch.object(
            LLM,
            "_handle_vllm_completion",
            side_effect=AssertionError("direct vllm must not run on Cloud"),
        ),
    ):
        sync_out = llm._get_completion_content(
            messages=[{"role": "user", "content": "hi"}]
        )
        async_out = await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "hi"}],
            streaming=False,
            ws_manager=None,
        )

    assert sync_out == "Gateway answer"
    assert async_out == "Gateway answer"
    fake_sync_gw.chat.completions.create.assert_called_once()
    fake_async_gw.chat.completions.create.assert_awaited_once()


@pytest.mark.django_db(transaction=True)
def test_direct_prompt_settlement_refuses_done_with_zero_calls(
    organization, monkeypatch
):
    from ee.usage.models.usage import APICallLog
    from model_hub.utils import direct_prompt_settlement as terminal

    job_uuid = uuid.uuid4()
    job = SimpleNamespace(kind="generate", job_id=f"generate_{job_uuid}", calls=[])
    row = APICallLog.objects.create(
        log_id=job_uuid,
        organization=organization,
        status="processing",
        cost=0,
        deducted_cost=0.5,
        config="{}",
        source="run_prompt_gen",
    )
    emit_mock, alert_mock = MagicMock(), MagicMock()
    monkeypatch.setattr(terminal, "_emit", emit_mock)
    monkeypatch.setattr(terminal, "_alert", alert_mock)

    outcome, fresh = terminal._settle(row.pk, "done", job, 10, {})
    assert (outcome, fresh) == ("failed", True)
    emit_mock.assert_not_called()
    alert_mock.assert_called_once_with(row.log_id, "done_unresolved")


@pytest.mark.asyncio
async def test_metered_prompt_disables_openai_sdk_hidden_retries(monkeypatch):
    """Real AsyncOpenAI(max_retries=2) must make only 1 HTTP attempt when
    called from a metered direct prompt job (no silent second HTTP call)."""
    import httpx
    from openai import APITimeoutError, AsyncOpenAI

    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    http_attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_attempts
        http_attempts += 1
        if http_attempts == 1:
            raise httpx.ReadTimeout("simulated read timeout", request=request)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "vertex_ai/gemini-3.8-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        )

    real_async_client = AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=2,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=MagicMock(),
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=real_async_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    direct_job = SimpleNamespace(
        kind="generate",
        job_id=f"generate_{uuid.uuid4()}",
        calls=[],
        partial_text=None,
        partial_activity=None,
        partial_position=None,
        denied=False,
        stop_requested=False,
        outcome=None,
    )
    ws_manager = AsyncMock(direct_job=direct_job)
    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        pytest.raises(APITimeoutError),
    ):
        await llm._get_completion_content_async(
            messages=[{"role": "user", "content": "Plan"}],
            streaming=False,
            ws_manager=ws_manager,
        )

    assert http_attempts == 1
    assert len(direct_job.calls) == 1
    assert direct_job.calls[0]["actual_cost"] is None
    await real_async_client.close()


@pytest.mark.parametrize(
    "stage3_behavior",
    ["guardrail_503", "truncated_length", "empty_suggestion"],
)
def test_prompt_suggestion_generator_rejects_failed_truncated_or_empty_stage(
    monkeypatch, stage3_behavior
):
    sug: Any = PromptSuggestionGenerator()
    calls = 0

    class _FakeLLM:
        def __init__(self):
            self.last_finish_reason = "stop"

        def _get_completion_content(self, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.last_finish_reason = "stop"
                return "<analysis>Needs specificity</analysis>"
            if calls == 2:
                self.last_finish_reason = "stop"
                return "<suggestion>Be specific</suggestion>"
            if stage3_behavior == "guardrail_503":
                raise RuntimeError("503 guardrail_unavailable")
            if stage3_behavior == "truncated_length":
                self.last_finish_reason = "length"
                return "<suggestion>Cut off mid sentence"
            self.last_finish_reason = "stop"
            return "<suggestion>   </suggestion>"

    sug.llm = _FakeLLM()
    with pytest.raises((RuntimeError, ValueError)):
        sug._prompt_suggestion(
            {"prompt": "Hello", "example": "World", "feedback": "Improve"}
        )


@pytest.mark.django_db(transaction=True)
def test_analyze_prompt_atomic_settlement_for_emit_and_save_failures(
    auth_client, organization, workspace, monkeypatch
):
    from ee.usage.models.usage import APICallLog

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")

    class _GoodSuggestionAgent:
        def __init__(self):
            self.organization_id = None
            self.llm = SimpleNamespace(
                _call_counts={"calls": 3, "own_key": 0, "missing_usage": 0},
                cost={"total_cost": 0.01, "pricing_source": "available_models"},
                token_usage={"prompt_tokens": 100, "completion_tokens": 50},
                model_name="vertex_ai/gemini-3.8-flash",
            )

        def _prompt_suggestion(self, payload):
            return "Use clear bulleted steps."

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _GoodSuggestionAgent,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda agent, organization_id=None, workspace_id=None: setattr(
            agent, "organization_id", organization_id
        ),
    )

    # 1. Missing request organization -> HTTP 403, never runs unbilled or falls back to user.organization
    with (
        patch(
            "model_hub.views.prompt_template.request_organization", return_value=None
        ),
        patch("ee.usage.services.emitter.emit") as mock_emit_no_org,
    ):
        resp_no_org = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )
    assert resp_no_org.status_code == 403
    mock_emit_no_org.assert_not_called()

    # 2. Failed DB log save -> HTTP 400 and ZERO emitted usage events (on_commit never fires)
    fake_row_save_fail = MagicMock(
        log_id=uuid.uuid4(), status="processing", deducted_cost=1.0, config="{}"
    )
    fake_row_save_fail.save.side_effect = RuntimeError("db write failed")
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch(
            "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
            return_value=fake_row_save_fail,
        ),
        patch("ee.usage.services.emitter.emit") as mock_emit_save_fail,
        patch("ee.usage.utils.usage_entries.refund_cost_for_api_call") as mock_refund_2,
    ):
        resp_save_fail = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )
    assert resp_save_fail.status_code == 400
    mock_emit_save_fail.assert_not_called()
    mock_refund_2.assert_called_once_with(fake_row_save_fail)

    # 3. Successful save persists usage_event in APICallLog.config and emits on commit
    emitted_events: list[Any] = []
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
        patch("ee.usage.services.emitter.emit", side_effect=emitted_events.append),
    ):
        resp_ok = auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello", "explanation": "Be clearer"},
            format="json",
        )
    assert resp_ok.status_code == 200
    assert len(emitted_events) == 1
    row = (
        APICallLog.objects.filter(organization=organization, source="analyze_prompt")
        .order_by("-created_at")
        .first()
    )
    assert row is not None and row.status == "success"
    assert '"usage_event"' in (row.config or "")


@pytest.mark.asyncio
async def test_cloud_gateway_null_json_200_never_escapes_to_litellm(monkeypatch):
    """If the internal gateway returns HTTP 200 JSON null (None from OpenAI SDK),
    Cloud require_gateway=True must fail closed and never invoke direct LiteLLM."""
    import httpx
    from openai import AsyncOpenAI, OpenAI

    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    sync_client = OpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=0,
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=b"null")
            )
        ),
    )
    async_client = AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=0,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, content=b"null")
            )
        ),
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=sync_client,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=async_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-3.8-flash",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion",
            side_effect=AssertionError("sync litellm must not run on gateway null"),
        ),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            side_effect=AssertionError("async litellm must not run on gateway null"),
        ),
    ):
        with pytest.raises(ValueError, match="empty response"):
            llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])
        with pytest.raises(ValueError, match="empty response"):
            await llm._get_completion_content_async(
                messages=[{"role": "user", "content": "hi"}],
                streaming=False,
                ws_manager=None,
            )

    sync_client.close()
    await async_client.close()


@pytest.mark.django_db(transaction=True)
def test_analyze_prompt_cloud_fails_before_inference_when_billing_dependency_missing(
    auth_client, monkeypatch
):
    """On Cloud, missing billing dependencies (e.g., UsageEvent unavailable)
    must fail with HTTP 503 BEFORE any LLM inference runs."""
    import sys
    import types

    from ee.usage.models.usage import APICallLog

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "gw-internal-test-key")
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm._is_cloud_deployment", lambda: True
    )

    called = False

    class _MustNotRunAgent:
        def __init__(self):
            self.organization_id = None
            self.llm = None

        def _prompt_suggestion(self, payload):
            nonlocal called
            called = True
            return "Should never execute"

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        _MustNotRunAgent,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda agent, organization_id=None, workspace_id=None: setattr(
            agent, "organization_id", organization_id
        ),
    )
    # Simulate ee.usage.schemas.events failing to expose UsageEvent at runtime.
    broken_events_mod = types.ModuleType("ee.usage.schemas.events")
    monkeypatch.setitem(sys.modules, "ee.usage.schemas.events", broken_events_mod)

    resp = auth_client.post(
        "/model-hub/prompt-templates/analyze-prompt/",
        {"prompt": "Hello", "explanation": "Be clearer"},
        format="json",
    )
    assert resp.status_code == 503
    assert called is False
    assert not APICallLog.objects.filter(
        source="analyze_prompt", status="success"
    ).exists()


@pytest.mark.asyncio
async def test_gateway_disables_fallback_and_rejects_model_substitution(monkeypatch):
    """Metered prompt calls send x-agentcc-config fallback disabled and reject
    both x-agentcc-fallback-used: true and silent cross-model substitutions."""
    import httpx
    from openai import AsyncOpenAI, OpenAI

    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)
    seen_configs: list[str] = []

    def _make_handler(*, fallback_header: bool):
        def _handler(request: httpx.Request) -> httpx.Response:
            seen_configs.append(request.headers.get("x-agentcc-config", ""))
            headers: dict[str, str] = {}
            if fallback_header:
                headers["x-agentcc-fallback-used"] = "true"
            if (
                b'"stream":true' in request.content
                or b'"stream": true' in request.content
            ):
                headers["content-type"] = "text/event-stream"
                body = (
                    b'data: {"id":"1","object":"chat.completion.chunk","created":1,'
                    b'"model":"vertex_ai/gemini-3.7-flash","choices":[{"index":0,'
                    b'"delta":{"content":"fallback text"},"finish_reason":"stop"}],'
                    b'"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}\n\n'
                    b"data: [DONE]\n\n"
                )
                return httpx.Response(200, headers=headers, content=body)
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "id": "chatcmpl-fb",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "vertex_ai/gemini-3.7-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "fallback"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 500,
                        "total_tokens": 1500,
                    },
                },
            )

        return _handler

    for fallback_header in (True, False):
        sync_client = OpenAI(
            base_url="http://gateway.test/v1",
            api_key="gw-internal-test-key",
            max_retries=0,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    _make_handler(fallback_header=fallback_header)
                )
            ),
        )
        async_client = AsyncOpenAI(
            base_url="http://gateway.test/v1",
            api_key="gw-internal-test-key",
            max_retries=0,
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    _make_handler(fallback_header=fallback_header)
                )
            ),
        )
        with (
            patch(
                "ee.usage.services.gateway_llm_client.get_gateway_client",
                return_value=sync_client,
            ),
            patch(
                "ee.usage.services.gateway_llm_client.get_async_gateway_client",
                return_value=async_client,
            ),
        ):
            llm = LLM(
                provider="vertex_ai",
                model_name="vertex_ai/gemini-4-neon",
                api_key=None,
                org_id=None,
                require_gateway=True,
            )

        direct_job = SimpleNamespace(
            kind="generate",
            job_id=f"generate_{uuid.uuid4()}",
            calls=[],
            partial_text=None,
            partial_activity=None,
            partial_position=None,
            denied=False,
            stop_requested=False,
            outcome=None,
        )
        ws_manager = AsyncMock(direct_job=direct_job)
        with (
            patch.object(LLM, "_is_cloud_deployment", return_value=True),
            patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        ):
            with pytest.raises(ValueError, match="substituted"):
                llm._get_completion_content(
                    messages=[{"role": "user", "content": "hi"}]
                )
            with pytest.raises(ValueError, match="substituted"):
                await llm._get_completion_content_async(
                    messages=[{"role": "user", "content": "Plan"}],
                    streaming=False,
                    ws_manager=ws_manager,
                )
            direct_job_stream = SimpleNamespace(
                kind="generate",
                job_id=f"generate_{uuid.uuid4()}",
                calls=[],
                partial_text=None,
                partial_activity=None,
                partial_position=None,
                denied=False,
                stop_requested=False,
                outcome=None,
            )
            ws_stream = AsyncMock(direct_job=direct_job_stream)
            with pytest.raises(ValueError, match="substituted"):
                await llm._get_completion_content_async(
                    messages=[{"role": "user", "content": "Write"}],
                    streaming=True,
                    type="generation_id",
                    uuid=direct_job_stream.job_id,
                    current_activity="generate_initial_prompt",
                    ws_manager=ws_stream,
                )
            if fallback_header:
                ws_stream.send_generate_prompt_activity_message.assert_not_awaited()
            else:
                statuses = [
                    c.kwargs["status"]
                    for c in ws_stream.send_generate_prompt_activity_message.await_args_list
                ]
                assert "running" not in statuses and "completed" not in statuses

        sync_client.close()
        await async_client.close()

    assert len(seen_configs) == 6
    assert all(cfg == '{"fallback":{"enabled":false}}' for cfg in seen_configs)


@pytest.mark.asyncio
async def test_gateway_rejects_differently_priced_aliases_and_model_used_header(
    monkeypatch,
):
    """Cross-provider aliases, differently priced snapshots, and x-agentcc-model-used
    header substitutions (even without fallback flag or body model) must be rejected."""
    import httpx
    from openai import AsyncOpenAI, OpenAI

    from agentic_eval.core.llm import direct_metering
    from agentic_eval.core.llm.llm import LLM

    _clear_provider_env(monkeypatch)

    # 1. Provider-prefix mismatch & differently priced snapshot must be rejected.
    assert (
        direct_metering.models_match(
            "vertex_ai/gemini-3.8-flash", "openrouter/gemini-3.8-flash"
        )
        is False
    )
    assert (
        direct_metering.models_match("openrouter/openai/gpt-4o", "gpt-4o-2024-05-13")
        is False
    )
    # Differently priced cached_input_per_1M_tokens and unpriced aliases must be rejected.
    assert (
        direct_metering.models_match(
            "openrouter/anthropic/claude-opus-5.5", "claude-opus-5.5"
        )
        is False
    )
    assert (
        direct_metering.models_match(
            "vertex_ai/unknown-synthetic-model", "unknown-synthetic-model"
        )
        is False
    )
    # Exact model and identically priced prefixless Vertex alias still match.
    assert (
        direct_metering.models_match("vertex_ai/gemini-3.8-flash", "gemini-3.8-flash")
        is True
    )

    # 2. x-agentcc-model-used header mismatch with NO fallback flag and NO body model
    #    must be rejected across sync, async non-streaming, and streaming paths.
    def _header_only_handler(request: httpx.Request) -> httpx.Response:
        headers = {"x-agentcc-model-used": "gemini-3.7-flash"}
        if b'"stream":true' in request.content or b'"stream": true' in request.content:
            headers["content-type"] = "text/event-stream"
            body = (
                b'data: {"id":"1","object":"chat.completion.chunk","created":1,'
                b'"choices":[{"index":0,"delta":{"content":"sub"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}\n\n'
                b"data: [DONE]\n\n"
            )
            return httpx.Response(200, headers=headers, content=body)
        return httpx.Response(
            200,
            headers=headers,
            json={
                "id": "chatcmpl-hdr",
                "object": "chat.completion",
                "created": 1700000000,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "sub"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "total_tokens": 1500,
                },
            },
        )

    sync_client = OpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(_header_only_handler)),
    )
    async_client = AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="gw-internal-test-key",
        max_retries=0,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(_header_only_handler)
        ),
    )
    with (
        patch(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            return_value=sync_client,
        ),
        patch(
            "ee.usage.services.gateway_llm_client.get_async_gateway_client",
            return_value=async_client,
        ),
    ):
        llm = LLM(
            provider="vertex_ai",
            model_name="vertex_ai/gemini-4-neon",
            api_key=None,
            org_id=None,
            require_gateway=True,
        )

    with (
        patch.object(LLM, "_is_cloud_deployment", return_value=True),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
    ):
        with pytest.raises(ValueError, match="substituted"):
            llm._get_completion_content(messages=[{"role": "user", "content": "hi"}])
        with pytest.raises(ValueError, match="substituted"):
            await llm._get_completion_content_async(
                messages=[{"role": "user", "content": "Plan"}],
                streaming=False,
                ws_manager=None,
            )
        ws_stream = AsyncMock(direct_job=None)
        with pytest.raises(ValueError, match="substituted"):
            await llm._get_completion_content_async(
                messages=[{"role": "user", "content": "Write"}],
                streaming=True,
                type="generation_id",
                uuid="gen-hdr-sub",
                current_activity="generate_initial_prompt",
                ws_manager=ws_stream,
            )
        ws_stream.send_generate_prompt_activity_message.assert_not_awaited()

    sync_client.close()
    await async_client.close()


@pytest.mark.asyncio
async def test_non_direct_generate_rejects_planning_missing_usage():
    gen: Any = PromptGenerator.__new__(PromptGenerator)
    gen.organization_id = "org-1"
    gen.llm = SimpleNamespace(
        _call_counts={"calls": 1, "own_key": 0, "missing_usage": 1},
        cost={"total_cost": 0.0, "pricing_source": "available_models"},
    )
    gen._get_analysis_and_planning_async = AsyncMock(return_value="Valid plan")
    gen._generate_prompt_content_async = AsyncMock(return_value="Final prompt")
    ws_manager = AsyncMock(direct_job=None)

    with pytest.raises(ValueError, match="complete billable usage"):
        await gen._generate_prompt_async(
            description="Write a prompt",
            generation_id="gen-missing-plan-usage",
            organization_id="org-1",
            ws_manager=ws_manager,
        )

    gen._generate_prompt_content_async.assert_not_awaited()
    ws_manager.send_generate_prompt_completed_message.assert_not_awaited()
