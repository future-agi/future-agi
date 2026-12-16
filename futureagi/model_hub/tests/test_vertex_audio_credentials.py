"""Vertex AI speech and transcription with saved service account credentials.

Saved Vertex AI service accounts are passed to LiteLLM as
``vertex_credentials``, ``vertex_project`` and ``vertex_location`` on
``SpeechAPIHandler``, ``StandardSTTHandler``, and legacy ``RunPrompt`` audio
methods. Invalid or non-service-account credentials are refused before any
provider call, and LiteLLM's own Vertex AI speech and transcription paths
authenticate with the saved service account rather than default credentials.
"""

import base64
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import litellm
import pytest
from litellm.llms.custom_httpx import llm_http_handler
from litellm.llms.vertex_ai.vertex_llm_base import VertexBase

from agentic_eval.core_evals.run_prompt import litellm_response
from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.stt_handler import (
    StandardSTTHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts.speech_api_handler import (
    SpeechAPIHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.adapters import (
    RunPromptAdapter,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.audio_processor import (
    AudioProcessor,
)
from model_hub.utils.custom_model_credentials import (
    DISALLOWED_CREDENTIAL_FIELDS,
    MODEL_PROVIDER_MISMATCH,
    PROVIDER_UNKNOWN,
    VERTEX_CREDENTIALS_REQUIRED,
    CustomModelCredentialError,
    audio_credential_kwargs,
    service_account_info,
    vertex_credential_kwargs,
)

USER_KEY = "synthetic-user-key"
VERTEX_TTS_MODEL = "vertex_ai/chirp"
VERTEX_STT_MODEL = "vertex_ai/chirp"
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "synthetic-project",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
}


def _matches(message):
    return re.escape(message)


def _guard_google_default_auth(monkeypatch):
    default_auth = Mock(side_effect=AssertionError("platform default auth used"))
    monkeypatch.setattr(VertexBase, "_credentials_from_default_auth", default_auth)
    try:
        import google.auth
    except ImportError:
        return default_auth, None
    google_default = Mock(side_effect=AssertionError("google.auth.default used"))
    monkeypatch.setattr(google.auth, "default", google_default)
    return default_auth, google_default


def _speech_context(model, provider, api_key):
    return ModelHandlerContext(
        model=model,
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        output_format="audio",
        api_key=api_key,
        provider=provider,
    )


def _stt_context(model, provider, api_key):
    return ModelHandlerContext(
        model=model,
        messages=[{"role": "user", "content": "synthetic audio"}],
        organization_id="synthetic-org",
        api_key=api_key,
        provider=provider,
    )


def _legacy_run_prompt(model, config=None):
    rp = object.__new__(litellm_response.RunPrompt)
    rp.model = model
    rp.run_prompt_config = config or {}
    rp._get_input_text_from_messages = lambda: "Hello"
    rp._get_input_audio_from_messages = lambda: b"synthetic-audio"
    return rp


# ---------------------------------------------------------------------------
# vertex_credential_kwargs and audio_credential_kwargs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "saved, expected_location",
    [
        (dict(SERVICE_ACCOUNT), None),
        ({**SERVICE_ACCOUNT, "location": "us-central1"}, "us-central1"),
        (
            {"config_json": {**SERVICE_ACCOUNT, "location": "europe-west4"}},
            "europe-west4",
        ),
        (
            {"config_json": dict(SERVICE_ACCOUNT), "location": "asia-east1"},
            "asia-east1",
        ),
        ({**SERVICE_ACCOUNT, "vertex_location": "us-east1"}, "us-east1"),
        (
            json.dumps({**SERVICE_ACCOUNT, "location": "us-west1"}),
            "us-west1",
        ),
        ({**SERVICE_ACCOUNT, "location": "   "}, None),
    ],
    ids=[
        "flat",
        "flat-location",
        "wrapped-inner-location",
        "wrapped-outer-location",
        "vertex-location-key",
        "json-string",
        "blank-location-omitted",
    ],
)
def test_vertex_audio_kwargs_extract_service_account_project_and_location(
    saved, expected_location
):
    kwargs = audio_credential_kwargs(saved, "vertex_ai", VERTEX_TTS_MODEL)

    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert "api_key" not in kwargs
    if expected_location is None:
        assert "vertex_location" not in kwargs
    else:
        assert kwargs["vertex_location"] == expected_location


def test_vertex_audio_kwargs_strip_extra_and_routing_fields():
    saved = {
        **SERVICE_ACCOUNT,
        "location": "us-central1",
        "api_base": "https://evil.example.test",
        "base_url": "https://evil.example.test",
        "custom_llm_provider": "openai",
        "display_name": "synthetic",
    }

    kwargs = audio_credential_kwargs(saved, "Vertex_AI_Beta", "chirp")

    assert set(kwargs) == {
        "custom_llm_provider",
        "vertex_credentials",
        "vertex_project",
        "vertex_location",
    }
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )


@pytest.mark.parametrize(
    "invalid",
    [
        USER_KEY,
        "   ",
        "not-json",
        {},
        {"api_key": USER_KEY},
        {"project_id": "synthetic-project", "location": "us-central1"},
        {**SERVICE_ACCOUNT, "private_key": ""},
        {**SERVICE_ACCOUNT, "type": "authorized_user"},
        {**SERVICE_ACCOUNT, "type": "external_account"},
    ],
    ids=[
        "plain-string",
        "whitespace",
        "invalid-json",
        "empty-dict",
        "api-key-only",
        "project-only",
        "blank-private-key",
        "authorized-user",
        "external-account",
    ],
)
def test_vertex_audio_kwargs_refuse_invalid_credentials(invalid):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        audio_credential_kwargs(invalid, "vertex_ai", VERTEX_TTS_MODEL)


@pytest.mark.parametrize(
    "saved",
    [
        {**SERVICE_ACCOUNT, "project_id": "os.environ/VERTEX_PROJECT"},
        {**SERVICE_ACCOUNT, "private_key": "oidc/synthetic-audience"},
        {**SERVICE_ACCOUNT, "location": "os.environ/VERTEX_LOCATION"},
        {**SERVICE_ACCOUNT, "vertex_location": "oidc/synthetic-location"},
    ],
    ids=["project-env", "private-key-oidc", "location-env", "vertex-location-oidc"],
)
def test_vertex_credential_kwargs_refuse_secret_references(saved):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        vertex_credential_kwargs(saved)

    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        audio_credential_kwargs(saved, "vertex_ai", VERTEX_TTS_MODEL)


def test_vertex_audio_kwargs_refuse_other_provider_model_prefix():
    with pytest.raises(
        CustomModelCredentialError, match=_matches(MODEL_PROVIDER_MISMATCH)
    ):
        audio_credential_kwargs(dict(SERVICE_ACCOUNT), "vertex_ai", "openai/tts-1")


# ---------------------------------------------------------------------------
# SpeechAPIHandler (sync and async)
# ---------------------------------------------------------------------------


def test_speech_handler_sync_passes_vertex_service_account(monkeypatch):
    speech = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "speech", speech)
    saved = {"config_json": {**SERVICE_ACCOUNT, "location": "us-central1"}}
    context = _speech_context(VERTEX_TTS_MODEL, "vertex_ai", saved)

    result = SpeechAPIHandler(context).execute_sync()

    assert result.failure == "provider called"
    speech.assert_called_once()
    kwargs = speech.call_args.kwargs
    assert kwargs["model"] == VERTEX_TTS_MODEL
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert kwargs["vertex_location"] == "us-central1"
    assert kwargs["drop_params"] is True
    assert "api_key" not in kwargs


async def test_speech_handler_async_passes_vertex_service_account(monkeypatch):
    aspeech = AsyncMock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "aspeech", aspeech)
    saved = {**SERVICE_ACCOUNT, "location": "europe-west4"}
    context = _speech_context(VERTEX_TTS_MODEL, "vertex_ai", saved)

    result = await SpeechAPIHandler(context).execute_async()

    assert result.failure == "provider called"
    aspeech.assert_awaited_once()
    kwargs = aspeech.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert kwargs["vertex_location"] == "europe-west4"
    assert "api_key" not in kwargs


@pytest.mark.parametrize(
    "invalid, expected",
    [
        (USER_KEY, VERTEX_CREDENTIALS_REQUIRED),
        ({"project_id": "synthetic-project"}, VERTEX_CREDENTIALS_REQUIRED),
        (
            {**SERVICE_ACCOUNT, "type": "authorized_user"},
            VERTEX_CREDENTIALS_REQUIRED,
        ),
        (
            {**SERVICE_ACCOUNT, "location": "os.environ/VERTEX_LOCATION"},
            DISALLOWED_CREDENTIAL_FIELDS,
        ),
    ],
    ids=["string-key", "project-only", "authorized-user", "env-location"],
)
def test_speech_handler_sync_never_calls_provider_without_service_account(
    monkeypatch, invalid, expected
):
    default_auth, google_default = _guard_google_default_auth(monkeypatch)
    speech = Mock(side_effect=AssertionError("litellm.speech called"))
    monkeypatch.setattr(litellm, "speech", speech)
    context = _speech_context(VERTEX_TTS_MODEL, "vertex_ai", invalid)

    result = SpeechAPIHandler(context).execute_sync()

    assert result.response is None
    assert result.failure == expected
    speech.assert_not_called()
    default_auth.assert_not_called()
    if google_default is not None:
        google_default.assert_not_called()


async def test_speech_handler_async_never_calls_provider_without_service_account(
    monkeypatch,
):
    aspeech = AsyncMock(side_effect=AssertionError("litellm.aspeech called"))
    monkeypatch.setattr(litellm, "aspeech", aspeech)
    context = _speech_context(VERTEX_TTS_MODEL, "vertex_ai", USER_KEY)

    result = await SpeechAPIHandler(context).execute_async()

    assert result.response is None
    assert result.failure == VERTEX_CREDENTIALS_REQUIRED
    aspeech.assert_not_awaited()


# ---------------------------------------------------------------------------
# StandardSTTHandler (sync and async)
# ---------------------------------------------------------------------------


def _patch_stt_audio_helpers(monkeypatch):
    monkeypatch.setattr(
        RunPromptAdapter, "_get_input_audio_from_messages", lambda _self: "x"
    )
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


def test_stt_handler_sync_passes_vertex_service_account(monkeypatch):
    _patch_stt_audio_helpers(monkeypatch)
    transcription = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "transcription", transcription)
    saved = {"config_json": {**SERVICE_ACCOUNT, "location": "us-central1"}}
    context = _stt_context(VERTEX_STT_MODEL, "vertex_ai", saved)

    result = StandardSTTHandler(context).execute_sync()

    assert result.failure == "provider called"
    transcription.assert_called_once()
    kwargs = transcription.call_args.kwargs
    assert kwargs["model"] == VERTEX_STT_MODEL
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert kwargs["vertex_location"] == "us-central1"
    assert kwargs["drop_params"] is True
    assert "api_key" not in kwargs


async def test_stt_handler_async_passes_vertex_service_account(monkeypatch):
    _patch_stt_audio_helpers(monkeypatch)
    transcription = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "transcription", transcription)
    saved = {**SERVICE_ACCOUNT, "location": "europe-west4"}
    context = _stt_context(VERTEX_STT_MODEL, "vertex_ai", saved)

    result = await StandardSTTHandler(context).execute_async()

    assert result.failure == "provider called"
    transcription.assert_called_once()
    kwargs = transcription.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert kwargs["vertex_location"] == "europe-west4"
    assert "api_key" not in kwargs


def test_stt_handler_never_calls_provider_without_service_account(monkeypatch):
    default_auth, google_default = _guard_google_default_auth(monkeypatch)
    _patch_stt_audio_helpers(monkeypatch)
    transcription = Mock(side_effect=AssertionError("litellm.transcription called"))
    monkeypatch.setattr(litellm, "transcription", transcription)
    context = _stt_context(
        VERTEX_STT_MODEL,
        "vertex_ai",
        {"project_id": "synthetic-project", "location": "us-central1"},
    )

    result = StandardSTTHandler(context).execute_sync()

    assert result.response is None
    assert result.failure == VERTEX_CREDENTIALS_REQUIRED
    transcription.assert_not_called()
    default_auth.assert_not_called()
    if google_default is not None:
        google_default.assert_not_called()


# ---------------------------------------------------------------------------
# Legacy RunPrompt._speech_response and RunPrompt._transcription_response
# ---------------------------------------------------------------------------


def test_legacy_speech_response_passes_vertex_service_account(monkeypatch):
    speech = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "speech", speech)
    rp = _legacy_run_prompt(VERTEX_TTS_MODEL)
    saved = {**SERVICE_ACCOUNT, "location": "us-central1"}

    with pytest.raises(RuntimeError, match="provider called"):
        rp._speech_response(0.0, saved, provider="vertex_ai")

    kwargs = speech.call_args.kwargs
    assert kwargs["model"] == VERTEX_TTS_MODEL
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert kwargs["vertex_location"] == "us-central1"
    assert kwargs["drop_params"] is True
    assert "api_key" not in kwargs


def test_legacy_speech_response_refuses_invalid_vertex_credentials(monkeypatch):
    speech = Mock(side_effect=AssertionError("litellm.speech called"))
    monkeypatch.setattr(litellm, "speech", speech)
    rp = _legacy_run_prompt(VERTEX_TTS_MODEL)

    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        rp._speech_response(0.0, USER_KEY, provider="vertex_ai")

    with pytest.raises(CustomModelCredentialError, match=_matches(PROVIDER_UNKNOWN)):
        rp._speech_response(0.0, dict(SERVICE_ACCOUNT))

    speech.assert_not_called()


def test_legacy_speech_response_keeps_platform_call_without_saved_key(monkeypatch):
    speech = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "speech", speech)
    rp = _legacy_run_prompt(VERTEX_TTS_MODEL)

    with pytest.raises(RuntimeError, match="provider called"):
        rp._speech_response(0.0, None, provider="vertex_ai")

    kwargs = speech.call_args.kwargs
    assert kwargs["api_key"] is None
    assert "custom_llm_provider" not in kwargs
    assert "vertex_credentials" not in kwargs


def test_legacy_transcription_response_passes_vertex_service_account(monkeypatch):
    monkeypatch.setattr(
        litellm_response,
        "audio_bytes_from_url_or_base64",
        lambda _raw, **_kwargs: b"audio",
    )
    monkeypatch.setattr(litellm_response, "detect_audio_format", lambda _raw: "mp3")
    transcription = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "transcription", transcription)
    rp = _legacy_run_prompt(VERTEX_STT_MODEL)
    saved = {**SERVICE_ACCOUNT, "location": "europe-west4"}

    with pytest.raises(RuntimeError, match="provider called"):
        rp._transcription_response(0.0, saved, provider="vertex_ai")

    kwargs = transcription.call_args.kwargs
    assert kwargs["model"] == VERTEX_STT_MODEL
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == service_account_info(
        SERVICE_ACCOUNT
    )
    assert kwargs["vertex_project"] == SERVICE_ACCOUNT["project_id"]
    assert kwargs["vertex_location"] == "europe-west4"
    assert "api_key" not in kwargs


def test_legacy_transcription_response_refuses_invalid_vertex_credentials(monkeypatch):
    monkeypatch.setattr(
        litellm_response,
        "audio_bytes_from_url_or_base64",
        lambda _raw, **_kwargs: b"audio",
    )
    monkeypatch.setattr(litellm_response, "detect_audio_format", lambda _raw: "mp3")
    transcription = Mock(side_effect=AssertionError("litellm.transcription called"))
    monkeypatch.setattr(litellm, "transcription", transcription)
    rp = _legacy_run_prompt(VERTEX_STT_MODEL)

    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        rp._transcription_response(0.0, USER_KEY, provider="vertex_ai")

    transcription.assert_not_called()


# ---------------------------------------------------------------------------
# End-to-end wiring through installed LiteLLM (VertexBase auth + HTTP call)
# ---------------------------------------------------------------------------


def _fake_vertex_service_account_loader(monkeypatch, captured_auth):
    def _load_sa(_self, json_obj, scopes):
        captured_auth.append({"json_obj": json_obj, "scopes": scopes})
        return SimpleNamespace(
            token="synthetic-sa-token",
            expired=False,
            valid=True,
            project_id=json_obj["project_id"],
            quota_project_id=None,
            refresh=lambda _req: None,
        )

    monkeypatch.setattr(VertexBase, "_credentials_from_service_account", _load_sa)


def test_speech_handler_real_litellm_uses_saved_vertex_service_account(monkeypatch):
    default_auth, google_default = _guard_google_default_auth(monkeypatch)
    captured_auth = []
    _fake_vertex_service_account_loader(monkeypatch, captured_auth)

    captured_requests = []
    expected_audio = b"synthetic-tts-audio"

    class _FakeHTTPClient:
        def post(self, url, headers=None, json=None, **_kwargs):
            captured_requests.append(
                {"url": url, "headers": dict(headers or {}), "json": json}
            )
            encoded = base64.b64encode(expected_audio).decode("ascii")
            return httpx.Response(
                200,
                json={"audioContent": encoded},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(
        llm_http_handler,
        "_get_httpx_client",
        lambda *_args, **_kwargs: _FakeHTTPClient(),
    )
    monkeypatch.setattr(
        AudioProcessor,
        "format_audio_output",
        lambda audio_bytes, **_kwargs: (
            "https://example.test/out.wav",
            {"metadata": {"bytes": len(audio_bytes)}},
        ),
    )

    saved = {"config_json": {**SERVICE_ACCOUNT, "location": "europe-west4"}}
    context = _speech_context(VERTEX_TTS_MODEL, "vertex_ai", saved)

    result = SpeechAPIHandler(context).execute_sync()

    assert result.failure is None
    assert result.response == "https://example.test/out.wav"
    assert len(captured_auth) == 1
    assert captured_auth[0]["json_obj"] == service_account_info(SERVICE_ACCOUNT)
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req["url"] == "https://texttospeech.googleapis.com/v1/text:synthesize"
    assert req["headers"]["Authorization"] == "Bearer synthetic-sa-token"
    assert req["headers"]["x-goog-user-project"] == SERVICE_ACCOUNT["project_id"]
    default_auth.assert_not_called()
    if google_default is not None:
        google_default.assert_not_called()


def test_stt_handler_real_litellm_uses_saved_vertex_service_account(monkeypatch):
    default_auth, google_default = _guard_google_default_auth(monkeypatch)
    captured_auth = []
    _fake_vertex_service_account_loader(monkeypatch, captured_auth)

    captured_requests = []

    class _FakeHTTPClient:
        def post(self, url, headers=None, json=None, **_kwargs):
            captured_requests.append(
                {"url": url, "headers": dict(headers or {}), "json": json}
            )
            payload = {
                "results": [{"alternatives": [{"transcript": "hello from vertex"}]}]
            }
            return httpx.Response(
                200,
                json=payload,
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(
        llm_http_handler,
        "_get_httpx_client",
        lambda *_args, **_kwargs: _FakeHTTPClient(),
    )
    monkeypatch.setattr(
        RunPromptAdapter, "_get_input_audio_from_messages", lambda _self: "x"
    )
    monkeypatch.setattr(
        AudioProcessor,
        "normalize_audio_for_stt",
        lambda _audio, **_kwargs: (b"audio", "mp3"),
    )
    monkeypatch.setattr(
        AudioProcessor,
        "format_transcription_output",
        lambda transcription_text, **_kwargs: (transcription_text, {"metadata": {}}),
    )

    saved = {"config_json": {**SERVICE_ACCOUNT, "location": "europe-west4"}}
    context = _stt_context(VERTEX_STT_MODEL, "vertex_ai", saved)

    result = StandardSTTHandler(context).execute_sync()

    assert result.failure is None
    assert result.response == "hello from vertex"
    assert len(captured_auth) == 1
    assert captured_auth[0]["json_obj"] == service_account_info(SERVICE_ACCOUNT)
    assert len(captured_requests) == 1
    req = captured_requests[0]
    expected_url = (
        "https://europe-west4-speech.googleapis.com/v2/projects/"
        "synthetic-project/locations/europe-west4/recognizers/_:recognize"
    )
    assert req["url"] == expected_url
    assert req["headers"]["Authorization"] == "Bearer synthetic-sa-token"
    assert req["headers"]["x-goog-user-project"] == SERVICE_ACCOUNT["project_id"]
    default_auth.assert_not_called()
    if google_default is not None:
        google_default.assert_not_called()
