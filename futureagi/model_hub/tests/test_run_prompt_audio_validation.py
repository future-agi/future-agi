"""Regression tests for validating audio attachments in Run Prompt configs."""

from __future__ import annotations

from unittest.mock import patch

from model_hub.serializers.run_prompt import PromptConfigSerializer


def _payload(model_name: str, content, *, model_type: str = "llm") -> dict:
    return {
        "messages": [{"role": "user", "content": content}],
        "run_prompt_config": {
            "modelName": model_name,
            "modelType": model_type,
        },
    }


def test_audio_url_attachment_rejected_for_non_audio_model():
    payload = _payload(
        "gpt-4o-mini",
        [
            {"type": "text", "text": "Transcribe this clip."},
            {"type": "audio_url", "audio_url": {"url": "https://example.com/clip.wav"}},
        ],
    )
    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            return_value="chat",
        ),
        patch("litellm.utils.supports_audio_input", return_value=False),
    ):
        serializer = PromptConfigSerializer(data=payload)
        assert not serializer.is_valid()
        assert "messages" in serializer.errors
        assert "does not support audio attachments" in str(
            serializer.errors["messages"]
        )


def test_input_audio_attachment_rejected_for_non_audio_model():
    payload = _payload(
        "claude-3-5-sonnet-20241022",
        [
            {"type": "text", "text": "Listen to this."},
            {
                "type": "input_audio",
                "input_audio": {"data": "UklGRg==", "format": "wav"},
            },
        ],
    )
    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            return_value="chat",
        ),
        patch("litellm.utils.supports_audio_input", return_value=False),
    ):
        serializer = PromptConfigSerializer(data=payload)
        assert not serializer.is_valid()
        assert "messages" in serializer.errors


def test_audio_url_attachment_allowed_for_audio_capable_model():
    payload = _payload(
        "gpt-4o-audio-preview",
        [
            {"type": "text", "text": "Summarize this audio."},
            {"type": "audio_url", "audio_url": {"url": "https://example.com/clip.mp3"}},
        ],
    )
    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            return_value="chat",
        ),
        patch("litellm.utils.supports_audio_input", return_value=True),
    ):
        serializer = PromptConfigSerializer(data=payload)
        assert serializer.is_valid(), serializer.errors


def test_audio_url_attachment_allowed_for_stt_model_type():
    payload = _payload(
        "whisper-1",
        [{"type": "audio_url", "audio_url": {"url": "https://example.com/clip.mp3"}}],
        model_type="stt",
    )
    serializer = PromptConfigSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors


def test_text_and_image_attachments_remain_allowed_for_non_audio_model():
    payload = _payload(
        "gpt-4o-mini",
        [
            {"type": "text", "text": "Describe this image."},
            {"type": "image_url", "image_url": {"url": "https://example.com/img.png"}},
        ],
    )
    serializer = PromptConfigSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
