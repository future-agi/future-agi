"""Regression tests for saved-credential follow-up checks.

Covers:
* Case-insensitive refusal of disallowed credential fields and secret
  references in saved configs, payloads, Azure AD tokens, and Vertex AI rows.
* Evaluator ``LLM.call_llm`` provider normalization and provider pinning for
  both dict and string saved credentials.
* Aligned flat credential shape between validation and persistence in
  ``EditCustomModel.patch`` and ``validate_model_working``.
* Legacy ``RunPrompt`` audio paths (``_litellm_response_old``,
  ``_litellm_response_async_old``, ``_speech_response``, and
  ``_transcription_response``) kept in step with the live audio handlers.
"""

import json
import re
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import litellm
import socket

import pytest

from agentic_eval.core_evals.run_prompt import litellm_response as lr_module
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    CUSTOM_ENDPOINT_NOT_SUPPORTED,
    DISALLOWED_CREDENTIAL_FIELDS,
    PROVIDER_UNKNOWN,
    VERTEX_CREDENTIALS_REQUIRED,
    CustomModelCredentialError,
    check_litellm_payload_credentials,
    custom_model_credential_error,
    disallowed_credential_fields,
    literal_azure_ad_token,
    service_account_info,
)

EDIT_URL = "/model-hub/custom_models/edit/"


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in {
            "org-endpoint.example.test",
            "synthetic.openai.azure.com",
            "custom-endpoint.example.test",
        }:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


USER_KEY = "synthetic-user-key"
API_BASE = "https://org-endpoint.example.test/v1"
CUSTOM_ENDPOINT = "https://custom-endpoint.example.test/v1/chat/completions"
AZURE_BASE = "https://synthetic.openai.azure.com"
BEDROCK_MODEL = "bedrock/anthropic.claude-3-haiku-20240307-v1:0"
VERTEX_MODEL = "vertex_ai/gemini-2.5-pro"
PROMPT = [{"role": "user", "content": "Score this."}]

AWS_CONFIG = {
    "aws_access_key_id": "AKIAEXAMPLE",
    "aws_secret_access_key": "secret-example",
    "aws_region_name": "us-east-1",
}
AZURE_CONFIG = {
    "api_key": USER_KEY,
    "api_base": AZURE_BASE,
    "api_version": "2024-02-15-preview",
}
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "synthetic-project",
    "private_key_id": "synthetic-private-key-id",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
    "client_id": "000000000000000000000",
    "token_uri": "https://oauth2.googleapis.com/token",
}


def _matches(message):
    return re.escape(message)


def _completion_response():
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
        ],
        usage=SimpleNamespace(total_tokens=2, prompt_tokens=1, completion_tokens=1),
    )


def _evaluator(monkeypatch, provider, api_key, model_name):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    monkeypatch.setattr(LLM, "_requires_managed_transport", lambda *_: False)
    gateway_module = types.ModuleType("ee.usage.services.gateway_llm_client")
    gateway_module.get_gateway_client = lambda: None
    monkeypatch.setitem(
        sys.modules, "ee.usage.services.gateway_llm_client", gateway_module
    )
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)
    llm = LLM(provider=provider, model_name=model_name, api_key=api_key)
    return llm, provider_call


def _legacy_prompt(model, output_format="audio"):
    return lr_module.RunPrompt(
        model=model,
        messages=[{"role": "user", "content": "Say hello"}],
        organization_id=None,
        output_format=output_format,
        temperature=None,
        frequency_penalty=None,
        presence_penalty=None,
        max_tokens=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        tools=None,
    )


# ---------------------------------------------------------------------------
# Case-insensitive field and secret-reference refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config, expected",
    [
        ({"AWS_Profile_Name": "synthetic-profile"}, ["aws_profile_name"]),
        ({"AWS_ROLE_NAME": "arn:aws:iam::000000000000:role/r"}, ["aws_role_name"]),
        ({"Custom_LLM_Provider": "openai"}, ["custom_llm_provider"]),
        ({"Deployment_Id": "dep-1"}, ["deployment_id"]),
        (
            {"Config_JSON": {"AWS_Profile_Name": "synthetic-profile"}},
            ["aws_profile_name"],
        ),
        ({"API_KEY": "OS.ENVIRON/OPENAI_API_KEY"}, ["API_KEY"]),
        ({"api_key": "  OIDC/token"}, ["api_key"]),
    ],
    ids=[
        "mixed-case-profile",
        "upper-role",
        "mixed-case-provider",
        "mixed-case-deployment",
        "nested-mixed-case-config-json",
        "upper-env-ref",
        "padded-upper-oidc-ref",
    ],
)
def test_disallowed_credential_fields_matches_case_insensitively(config, expected):
    assert disallowed_credential_fields(config) == expected


@pytest.mark.parametrize(
    "extra",
    [
        {"AWS_Profile_Name": "synthetic-profile"},
        {"AWS_ROLE_NAME": "synthetic-role"},
        {"Deployment_Id": "synthetic-deployment"},
        {"API_KEY": "OS.ENVIRON/OPENAI_API_KEY"},
        {"api_base": "  OIDC/endpoint"},
    ],
    ids=[
        "mixed-case-profile",
        "upper-role",
        "mixed-case-deployment",
        "upper-key-env-ref",
        "padded-upper-oidc-base",
    ],
)
def test_payload_check_refuses_mixed_case_denied_fields_and_refs(extra):
    payload = {"model": BEDROCK_MODEL, "api_key": USER_KEY, **extra}
    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        check_litellm_payload_credentials(payload, "bedrock")


@pytest.mark.parametrize(
    "token, expected",
    [
        ("  os.environ/AZURE_AD_TOKEN", None),
        ("OS.ENVIRON/AZURE_AD_TOKEN", None),
        ("  OIDC/azure-identity", None),
        ("literal-ad-token", "literal-ad-token"),
    ],
    ids=["padded-env", "upper-env", "padded-upper-oidc", "literal"],
)
def test_literal_azure_ad_token_drops_padded_and_uppercase_refs(token, expected):
    assert literal_azure_ad_token({"azure_ad_token": token}) == expected


def test_vertex_credential_error_refuses_mixed_case_non_credential_keys():
    mixed = {**SERVICE_ACCOUNT, "API_Key": USER_KEY}
    assert (
        custom_model_credential_error("vertex_ai", mixed) == VERTEX_CREDENTIALS_REQUIRED
    )


# ---------------------------------------------------------------------------
# Evaluator LLM.call_llm provider normalization and pinning
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider, saved, model_name, expected_provider",
    [
        (" OpenAI ", {"api_key": USER_KEY, "api_base": API_BASE}, "gpt-4o", "openai"),
        ("Bedrock", dict(AWS_CONFIG), BEDROCK_MODEL, "bedrock"),
        ("Azure", dict(AZURE_CONFIG), "gpt-4o", "azure"),
        ("Vertex_AI", dict(SERVICE_ACCOUNT), VERTEX_MODEL, "vertex_ai"),
    ],
    ids=["openai-api-base", "bedrock-mixed-case", "azure-mixed-case", "vertex-mixed"],
)
def test_evaluator_dict_credential_normalizes_and_pins_provider(
    monkeypatch, provider, saved, model_name, expected_provider
):
    llm, provider_call = _evaluator(monkeypatch, provider, dict(saved), model_name)

    assert llm.call_llm(PROMPT, provider) == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["custom_llm_provider"] == expected_provider
    if expected_provider == "openai":
        assert kwargs["api_key"] == USER_KEY
        assert kwargs["api_base"] == API_BASE
    elif expected_provider == "bedrock":
        assert kwargs["aws_access_key_id"] == AWS_CONFIG["aws_access_key_id"]
        assert kwargs["aws_region_name"] == AWS_CONFIG["aws_region_name"]
    elif expected_provider == "azure":
        assert kwargs["api_base"] == AZURE_BASE
        assert kwargs["api_key"] == USER_KEY
    elif expected_provider == "vertex_ai":
        assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
            SERVICE_ACCOUNT
        )


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["", "   ", None], ids=["empty", "blank", "none"])
def test_evaluator_dict_credential_refuses_empty_provider(monkeypatch, provider):
    saved = {"api_key": USER_KEY, "api_base": API_BASE}
    llm, provider_call = _evaluator(monkeypatch, provider, saved, "gpt-4o")

    with pytest.raises(ValueError, match=_matches(PROVIDER_UNKNOWN)):
        llm.call_llm(PROMPT, provider)

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_string_key_normalizes_openai_provider(monkeypatch):
    llm, provider_call = _evaluator(monkeypatch, " OpenAI ", USER_KEY, "gpt-4o")

    assert llm.call_llm(PROMPT, " OpenAI ") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["model"] == "openai/gpt-4o"
    assert kwargs["api_key"] == USER_KEY
    assert "custom_llm_provider" not in kwargs


# ---------------------------------------------------------------------------
# EditCustomModel validated vs saved flat config shape
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider, model_name, initial_config, updated_config",
    [
        (
            "vertex_ai",
            VERTEX_MODEL,
            dict(SERVICE_ACCOUNT),
            {**SERVICE_ACCOUNT, "location": "us-central1"},
        ),
        (
            "custom",
            "local-custom-model",
            {"endpoint_url": CUSTOM_ENDPOINT},
            {"endpoint_url": CUSTOM_ENDPOINT, "headers": {"X-Org": "test"}},
        ),
    ],
    ids=["vertex-ai", "custom"],
)
def test_edit_vertex_and_custom_validate_same_flat_shape_that_is_saved(
    auth_client,
    organization,
    workspace,
    user,
    monkeypatch,
    provider,
    model_name,
    initial_config,
    updated_config,
):
    model = CustomAIModel.objects.create(
        user_model_id=model_name,
        provider=provider,
        input_token_cost=0,
        output_token_cost=0,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config=initial_config,
    )
    validate = Mock(return_value="ok")
    monkeypatch.setattr("model_hub.views.custom_model.validate_model_working", validate)
    monkeypatch.setattr(
        "model_hub.views.custom_model._vertex_sdk_missing", lambda *_args: False
    )

    response = auth_client.patch(
        EDIT_URL,
        {"id": str(model.id), "config_json": updated_config},
        format="json",
    )

    assert response.status_code == 200, response.data
    validate.assert_called_once()
    assert validate.call_args.kwargs["api_key"] == updated_config
    assert "config_json" not in validate.call_args.kwargs["api_key"]
    assert CustomAIModel.objects.get(id=model.id).actual_json == updated_config


@pytest.mark.parametrize(
    "provider, payload_config",
    [
        ("custom", {"endpoint_url": CUSTOM_ENDPOINT, "key": USER_KEY}),
        ("custom_legacy", {"endpoint_url": CUSTOM_ENDPOINT, "key": USER_KEY}),
        ("custom", {"config_json": {"endpoint_url": CUSTOM_ENDPOINT}}),
    ],
    ids=["flat-custom-with-key", "flat-custom-suffix", "wrapped-custom"],
)
def test_validate_model_working_custom_endpoint_accepts_flat_and_wrapped_config(
    monkeypatch, provider, payload_config
):
    from model_hub.utils.utils import validate_model_working

    http_response = SimpleNamespace(
        status_code=200,
        text="ok",
        raise_for_status=lambda: None,
    )
    post = Mock(return_value=http_response)
    completion = Mock(side_effect=AssertionError("litellm called for custom model"))
    monkeypatch.setattr("model_hub.utils.utils.post_custom_endpoint", post)
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", completion)

    result = validate_model_working("local-model", payload_config, provider)

    assert result == "ok"
    post.assert_called_once()
    assert post.call_args.kwargs["url"] == CUSTOM_ENDPOINT
    completion.assert_not_called()


# ---------------------------------------------------------------------------
# Legacy RunPrompt audio paths stay in step with live handlers
# ---------------------------------------------------------------------------


def test_legacy_run_prompt_audio_preview_refuses_custom_provider(monkeypatch):
    monkeypatch.setattr(
        LiteLLMModelManager, "get_provider", lambda *_args, **_kwargs: "custom"
    )
    monkeypatch.setattr(
        LiteLLMModelManager,
        "get_api_key",
        lambda *_args, **_kwargs: {"api_key": USER_KEY, "api_base": API_BASE},
    )
    completion = Mock(side_effect=AssertionError("litellm.completion called"))
    monkeypatch.setattr(litellm, "completion", completion)
    prompt = _legacy_prompt("gpt-4o-audio-preview", output_format="audio")

    with pytest.raises(Exception, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)):
        prompt._litellm_response_old()

    completion.assert_not_called()


async def test_legacy_run_prompt_async_audio_preview_refuses_custom_provider(
    monkeypatch,
):
    monkeypatch.setattr(
        LiteLLMModelManager, "get_provider", lambda *_args, **_kwargs: "custom"
    )
    monkeypatch.setattr(
        LiteLLMModelManager,
        "get_api_key",
        lambda *_args, **_kwargs: {"api_key": USER_KEY, "api_base": API_BASE},
    )
    acompletion = AsyncMock(side_effect=AssertionError("litellm.acompletion called"))
    monkeypatch.setattr(litellm, "acompletion", acompletion)
    prompt = _legacy_prompt("gpt-4o-audio-preview", output_format="audio")

    with pytest.raises(Exception, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)):
        await prompt._litellm_response_async_old()

    acompletion.assert_not_awaited()


def test_legacy_speech_pins_provider_and_refuses_disallowed(monkeypatch):
    speech = Mock(return_value=SimpleNamespace(content=b"ID3fake"))
    monkeypatch.setattr(litellm, "speech", speech)
    prompt = _legacy_prompt("tts-1", output_format="audio")
    monkeypatch.setattr(
        prompt, "_format_audio_output", lambda *_args, **_kwargs: ("url", {})
    )

    assert prompt._speech_response(0.0, USER_KEY, "openai") == ("url", {})
    assert speech.call_args.kwargs["custom_llm_provider"] == "openai"
    assert speech.call_args.kwargs["api_key"] == USER_KEY

    speech.reset_mock()
    custom_creds = {"api_key": USER_KEY, "api_base": API_BASE}
    for api_key, provider, expected_error in (
        (USER_KEY, "vertex_ai", VERTEX_CREDENTIALS_REQUIRED),
        (custom_creds, "custom", CUSTOM_ENDPOINT_NOT_SUPPORTED),
        (USER_KEY, None, PROVIDER_UNKNOWN),
    ):
        with pytest.raises(CustomModelCredentialError, match=_matches(expected_error)):
            prompt._speech_response(0.0, api_key, provider)
    speech.assert_not_called()


def test_legacy_transcription_pins_provider_and_refuses_disallowed(monkeypatch):
    transcription = Mock(return_value=SimpleNamespace(text="hello"))
    monkeypatch.setattr(litellm, "transcription", transcription)
    prompt = _legacy_prompt("whisper-1", output_format="string")
    monkeypatch.setattr(
        prompt,
        "_get_input_audio_from_messages",
        Mock(side_effect=AssertionError("audio read before credential check")),
    )

    custom_creds = {"api_key": USER_KEY, "api_base": API_BASE}
    for api_key, provider, expected_error in (
        (USER_KEY, "vertex_ai", VERTEX_CREDENTIALS_REQUIRED),
        (custom_creds, "custom", CUSTOM_ENDPOINT_NOT_SUPPORTED),
        (USER_KEY, None, PROVIDER_UNKNOWN),
    ):
        with pytest.raises(CustomModelCredentialError, match=_matches(expected_error)):
            prompt._transcription_response(0.0, api_key, provider)
    transcription.assert_not_called()

    monkeypatch.setattr(
        prompt, "_get_input_audio_from_messages", lambda: {"data": "ZmFrZQ=="}
    )
    monkeypatch.setattr(
        lr_module, "audio_bytes_from_url_or_base64", lambda *_args, **_kwargs: b"ID3"
    )
    monkeypatch.setattr(lr_module, "detect_audio_format", lambda _: "mp3")
    monkeypatch.setattr(lr_module, "get_audio_duration", lambda _: 1.0)
    monkeypatch.setattr(lr_module, "calculate_total_cost", lambda **_: 0.0)

    text, _ = prompt._transcription_response(0.0, USER_KEY, "openai")

    assert text == "hello"
    assert transcription.call_args.kwargs["custom_llm_provider"] == "openai"
    assert transcription.call_args.kwargs["api_key"] == USER_KEY
