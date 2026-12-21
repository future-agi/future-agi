"""Saved credentials on speech, transcription and audio-preview calls.

A call without a saved credential keeps its key as given. With a saved
credential the call is pinned to the provider it was saved for and checked
like any other LiteLLM payload: a custom endpoint, an unknown provider or a
model name for another provider is refused before the provider is called.
Vertex AI speech and transcription receive the saved service account
credentials and refuse non-service-account credentials. Audio-preview
completions never hand a "custom" payload to LiteLLM.
"""

import json
import re
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts.audio_preview_handler import (
    AudioPreviewHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts.speech_api_handler import (
    SpeechAPIHandler,
)
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    CUSTOM_ENDPOINT_NOT_SUPPORTED,
    DISALLOWED_CREDENTIAL_FIELDS,
    MODEL_PROVIDER_MISMATCH,
    PROVIDER_UNKNOWN,
    VERTEX_CREDENTIALS_REQUIRED,
    CustomModelCredentialError,
    audio_credential_kwargs,
    model_name_provider,
    service_account_info,
)

USER_KEY = "synthetic-user-key"
API_BASE = "https://llm.example.test/v1"
API_VERSION = "2024-02-01"
GEMINI_TTS_NAME = "gemini-2.5-pro-preview-tts"
POLLY_MODEL = "aws_polly/x"
VERTEX_BETA_MODEL = "vertex_ai_beta/x"
BEDROCK_KEY_ROW = {"key": USER_KEY, "aws_region_name": "us-east-1"}
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "synthetic-project",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
}


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "llm.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


def _matches(message):
    return re.escape(message)


def _audio_context(model, provider, api_key):
    return ModelHandlerContext(
        model=model,
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        output_format="audio",
        api_key=api_key,
        provider=provider,
    )


def _guard_google_default_credentials(monkeypatch):
    """Fail the test if Google's default credential lookup is reached."""
    try:
        import google.auth
    except ImportError:
        return None
    default = Mock(side_effect=AssertionError("google default credentials used"))
    monkeypatch.setattr(google.auth, "default", default)
    return default


# ---------------------------------------------------------------------------
# audio_credential_kwargs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("api_key", [None, ""], ids=["none", "empty"])
@pytest.mark.parametrize(
    "provider, model",
    [
        ("openai", "tts-1"),
        ("vertex_ai", "vertex_ai/chirp"),
        ("", "tts-1"),
    ],
    ids=["openai", "vertex", "no-provider"],
)
def test_audio_kwargs_without_a_saved_credential_are_unchanged(
    api_key, provider, model
):
    assert audio_credential_kwargs(api_key, provider, model) == {"api_key": api_key}


@pytest.mark.parametrize(
    "provider",
    ["custom", "custom_openai", "Custom"],
    ids=["custom", "prefixed", "case"],
)
@pytest.mark.parametrize(
    "api_key",
    [USER_KEY, {"api_key": USER_KEY, "api_base": API_BASE}],
    ids=["string", "dict"],
)
def test_audio_kwargs_refuse_a_custom_endpoint(provider, api_key):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    ):
        audio_credential_kwargs(api_key, provider, "local-tts")


@pytest.mark.parametrize(
    "provider, model",
    [
        ("vertex_ai", "chirp"),
        ("vertex_ai", "vertex_ai/chirp"),
        ("Vertex_AI_Beta", "chirp"),
    ],
    ids=[
        "vertex-provider",
        "vertex-prefixed-model",
        "vertex-beta-provider",
    ],
)
def test_audio_kwargs_pass_saved_vertex_service_account(provider, model):
    saved = {**SERVICE_ACCOUNT, "location": "us-central1"}

    kwargs = audio_credential_kwargs(saved, provider, model)

    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert kwargs["vertex_location"] == "us-central1"
    assert "api_key" not in kwargs


@pytest.mark.parametrize(
    "provider, model",
    [
        ("vertex_ai", "chirp"),
        ("Vertex_AI_Beta", "chirp"),
    ],
    ids=["vertex-provider", "vertex-beta-provider"],
)
def test_audio_kwargs_refuse_non_service_account_on_vertex(provider, model):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        audio_credential_kwargs(USER_KEY, provider, model)


@pytest.mark.parametrize(
    "provider, model",
    [
        ("openai", "vertex_ai/chirp"),
        ("openai", VERTEX_BETA_MODEL),
    ],
    ids=["vertex-model", "vertex-beta-model"],
)
@pytest.mark.parametrize(
    "api_key", [USER_KEY, SERVICE_ACCOUNT], ids=["string", "service-account"]
)
def test_audio_kwargs_refuse_vertex_model_with_another_provider(
    provider, model, api_key
):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(MODEL_PROVIDER_MISMATCH)
    ):
        audio_credential_kwargs(api_key, provider, model)


@pytest.mark.parametrize(
    "api_key", [USER_KEY, SERVICE_ACCOUNT], ids=["string", "service-account"]
)
def test_audio_kwargs_refuse_vertex_model_without_provider(api_key):
    with pytest.raises(CustomModelCredentialError, match=_matches(PROVIDER_UNKNOWN)):
        audio_credential_kwargs(api_key, None, "vertex_ai/chirp")


def test_vertex_beta_model_name_routes_to_the_vertex_family():
    # Precondition for the vertex_ai_beta cases: LiteLLM knows the prefix.
    assert model_name_provider(VERTEX_BETA_MODEL) == "vertex_ai_beta"


@pytest.mark.parametrize("provider", ["", "   ", None], ids=["empty", "blank", "none"])
def test_audio_kwargs_refuse_a_saved_credential_without_a_provider(provider):
    with pytest.raises(CustomModelCredentialError, match=_matches(PROVIDER_UNKNOWN)):
        audio_credential_kwargs(USER_KEY, provider, "tts-1")


@pytest.mark.parametrize("provider", ["openai", "OpenAI"], ids=["lower", "mixed"])
def test_audio_kwargs_pin_a_string_key_to_its_provider(provider):
    assert audio_credential_kwargs(USER_KEY, provider, GEMINI_TTS_NAME) == {
        "custom_llm_provider": "openai",
        "api_key": USER_KEY,
    }


def test_audio_kwargs_copy_only_key_base_and_version_from_a_dict():
    saved = {
        "api_key": USER_KEY,
        "api_base": API_BASE,
        "api_version": API_VERSION,
        "display_name": "synthetic",
    }

    assert audio_credential_kwargs(saved, "azure", "tts-1") == {
        "custom_llm_provider": "azure",
        "api_key": USER_KEY,
        "api_base": API_BASE,
        "api_version": API_VERSION,
    }


@pytest.mark.parametrize(
    "saved",
    [{"api_base": API_BASE}, {"api_key": "   "}, {}],
    ids=["base-only", "blank-key", "empty"],
)
def test_audio_kwargs_refuse_a_dict_without_its_own_key(saved):
    with pytest.raises(CustomModelCredentialError, match=_matches(API_KEY_REQUIRED)):
        audio_credential_kwargs(saved, "openai", "tts-1")


def test_audio_kwargs_refuse_a_bedrock_row_under_another_providers_model():
    # Precondition: LiteLLM routes the "aws_polly/" prefix to its own provider.
    assert model_name_provider(POLLY_MODEL) == "aws_polly"

    with pytest.raises(
        CustomModelCredentialError, match=_matches(MODEL_PROVIDER_MISMATCH)
    ):
        audio_credential_kwargs(dict(BEDROCK_KEY_ROW), "bedrock", POLLY_MODEL)


@pytest.mark.parametrize(
    "saved",
    [
        {"api_key": "os.environ/SYNTHETIC_KEY"},
        {"api_key": USER_KEY, "api_base": "os.environ/SYNTHETIC_BASE"},
    ],
    ids=["key", "base"],
)
def test_audio_kwargs_refuse_environment_references(saved):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        audio_credential_kwargs(saved, "openai", "tts-1")


# ---------------------------------------------------------------------------
# Speech
# ---------------------------------------------------------------------------


def test_speech_params_pin_a_gemini_named_openai_row_to_openai(monkeypatch):
    google_default = _guard_google_default_credentials(monkeypatch)
    context = _audio_context(GEMINI_TTS_NAME, "openai", USER_KEY)

    params = SpeechAPIHandler(context)._build_speech_params("Hello")

    assert params["custom_llm_provider"] == "openai"
    assert params["api_key"] == USER_KEY
    assert params["model"] == GEMINI_TTS_NAME
    assert params["input"] == "Hello"
    if google_default is not None:
        google_default.assert_not_called()


def test_speech_params_without_a_saved_credential_are_not_pinned():
    context = _audio_context("tts-1", "openai", None)

    params = SpeechAPIHandler(context)._build_speech_params("Hello")

    assert params["api_key"] is None
    assert "custom_llm_provider" not in params


def test_speech_params_refuse_a_saved_credential_on_a_vertex_beta_model():
    context = _audio_context(VERTEX_BETA_MODEL, "openai", USER_KEY)

    with pytest.raises(
        CustomModelCredentialError, match=_matches(MODEL_PROVIDER_MISMATCH)
    ):
        SpeechAPIHandler(context)._build_speech_params("Hello")


def test_speech_call_for_a_bedrock_row_under_polly_never_reaches_the_provider(
    monkeypatch,
):
    assert model_name_provider(POLLY_MODEL) == "aws_polly"
    speech = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "speech", speech)
    context = _audio_context(POLLY_MODEL, "bedrock", dict(BEDROCK_KEY_ROW))

    result = SpeechAPIHandler(context).execute_sync()

    assert result.failure == MODEL_PROVIDER_MISMATCH
    assert result.response is None
    speech.assert_not_called()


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


def test_transcription_pins_the_saved_string_key_to_its_provider(monkeypatch):
    handler, transcription = _stt_handler(monkeypatch, "whisper-1", "openai", USER_KEY)

    with pytest.raises(RuntimeError, match="provider called"):
        handler._execute_transcription(USER_KEY)

    kwargs = transcription.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "openai"
    assert kwargs["api_key"] == USER_KEY
    assert kwargs["model"] == "whisper-1"
    assert kwargs["drop_params"] is True


def test_transcription_without_a_saved_credential_is_not_pinned(monkeypatch):
    handler, transcription = _stt_handler(monkeypatch, "whisper-1", "openai", None)

    with pytest.raises(RuntimeError, match="provider called"):
        handler._execute_transcription(None)

    kwargs = transcription.call_args.kwargs
    assert kwargs["api_key"] is None
    assert "custom_llm_provider" not in kwargs


@pytest.mark.parametrize(
    "provider, model, api_key, message",
    [
        ("openai", VERTEX_BETA_MODEL, USER_KEY, MODEL_PROVIDER_MISMATCH),
        ("bedrock", POLLY_MODEL, dict(BEDROCK_KEY_ROW), MODEL_PROVIDER_MISMATCH),
        ("custom", "local-stt", USER_KEY, CUSTOM_ENDPOINT_NOT_SUPPORTED),
        ("", "whisper-1", USER_KEY, PROVIDER_UNKNOWN),
    ],
    ids=["vertex-beta-model", "polly-on-bedrock", "custom", "no-provider"],
)
def test_transcription_refuses_before_the_provider_call(
    monkeypatch, provider, model, api_key, message
):
    handler, transcription = _stt_handler(monkeypatch, model, provider, api_key)

    with pytest.raises(CustomModelCredentialError, match=_matches(message)):
        handler._execute_transcription(api_key)

    transcription.assert_not_called()


# ---------------------------------------------------------------------------
# Audio-preview completions
# ---------------------------------------------------------------------------


def _custom_preview_handler():
    context = _audio_context(
        "gpt-4o-audio-preview",
        "custom",
        {"api_key": USER_KEY, "api_base": API_BASE},
    )
    return AudioPreviewHandler(context)


def test_audio_preview_refuses_a_custom_row_before_completion(monkeypatch):
    completion = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "completion", completion)

    result = _custom_preview_handler().execute_sync()

    assert result.failure == CUSTOM_ENDPOINT_NOT_SUPPORTED
    assert result.response is None
    completion.assert_not_called()


async def test_audio_preview_async_refuses_a_custom_row_before_completion(monkeypatch):
    completion = Mock(side_effect=RuntimeError("provider called"))
    acompletion = AsyncMock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "completion", completion)
    monkeypatch.setattr(litellm, "acompletion", acompletion)

    result = await _custom_preview_handler().execute_async()

    assert result.failure == CUSTOM_ENDPOINT_NOT_SUPPORTED
    assert result.response is None
    completion.assert_not_called()
    acompletion.assert_not_awaited()
