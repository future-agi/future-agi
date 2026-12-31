"""Unit tests for prompt generation / improvement LLM model resolution."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.utils import timezone

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from model_hub.models.api_key import ApiKey
from model_hub.utils import async_generate_prompt_runner, async_improve_prompt_runner
from model_hub.utils.direct_prompt_settlement import PROVIDER_REFUSED_MESSAGE
from model_hub.utils.prompt_generate_llm import (
    PromptGenerateCredentialsError,
    _lookup_org_byok_key,
    configure_prompt_generator_llm,
    resolve_prompt_generate_llm_config,
)


def _clear_provider_env(monkeypatch):
    for var in (
        "PROMPT_GENERATE_MODEL",
        "PROMPT_GENERATE_PROVIDER",
        "BEDROCK_SONNET_ARN",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def test_resolve_uses_explicit_env_override_first(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("PROMPT_GENERATE_MODEL", "openrouter/openai/gpt-4o-mini")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key", return_value=None
    ):
        resolved = resolve_prompt_generate_llm_config()

    assert resolved.source == "env_override"
    assert resolved.provider == "openrouter"
    assert resolved.model_name == "openrouter/openai/gpt-4o-mini"
    assert resolved.api_key == "or-test-key"


def test_resolve_keeps_bedrock_default_when_configured(monkeypatch):
    _clear_provider_env(monkeypatch)
    arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/test"
    monkeypatch.setenv("BEDROCK_SONNET_ARN", arn)

    resolved = resolve_prompt_generate_llm_config()

    assert resolved.source == "bedrock_default"
    assert resolved.provider == "aws_bedrock_anthropic"
    assert resolved.model_name == arn
    assert resolved.api_key is None


def test_resolve_falls_back_to_org_byok_when_bedrock_empty(monkeypatch):
    _clear_provider_env(monkeypatch)

    def fake_lookup(provider, organization_id=None, workspace_id=None):
        if provider == "openai":
            return "sk-org-byok-openai"
        return None

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
        side_effect=fake_lookup,
    ):
        resolved = resolve_prompt_generate_llm_config(
            default_model_name="",
            organization_id=str(uuid.uuid4()),
            workspace_id=str(uuid.uuid4()),
        )

    assert resolved.source == "org_byok_fallback"
    assert resolved.provider == "openai"
    assert resolved.model_name == "gpt-4o-mini"
    assert resolved.api_key == "sk-org-byok-openai"


def test_resolve_falls_back_to_env_provider_keys_in_deterministic_order(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")

    with patch(
        "model_hub.utils.prompt_generate_llm._lookup_org_byok_key", return_value=None
    ):
        resolved = resolve_prompt_generate_llm_config(default_model_name="")

    assert resolved.source == "env_fallback"
    assert resolved.provider == "openai"
    assert resolved.model_name == "gpt-4o-mini"
    assert resolved.api_key == "sk-env-openai"


def test_resolve_raises_actionable_error_when_no_credentials_exist(monkeypatch):
    _clear_provider_env(monkeypatch)

    with (
        patch(
            "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
            return_value=None,
        ),
        pytest.raises(PromptGenerateCredentialsError) as exc_info,
    ):
        resolve_prompt_generate_llm_config(default_model_name="")

    assert "No LLM provider credentials are configured" in str(exc_info.value)


def test_configure_prompt_generator_llm_replaces_empty_model(monkeypatch):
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

    with (
        patch(
            "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
            return_value=None,
        ),
        patch(
            "agentic_eval.core.llm.llm.LLM", return_value=fake_llm_instance
        ) as mock_llm,
    ):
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
        org_id=org_id,
    )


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
            "model_hub.utils.prompt_generate_llm._lookup_org_byok_key",
            return_value=None,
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
    assert "No LLM provider credentials" in call_kwargs["error"]
    fake_generator._generate_prompt_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_llm_given_key_arguments_forwards_byok_key_to_litellm_acompletion(
    monkeypatch,
):
    """BYOK-only Prompt Generate/Improve passes explicit api_key to litellm.acompletion."""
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


@pytest.mark.django_db
def test_org_key_the_provider_rejected_is_skipped_until_it_works_again(
    organization, workspace
):
    row = ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key="sk-customer-saved",
        auth_failed_at=timezone.now(),
    )
    scope = {"organization_id": organization.id, "workspace_id": workspace.id}

    assert _lookup_org_byok_key("openai", **scope) is None

    ApiKey.no_workspace_objects.filter(pk=row.pk).update(auth_failed_at=None)
    assert _lookup_org_byok_key("openai", **scope) == "sk-customer-saved"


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
