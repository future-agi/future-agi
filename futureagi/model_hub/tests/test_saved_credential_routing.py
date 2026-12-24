"""Where a saved credential goes on the evaluator, validation and audio paths.

An evaluator call with a saved string key goes to the provider the key was
saved for: an OpenAI key is sent under an "openai/" model name, any other
provider is pinned on the call, and the key must be a usable credential of
that provider. A model name for another provider is refused, and so is a key
whose provider is not known. A saved dict credential is held to the same
rules by the last payload check. A call without a saved key keeps its model name
as given. Validation pins the saved provider. Transcription passes a saved
Vertex AI service account and refuses other saved Vertex AI credentials. A
saved Azure AD token is used only when it is a literal token.
"""

import json
import re
import socket
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    AWS_CREDENTIALS_REQUIRED,
    AZURE_CREDENTIALS_REQUIRED,
    BEDROCK_API_KEY_REQUIRED,
    MODEL_PROVIDER_MISMATCH,
    MODEL_VALIDATION_FAILED,
    PROVIDER_UNKNOWN,
    VERTEX_CREDENTIALS_REQUIRED,
    CustomModelCredentialError,
    check_litellm_payload_credentials,
    literal_azure_ad_token,
    model_name_provider,
    normalize_saved_key_config,
    service_account_info,
)

PROMPT = [{"role": "user", "content": "Score this."}]
BEDROCK_MODEL = "bedrock/anthropic.claude-3-haiku-20240307-v1:0"
VERTEX_MODEL = "vertex_ai/gemini-2.5-pro"
VENDOR_PREFIXED_ID = "anthropic/claude-x"
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "synthetic-project",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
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
    # No gateway client, so a call without a saved key goes to LiteLLM.
    gateway_module = types.ModuleType("ee.usage.services.gateway_llm_client")
    gateway_module.get_gateway_client = lambda: None
    monkeypatch.setitem(
        sys.modules, "ee.usage.services.gateway_llm_client", gateway_module
    )
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)
    llm = LLM(provider=provider, model_name=model_name, api_key=api_key)
    return llm, provider_call


# ---------------------------------------------------------------------------
# Evaluator string keys go to the provider they were saved for
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider, model_name, message",
    [
        ("sagemaker", "sagemaker/synthetic-endpoint", AWS_CREDENTIALS_REQUIRED),
        ("bedrock", BEDROCK_MODEL, AWS_CREDENTIALS_REQUIRED),
        ("azure", "azure/gpt-4o", AZURE_CREDENTIALS_REQUIRED),
        ("vertex_ai", VERTEX_MODEL, VERTEX_CREDENTIALS_REQUIRED),
    ],
    ids=["sagemaker", "bedrock-without-region", "azure-without-base", "vertex"],
)
def test_evaluator_string_key_needs_its_own_providers_credential(
    monkeypatch, provider, model_name, message
):
    llm, provider_call = _evaluator(monkeypatch, provider, "synthetic-key", model_name)

    with pytest.raises(ValueError, match=_matches(message)):
        llm.call_llm(PROMPT, provider)

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_string_key_under_another_providers_model_is_refused(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch, "anthropic", "synthetic-key", VERTEX_MODEL
    )

    with pytest.raises(ValueError, match=_matches(MODEL_PROVIDER_MISMATCH)):
        llm.call_llm(PROMPT, "anthropic")

    provider_call.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider, model_name, message",
    [
        ("azure", "local-deployment", AZURE_CREDENTIALS_REQUIRED),
        ("anthropic", "vertex_ai/x", MODEL_PROVIDER_MISMATCH),
    ],
    ids=["azure-without-base", "anthropic-under-another-providers-model"],
)
def test_evaluator_dict_key_needs_its_own_providers_credential(
    monkeypatch, provider, model_name, message
):
    saved = {"api_key": "synthetic-key"}
    # Only the payload check that call_llm runs with org_credential=True
    # refuses these: the same payload passes the check without it. If
    # call_llm dropped org_credential, litellm.completion would be called, so
    # pytest.raises and provider_call.assert_not_called() below would fail.
    check_litellm_payload_credentials(
        {"model": model_name, "custom_llm_provider": provider, **saved}, provider
    )
    llm, provider_call = _evaluator(monkeypatch, provider, dict(saved), model_name)

    with pytest.raises(ValueError, match=_matches(message)):
        llm.call_llm(PROMPT, provider)

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_string_key_is_pinned_to_its_saved_provider(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch, "anthropic", "synthetic-key", "claude-3-5-sonnet"
    )

    assert llm.call_llm(PROMPT, "anthropic") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "anthropic"
    assert kwargs["model"] == "claude-3-5-sonnet"
    assert kwargs["api_key"] == "synthetic-key"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "model_name, sent_model",
    [
        (VENDOR_PREFIXED_ID, f"openai/{VENDOR_PREFIXED_ID}"),
        ("gpt-4o", "openai/gpt-4o"),
        ("openai/gpt-4o", "openai/gpt-4o"),
    ],
    ids=["vendor-prefixed-id", "no-prefix", "already-prefixed"],
)
def test_evaluator_openai_string_key_is_sent_under_openai(
    monkeypatch, model_name, sent_model
):
    llm, provider_call = _evaluator(monkeypatch, "openai", "synthetic-key", model_name)

    assert llm.call_llm(PROMPT, "openai") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["model"] == sent_model
    assert kwargs["api_key"] == "synthetic-key"
    assert "custom_llm_provider" not in kwargs


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["", "   ", None], ids=["empty", "blank", "none"])
def test_evaluator_string_key_without_a_provider_is_refused(monkeypatch, provider):
    llm, provider_call = _evaluator(monkeypatch, provider, "synthetic-key", "gpt-4o")

    with pytest.raises(ValueError, match=_matches(PROVIDER_UNKNOWN)):
        llm.call_llm(PROMPT, provider)

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_call_without_a_saved_key_keeps_the_model_name(monkeypatch):
    llm, provider_call = _evaluator(monkeypatch, "openai", None, VENDOR_PREFIXED_ID)

    assert llm.call_llm(PROMPT, "openai") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["model"] == VENDOR_PREFIXED_ID
    assert "custom_llm_provider" not in kwargs


@pytest.mark.parametrize(
    "model_name, provider",
    [
        ("vertex_ai/gemini-2.5-pro", "vertex_ai"),
        ("anthropic/claude-3-5-sonnet", "anthropic"),
        ("meta-llama/Llama-3-8b", None),
        ("gpt-4o", None),
        (None, None),
    ],
)
def test_model_name_provider(model_name, provider):
    assert model_name_provider(model_name) == provider


# ---------------------------------------------------------------------------
# Validation pins the saved provider
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider, saved, expected",
    [
        ("openai", {"key": "synthetic-key"}, {"model": "openai/gpt-4o"}),
        (
            "anthropic",
            {"key": "synthetic-key"},
            {"model": "gpt-4o", "custom_llm_provider": "anthropic"},
        ),
        (
            "bedrock",
            {"key": "synthetic-key", "aws_region_name": "us-east-1"},
            {
                "model": "gpt-4o",
                "custom_llm_provider": "bedrock",
                "aws_region_name": "us-east-1",
            },
        ),
    ],
    ids=["openai", "anthropic", "bedrock"],
)
def test_validation_with_a_saved_key_pins_the_saved_provider(
    monkeypatch, provider, saved, expected
):
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)

    # The saved-key path returns None once the provider call succeeds.
    assert validate_model_working("gpt-4o", saved, provider) is None

    kwargs = provider_call.call_args.kwargs
    assert kwargs["api_key"] == "synthetic-key"
    for name, value in expected.items():
        assert kwargs[name] == value


@pytest.mark.parametrize(
    "saved, api_base",
    [
        (
            {"key": "synthetic-key", "api_base": "https://llm.example.test/v1"},
            "https://llm.example.test/v1",
        ),
        ({"key": "synthetic-key", "api_base": ""}, None),
    ],
    ids=["own-server", "openai"],
)
def test_validation_of_an_edited_openai_model_calls_its_own_server(
    monkeypatch, saved, api_base
):
    """The settings page edits an OpenAI-compatible model as {"key", "api_base"}:
    its key is checked at that server, never at api.openai.com."""
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
        ],
    )

    assert validate_model_working("local-llama", saved, "openai") is None

    kwargs = provider_call.call_args.kwargs
    assert kwargs["api_key"] == "synthetic-key"
    assert kwargs["model"] == "openai/local-llama"
    assert kwargs.get("api_base") == api_base


@pytest.mark.parametrize("provider", ["openai", "anthropic", "bedrock"])
def test_validation_refuses_a_blank_saved_key_before_any_call(monkeypatch, provider):
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)
    saved = {"key": "   "}
    if provider == "bedrock":
        saved["aws_region_name"] = "us-east-1"

    result = validate_model_working("gpt-4o", saved, provider)

    expected = BEDROCK_API_KEY_REQUIRED if provider == "bedrock" else API_KEY_REQUIRED
    assert isinstance(result, Exception)
    assert str(result) == expected
    provider_call.assert_not_called()


def test_validation_refuses_a_saved_key_under_another_providers_model(monkeypatch):
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)

    result = validate_model_working(
        "vertex_ai/gemini-2.5-pro", {"key": "synthetic-key"}, "anthropic"
    )

    assert isinstance(result, Exception)
    provider_call.assert_not_called()


@pytest.mark.parametrize(
    "raised",
    ["plain failure", "litellm.BadRequestError: x\nTraceback y"],
    ids=["plain", "litellm-prefixed"],
)
def test_validation_failure_returns_the_fixed_message_not_the_provider_text(
    monkeypatch, raised
):
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(side_effect=Exception(raised))
    monkeypatch.setattr(litellm, "completion", provider_call)

    result = validate_model_working("gpt-4o", {"key": "synthetic-key"}, "openai")

    assert isinstance(result, Exception)
    assert str(result) == MODEL_VALIDATION_FAILED
    provider_call.assert_called_once()


# ---------------------------------------------------------------------------
# Transcription
# ---------------------------------------------------------------------------


def _stt_handler(monkeypatch, model, provider, api_key):
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.stt_handler import (
        StandardSTTHandler,
    )
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.audio_processor import (
        AudioProcessor,
    )

    context = ModelHandlerContext(
        model=model,
        messages=[{"role": "user", "content": "synthetic audio"}],
        organization_id="synthetic-org",
        api_key=api_key,
        provider=provider,
    )
    handler = StandardSTTHandler(context)
    # execute_sync builds the adapter; the transcription step only reads audio.
    handler._adapter = SimpleNamespace(_get_input_audio_from_messages=lambda: "x")
    monkeypatch.setattr(
        AudioProcessor,
        "normalize_audio_for_stt",
        lambda _audio, **_kwargs: (b"audio", "mp3"),
    )
    monkeypatch.setattr(
        AudioProcessor,
        "create_audio_buffer",
        lambda _audio, _ext: MagicMock(name="audio.mp3"),
    )
    transcription = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "transcription", transcription)
    return handler, transcription


def test_transcription_refuses_saved_vertex_string_key(monkeypatch):
    handler, transcription = _stt_handler(
        monkeypatch, "vertex_ai/chirp", "vertex_ai", "synthetic-key"
    )

    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        handler._execute_transcription("synthetic-key")

    transcription.assert_not_called()


def test_transcription_sends_saved_vertex_service_account(monkeypatch):
    handler, transcription = _stt_handler(
        monkeypatch, "vertex_ai/chirp", "vertex_ai", dict(SERVICE_ACCOUNT)
    )

    with pytest.raises(RuntimeError, match="provider called"):
        handler._execute_transcription(dict(SERVICE_ACCOUNT))

    kwargs = transcription.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert "api_key" not in kwargs


def test_transcription_sends_the_saved_string_key(monkeypatch):
    handler, transcription = _stt_handler(
        monkeypatch, "whisper-1", "openai", {"api_key": "synthetic-key"}
    )

    with pytest.raises(RuntimeError, match="provider called"):
        handler._execute_transcription({"api_key": "synthetic-key"})

    assert transcription.call_args.kwargs["api_key"] == "synthetic-key"


# ---------------------------------------------------------------------------
# Azure AD tokens and AWS rows with a saved key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token, expected",
    [
        ("synthetic-token", "synthetic-token"),
        ("oidc/synthetic-audience", None),
        ("os.environ/AZURE_AD_TOKEN", None),
        ("   ", None),
        (None, None),
    ],
)
def test_only_a_literal_azure_ad_token_is_used(token, expected):
    assert literal_azure_ad_token({"azure_ad_token": token}) == expected


def test_aws_row_with_a_saved_bedrock_key_sends_only_the_key_and_region():
    # LiteLLM uses a Bedrock API key as the bearer token ahead of AWS access
    # keys, so only the key and its region are sent: the credential a create
    # or edit validated.
    saved = {
        "key": "synthetic-key",
        "aws_access_key_id": "AKIAEXAMPLE",
        "aws_secret_access_key": "secret-example",
        "aws_region_name": "us-east-1",
    }

    normalized = normalize_saved_key_config(saved)
    payload = {"model": "anthropic.claude-3-haiku-20240307-v1:0"}
    payload_builder.PayloadBuilder._add_api_key(payload, "bedrock", normalized)

    assert payload["custom_llm_provider"] == "bedrock"
    assert payload["api_key"] == "synthetic-key"
    assert payload["aws_region_name"] == "us-east-1"
    assert "aws_access_key_id" not in payload
    assert "aws_secret_access_key" not in payload
