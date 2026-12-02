"""Where a saved credential goes on the evaluator, validation and audio paths.

An evaluator call with a saved string key is pinned to the provider its model
name routes to, and the key must be a usable credential of that provider; a
call without a saved key keeps its model name as given. Validation pins the
saved provider. Transcription refuses saved Vertex AI credentials. A saved
Azure AD token is used only when it is a literal token.
"""

import re
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.utils.custom_model_credentials import (
    AWS_CREDENTIALS_REQUIRED,
    AZURE_CREDENTIALS_REQUIRED,
    VERTEX_AUDIO_NOT_SUPPORTED,
    CustomModelCredentialError,
    literal_azure_ad_token,
    model_name_provider,
    normalize_saved_key_config,
)

PROMPT = [{"role": "user", "content": "Score this."}]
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


# ---------------------------------------------------------------------------
# Evaluator string keys, one model-name prefix family at a time
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "model_name, message",
    [
        ("sagemaker/synthetic-endpoint", AWS_CREDENTIALS_REQUIRED),
        ("bedrock/anthropic.claude-3-haiku-20240307-v1:0", AWS_CREDENTIALS_REQUIRED),
        ("azure/gpt-4o", AZURE_CREDENTIALS_REQUIRED),
    ],
    ids=["sagemaker", "bedrock", "azure"],
)
def test_evaluator_string_key_needs_the_routed_providers_credential(
    monkeypatch, model_name, message
):
    llm, provider_call = _evaluator(monkeypatch, "openai", "synthetic-key", model_name)

    with pytest.raises(ValueError, match=_matches(message)):
        llm.call_llm(PROMPT, "openai")

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_string_key_is_pinned_to_the_model_names_provider(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch, "openai", "synthetic-key", "anthropic/claude-3-5-sonnet"
    )

    assert llm.call_llm(PROMPT, "openai") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "anthropic"
    assert kwargs["api_key"] == "synthetic-key"


@pytest.mark.django_db
def test_evaluator_string_key_without_a_prefix_is_unchanged(monkeypatch):
    llm, provider_call = _evaluator(monkeypatch, "openai", "synthetic-key", "gpt-4o")

    assert llm.call_llm(PROMPT, "openai") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["model"] == "gpt-4o"
    assert kwargs["api_key"] == "synthetic-key"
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

    assert validate_model_working("gpt-4o", saved, provider) == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["api_key"] == "synthetic-key"
    for name, value in expected.items():
        assert kwargs[name] == value


def test_validation_refuses_a_saved_key_under_another_providers_model(monkeypatch):
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)

    result = validate_model_working(
        "vertex_ai/gemini-2.5-pro", {"key": "synthetic-key"}, "anthropic"
    )

    assert isinstance(result, Exception)
    provider_call.assert_not_called()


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
        AudioProcessor, "normalize_audio_for_stt", lambda _audio: (b"audio", "mp3")
    )
    monkeypatch.setattr(
        AudioProcessor,
        "create_audio_buffer",
        lambda _audio, _ext: MagicMock(name="audio.mp3"),
    )
    transcription = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "transcription", transcription)
    return handler, transcription


@pytest.mark.parametrize(
    "api_key", [SERVICE_ACCOUNT, "synthetic-key"], ids=["service-account", "string"]
)
def test_transcription_refuses_saved_vertex_credentials(monkeypatch, api_key):
    handler, transcription = _stt_handler(
        monkeypatch, "vertex_ai/chirp", "vertex_ai", api_key
    )

    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_AUDIO_NOT_SUPPORTED)
    ):
        handler._execute_transcription(api_key)

    transcription.assert_not_called()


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


def test_aws_row_with_a_saved_key_keeps_its_access_keys():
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
    assert payload["aws_access_key_id"] == "AKIAEXAMPLE"
    assert payload["aws_secret_access_key"] == "secret-example"
    assert payload["aws_region_name"] == "us-east-1"
