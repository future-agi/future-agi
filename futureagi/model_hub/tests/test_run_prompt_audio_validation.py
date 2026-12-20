"""Unit tests for Run Prompt audio-attachment validation prior to execution."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from model_hub.views.run_prompt import _validate_audio_attachments_for_model

AUDIO_MESSAGES = [
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "Summarize this call"},
            {"type": "audio_url", "audio_url": {"url": "https://example.com/call.wav"}},
        ],
    }
]


@pytest.mark.unit
class TestRunPromptAudioAttachmentValidation:
    def test_rejects_audio_attachment_for_model_without_audio_input(self):
        with (
            patch("model_hub.views.run_prompt.get_model_mode", return_value="chat"),
            patch(
                "model_hub.views.run_prompt.litellm.utils.supports_audio_input",
                return_value=False,
            ),
            pytest.raises(ValueError, match="does not support audio input"),
        ):
            _validate_audio_attachments_for_model("gpt-4o-mini", AUDIO_MESSAGES)

    def test_accepts_audio_attachment_when_model_supports_audio_input(self):
        with (
            patch("model_hub.views.run_prompt.get_model_mode", return_value="chat"),
            patch(
                "model_hub.views.run_prompt.litellm.utils.supports_audio_input",
                return_value=True,
            ),
        ):
            _validate_audio_attachments_for_model(
                "gpt-4o-audio-preview", AUDIO_MESSAGES
            )

    def test_accepts_audio_attachment_for_stt_mode_model(self):
        with (
            patch("model_hub.views.run_prompt.get_model_mode", return_value="stt"),
            patch(
                "model_hub.views.run_prompt.litellm.utils.supports_audio_input",
                return_value=False,
            ),
        ):
            _validate_audio_attachments_for_model("whisper-1", AUDIO_MESSAGES)

    def test_allows_text_only_prompt_on_text_only_model(self):
        text_only = [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}]
        with (
            patch("model_hub.views.run_prompt.get_model_mode", return_value="chat"),
            patch(
                "model_hub.views.run_prompt.litellm.utils.supports_audio_input",
                return_value=False,
            ),
        ):
            _validate_audio_attachments_for_model("gpt-4o-mini", text_only)

    def test_rejects_input_audio_block_for_non_audio_model(self):
        msgs = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": "UklGRg==", "format": "wav"},
                    }
                ],
            }
        ]
        with (
            patch("model_hub.views.run_prompt.get_model_mode", return_value="chat"),
            patch(
                "model_hub.views.run_prompt.litellm.utils.supports_audio_input",
                return_value=False,
            ),
            pytest.raises(ValueError, match="does not support audio input"),
        ):
            _validate_audio_attachments_for_model("gpt-4o-mini", msgs)
