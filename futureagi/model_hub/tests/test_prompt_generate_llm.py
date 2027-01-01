"""Unit tests for internal platform prompt generation / improvement LLM resolution."""

import uuid
from types import SimpleNamespace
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
    for var in (
        "AGENTCC_INTERNAL_API_KEY",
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


def test_resolve_uses_direct_vertex_creds_and_ignores_empty_placeholder_json(
    monkeypatch, tmp_path
):
    _clear_provider_env(monkeypatch)
    empty_creds = tmp_path / "empty.json"
    empty_creds.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(empty_creds))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "futureagiprimary")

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
    assert captured_kwargs["extra_headers"] is None
    expected_cost = calculate_total_cost(
        "vertex_ai/gemini-3.8-flash",
        {"prompt_tokens": 1000, "completion_tokens": 500},
    )["total_cost"]
    assert len(direct_job.calls) == 1
    assert direct_job.calls[0]["model"] == "vertex_ai/gemini-3.8-flash"
    assert direct_job.calls[0]["actual_cost"] == pytest.approx(expected_cost)
    assert direct_job.calls[0]["actual_cost"] > 0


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
