"""Prompt-run handlers keep a provider's authentication text out of logs and
out of the error streamed to the UI.

A provider that rejects credentials can quote them in its error. The image,
speech and transcription handlers log only the error type and status code
when a provider call fails, with no traceback. A streamed run that fails on
rejected credentials tells the UI a fixed message instead of the provider's
text.
"""

from unittest.mock import MagicMock, patch

import litellm
import pytest
from structlog.testing import capture_logs

from agentic_eval.core_evals.run_prompt.runprompt_handlers import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import (
    ImageHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts import (
    SpeechAPIHandler,
)

SECRET = "sk-live-abcdef0123456789SECRET"
MESSAGES = [{"role": "user", "content": "Draw a cat"}]


def _rejected(model="dall-e-3"):
    return litellm.AuthenticationError(
        message=f"Incorrect API key provided: {SECRET}",
        llm_provider="openai",
        model=model,
    )


def _context(model, **overrides):
    provider = overrides.pop("provider", "openai")
    return ModelHandlerContext(
        model=model,
        messages=MESSAGES,
        organization_id="org-1",
        api_key="test-key",
        provider=provider,
        **overrides,
    )


@pytest.mark.unit
def test_a_rejected_image_request_logs_no_provider_text():
    # The handler binds its logger when it is made, so it is made while
    # the logs are captured.
    with (
        capture_logs() as logs,
        patch("litellm.image_generation", side_effect=_rejected()),
        pytest.raises(litellm.AuthenticationError),
    ):
        ImageHandler(_context("dall-e-3")).execute_sync()

    assert SECRET not in repr(logs)
    [failure] = [e for e in logs if e["event"] == "Image generation failed"]
    assert failure["error_type"] == "AuthenticationError"
    assert "exc_info" not in failure


@pytest.mark.unit
def test_a_rejected_speech_request_logs_no_provider_text():
    with (
        capture_logs() as logs,
        patch("litellm.speech", side_effect=_rejected("tts-1")),
    ):
        handler = SpeechAPIHandler(_context("tts-1"))
        handler._extract_input_text = MagicMock(return_value="Hello")
        handler._build_speech_params = MagicMock(return_value={"model": "tts-1"})
        handler.execute_sync()

    assert SECRET not in repr(logs)
    [failure] = [e for e in logs if e["event"] == "Speech API TTS execution failed"]
    assert failure["error_type"] == "AuthenticationError"
    assert "exc_info" not in failure


@pytest.mark.unit
@pytest.mark.parametrize("saved_key", [True, False])
def test_rejected_credentials_reach_the_ui_as_a_fixed_message(saved_key):
    handler = ImageHandler(_context("dall-e-3", uses_saved_provider_key=saved_key))
    wrapped = RuntimeError("Image generation failed")
    wrapped.__cause__ = _rejected()

    text = handler._ws_error_text(wrapped)

    assert SECRET not in text
    if saved_key:
        assert "was rejected by the provider" in text
    else:
        assert text.startswith("The provider rejected this model's credentials.")


@pytest.mark.unit
def test_other_errors_reach_the_ui_as_they_are():
    handler = ImageHandler(_context("dall-e-3"))

    assert handler._ws_error_text(ValueError("Prompt is empty")) == "Prompt is empty"


class _HttpStatusWrapper(Exception):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.response = MagicMock(status_code=status_code)


@pytest.mark.unit
@pytest.mark.parametrize(
    "status_code, saved_key, expected",
    [
        (401, False, "The provider rejected this model's credentials."),
        # The row fails with the same text; only a LiteLLM authentication error
        # is recorded as a rejected key.
        (401, True, "Authentication failed:"),
        # A 403 refuses the request, not the key.
        (403, False, "The provider refused this request (403)."),
        (403, True, "The provider refused this request (403)."),
    ],
)
def test_custom_tts_and_stt_http_status_wrappers_get_fixed_ws_message(
    status_code, saved_key, expected
):
    handler = SpeechAPIHandler(_context("tts-1", uses_saved_provider_key=saved_key))
    err = _HttpStatusWrapper(f"Provider rejected key: {SECRET}", status_code)

    text = handler._ws_error_text(err)

    assert SECRET not in text
    assert text.startswith(expected)


@pytest.mark.unit
def test_deepgram_plain_exception_gets_fixed_ws_message():
    handler = SpeechAPIHandler(
        _context("aura-asteria-en", uses_saved_provider_key=False)
    )
    err = Exception(
        f"Deepgram TTS API error: 401 Unauthorized - invalid api key {SECRET}"
    )

    text = handler._ws_error_text(err)

    assert SECRET not in text
    assert text.startswith("The provider rejected this model's credentials.")


@pytest.mark.unit
def test_custom_tts_handler_logs_no_provider_text_and_sanitizes_failure():
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts import (
        CustomTTSHandler,
    )

    err = _HttpStatusWrapper(f"Rejected credentials: {SECRET}", 401)
    with capture_logs() as logs:
        handler = CustomTTSHandler(_context("aura-asteria-en", provider="deepgram"))
        handler._get_speech_handler = MagicMock(side_effect=err)
        resp = handler.execute_sync()

    assert SECRET not in repr(logs)
    assert resp.failure is not None
    assert SECRET not in resp.failure
    [failure] = [e for e in logs if e["event"] == "Custom TTS execution failed"]
    assert failure["error_type"] == "_HttpStatusWrapper"
    assert failure["status_code"] == 401
    assert "exc_info" not in failure


@pytest.mark.unit
def test_audio_preview_handler_logs_no_provider_text_and_sanitizes_failure():
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts import (
        AudioPreviewHandler,
    )

    with (
        capture_logs() as logs,
        patch(
            "litellm.completion",
            side_effect=_rejected("gpt-4o-audio-preview"),
        ),
    ):
        handler = AudioPreviewHandler(_context("gpt-4o-audio-preview"))
        handler._prepare_audio_messages = MagicMock(return_value=MESSAGES)
        handler._build_completion_params = MagicMock(
            return_value={"model": "gpt-4o-audio-preview", "messages": MESSAGES}
        )
        resp = handler.execute_sync()

    assert SECRET not in repr(logs)
    assert resp.failure is not None
    assert SECRET not in resp.failure
    [failure] = [e for e in logs if e["event"] == "Audio-preview TTS execution failed"]
    assert failure["error_type"] in ("AuthenticationError", "Exception")
    assert "exc_info" not in failure


@pytest.mark.unit
def test_tts_router_logs_no_provider_text_and_sanitizes_failure():
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import (
        TTSHandler,
    )

    with capture_logs() as logs:
        handler = TTSHandler(_context("tts-1"))
        handler._validate_context = MagicMock()
        handler._get_sub_handler = MagicMock(side_effect=_rejected("tts-1"))
        resp = handler.execute_sync()

    assert SECRET not in repr(logs)
    assert resp.failure is not None
    assert SECRET not in resp.failure
    [failure] = [e for e in logs if e["event"] == "TTS sync execution failed"]
    assert failure["error_type"] == "AuthenticationError"
    assert "exc_info" not in failure


@pytest.mark.unit
def test_ws_lifecycle_routes_failed_handler_response_through_ws_error_text():
    ws_manager = MagicMock()
    handler = SpeechAPIHandler(_context("tts-1", uses_saved_provider_key=False))
    handler._get_ws_manager = MagicMock(return_value=ws_manager)
    handler._extract_input_text = MagicMock(return_value="Hello")
    handler._build_speech_params = MagicMock(return_value={"model": "tts-1"})

    with patch("litellm.speech", side_effect=_rejected("tts-1")):
        resp = handler.execute_with_ws_lifecycle_sync()

    assert resp.failure is not None
    assert SECRET not in resp.failure
    ws_manager.send_completed_message.assert_not_called()
    ws_manager.send_error_message.assert_called_once()
    sent_error = ws_manager.send_error_message.call_args.kwargs["error"]
    assert SECRET not in sent_error
    assert sent_error.startswith("The provider rejected this model's credentials.")


@pytest.mark.unit
def test_ws_send_error_failure_does_not_chain_active_provider_exception():
    ws_manager = MagicMock()
    ws_manager.send_error_message.side_effect = RuntimeError("socket closed")
    handler = ImageHandler(_context("dall-e-3"))

    with capture_logs() as logs:
        try:
            raise _rejected()
        except Exception:
            handler._ws_send_error(ws_manager, "fixed message")

    assert SECRET not in repr(logs)
    [failure] = [
        e for e in logs if e["event"] == "Failed to send WebSocket error message"
    ]
    assert failure["error_type"] == "RuntimeError"
    assert "exc_info" not in failure


@pytest.mark.unit
def test_litellm_response_new_preserves_custom_model_credential_error():
    from types import SimpleNamespace

    from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
        HandlerResponse,
    )
    from model_hub.utils.custom_model_credentials import (
        API_KEY_REQUIRED,
        CustomModelCredentialError,
    )

    runner = RunPrompt.__new__(RunPrompt)
    runner.model = "custom-tts"
    runner.messages = MESSAGES
    runner.run_prompt_config = {}
    runner.organization_id = "org-1"
    runner.workspace_id = "ws-1"
    runner.temperature = None
    runner.max_tokens = None
    runner.output_format = "string"

    cred_err = CustomModelCredentialError(API_KEY_REQUIRED)
    fake_handler = MagicMock()
    fake_handler.execute_sync.return_value = HandlerResponse(
        response=None,
        start_time=0.0,
        end_time=0.1,
        model="custom-tts",
        metadata={},
        failure=str(cred_err),
        error=cred_err,
    )
    fake_manager = SimpleNamespace(
        get_provider=lambda **_kw: "openai",
        get_api_key=lambda **_kw: "",
        api_key_entry=None,
    )

    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.LiteLLMModelManager",
            return_value=fake_manager,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.ModelHandlerContext.from_run_prompt",
            return_value=_context("custom-tts"),
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.ModelHandlerFactory.create_handler",
            return_value=fake_handler,
        ),
        pytest.raises(CustomModelCredentialError, match=API_KEY_REQUIRED),
    ):
        runner._litellm_response_new(streaming=False)
