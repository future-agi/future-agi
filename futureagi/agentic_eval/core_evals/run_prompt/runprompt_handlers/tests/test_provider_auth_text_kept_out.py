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
    return ModelHandlerContext(
        model=model,
        messages=MESSAGES,
        organization_id="org-1",
        api_key="test-key",
        provider="openai",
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
