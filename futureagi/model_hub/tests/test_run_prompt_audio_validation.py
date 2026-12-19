"""Regression tests for validating audio attachments in Run Prompt configs."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

from model_hub.serializers.run_prompt import (
    AddRunPromptSerializer,
    EditRunPromptColumnSerializer,
    PreviewRunPromptSerializer,
    PromptConfigSerializer,
)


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


def test_real_ui_snake_case_payload_rejects_audio_for_non_audio_model():
    payload = {
        "model": "gpt-4o-mini",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Transcribe this audio."},
                    {
                        "type": "audio_url",
                        "audio_url": {"url": "https://example.com/clip.wav"},
                    },
                ],
            }
        ],
        "run_prompt_config": {
            "model_name": "gpt-4o-mini",
            "model_type": "llm",
            "providers": "openai",
        },
    }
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
        assert "gpt-4o-mini" in str(serializer.errors["messages"])


def test_real_ui_snake_case_stt_model_type_allows_audio():
    payload = {
        "model": "whisper-1",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "audio_url",
                        "audio_url": {"url": "https://example.com/clip.mp3"},
                    }
                ],
            }
        ],
        "run_prompt_config": {
            "model_name": "whisper-1",
            "model_type": "stt",
        },
    }
    serializer = PromptConfigSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors


def test_custom_ai_model_skips_audio_precheck():
    request = SimpleNamespace(
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace=SimpleNamespace(id=uuid.uuid4()),
        user=None,
    )
    payload = {
        "model": "gpt-4o-mini",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "audio_url",
                        "audio_url": {"url": "https://example.com/clip.wav"},
                    }
                ],
            }
        ],
        "run_prompt_config": {"model_name": "gpt-4o-mini", "model_type": "llm"},
    }
    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_models.resolve_scoped_custom_model",
            return_value=SimpleNamespace(user_model_id="gpt-4o-mini"),
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            return_value="chat",
        ),
        patch("litellm.utils.supports_audio_input", return_value=False),
    ):
        serializer = PromptConfigSerializer(data=payload, context={"request": request})
        assert serializer.is_valid(), serializer.errors


def test_unknown_custom_endpoint_skips_audio_precheck():
    payload = {
        "model": "my-custom-vllm-audio-endpoint",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "audio_url",
                        "audio_url": {"url": "https://example.com/clip.wav"},
                    }
                ],
            }
        ],
        "run_prompt_config": {
            "model_name": "my-custom-vllm-audio-endpoint",
            "model_type": "llm",
        },
    }
    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            return_value="chat",
        ),
        patch("litellm.utils.supports_audio_input", return_value=False),
    ):
        serializer = PromptConfigSerializer(data=payload)
        assert serializer.is_valid(), serializer.errors


def test_dataset_audio_column_variable_rejected_for_non_audio_model():
    dataset_id = str(uuid.uuid4())
    column_id = str(uuid.uuid4())
    base_config = {
        "model": "gpt-4o-mini",
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "Transcribe {{call_audio}}"}],
            }
        ],
        "run_prompt_config": {
            "model_name": "gpt-4o-mini",
            "model_type": "llm",
        },
    }
    with (
        patch.object(
            PromptConfigSerializer,
            "_get_dataset_audio_columns",
            return_value=[(column_id, "call_audio")],
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            return_value="chat",
        ),
        patch("litellm.utils.supports_audio_input", return_value=False),
    ):
        add_ser = AddRunPromptSerializer(
            data={"dataset_id": dataset_id, "name": "out", "config": base_config}
        )
        assert not add_ser.is_valid()
        assert "messages" in add_ser.errors

        preview_ser = PreviewRunPromptSerializer(
            data={
                "dataset_id": dataset_id,
                "name": "out",
                "first_n_rows": 2,
                "config": base_config,
            }
        )
        assert not preview_ser.is_valid()
        assert "messages" in preview_ser.errors

        edit_ser = EditRunPromptColumnSerializer(
            data={
                "dataset_id": dataset_id,
                "column_id": str(uuid.uuid4()),
                "config": base_config,
            }
        )
        assert not edit_ser.is_valid()
        assert "messages" in edit_ser.errors


def test_dataset_audio_column_variable_allowed_for_audio_model_and_text_columns():
    dataset_id = str(uuid.uuid4())
    column_id = str(uuid.uuid4())
    audio_ref_config = {
        "model": "gpt-4o-audio-preview",
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "Summarize {{call_audio}}"}],
            }
        ],
        "run_prompt_config": {
            "model_name": "gpt-4o-audio-preview",
            "model_type": "llm",
        },
    }
    text_ref_config = {
        "model": "gpt-4o-mini",
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "Summarize {{notes}}"}],
            }
        ],
        "run_prompt_config": {
            "model_name": "gpt-4o-mini",
            "model_type": "llm",
        },
    }
    with (
        patch.object(
            PromptConfigSerializer,
            "_get_dataset_audio_columns",
            return_value=[(column_id, "call_audio")],
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            return_value="chat",
        ),
    ):
        with patch("litellm.utils.supports_audio_input", return_value=True):
            audio_ok = AddRunPromptSerializer(
                data={
                    "dataset_id": dataset_id,
                    "name": "out",
                    "config": audio_ref_config,
                }
            )
            assert audio_ok.is_valid(), audio_ok.errors

        with patch("litellm.utils.supports_audio_input", return_value=False):
            text_ok = AddRunPromptSerializer(
                data={
                    "dataset_id": dataset_id,
                    "name": "out",
                    "config": text_ref_config,
                }
            )
            assert text_ok.is_valid(), text_ok.errors
