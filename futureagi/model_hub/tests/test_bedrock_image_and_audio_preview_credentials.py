"""Regression tests for Bedrock image region forwarding, AudioPreviewHandler
custom-provider refusal, and vertex_ai_beta audio credential enforcement.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.image_handler import (
    ImageHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts.audio_preview_handler import (
    AudioPreviewHandler,
)
from model_hub.utils.custom_model_credentials import (
    AWS_CREDENTIALS_REQUIRED,
    CUSTOM_ENDPOINT_NOT_SUPPORTED,
    VERTEX_AUDIO_NOT_SUPPORTED,
    CustomModelCredentialError,
    audio_api_key,
)


def test_audio_api_key_refuses_saved_credentials_for_vertex_ai_beta():
    with pytest.raises(CustomModelCredentialError, match=VERTEX_AUDIO_NOT_SUPPORTED):
        audio_api_key("saved-key", "vertex_ai_beta", "gemini-2.0-flash")

    with pytest.raises(CustomModelCredentialError, match=VERTEX_AUDIO_NOT_SUPPORTED):
        audio_api_key("saved-key", "openai", "vertex_ai_beta/gemini-2.0-flash")

    # Managed call with no saved credential remains allowed
    assert audio_api_key(None, "vertex_ai_beta", "gemini-2.0-flash") is None


def test_audio_preview_handler_refuses_custom_provider_payload():
    context = SimpleNamespace(
        model="gpt-4o-audio-preview",
        provider="custom",
        messages=[{"role": "user", "content": "hello"}],
        run_prompt_config={},
        organization_id="org-1",
        workspace_id=None,
        user_id=None,
    )
    handler = AudioPreviewHandler(context)
    base_payload = {
        "model": "gpt-4o-audio-preview",
        "messages": [{"role": "user", "content": "hello"}],
        "custom_llm_provider": "custom",
        "api_base": "https://custom.example.com/v1",
        "api_key": "saved-custom-key",
    }

    with pytest.raises(CustomModelCredentialError, match=CUSTOM_ENDPOINT_NOT_SUPPORTED):
        handler._build_audio_preview_payload(base_payload)


def test_image_handler_forwards_bedrock_aws_region_and_refuses_missing_region():
    captured = {}

    def _fake_image_generation(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(data=[SimpleNamespace(url="https://img.example/1.png")])

    # 1. Saved Bedrock dict with aws_region_name passes aws_region_name to LiteLLM
    ctx_with_region = SimpleNamespace(
        model="bedrock/amazon.titan-image-generator-v2:0",
        provider="bedrock",
        messages=[{"role": "user", "content": "a mountain"}],
        api_key={
            "api_key": "bedrock-bearer-token",
            "aws_region_name": "us-west-2",
        },
        run_prompt_config={},
        organization_id="org-1",
        workspace_id=None,
        user_id=None,
    )
    handler_ok = ImageHandler(ctx_with_region)
    with patch(
        "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.image_handler.litellm.image_generation",
        side_effect=_fake_image_generation,
    ):
        handler_ok._image_generation_response(0.0)
    assert captured["api_key"] == "bedrock-bearer-token"
    assert captured["aws_region_name"] == "us-west-2"

    # 2. Saved Bedrock credential without aws_region_name is refused
    ctx_no_region = SimpleNamespace(
        model="bedrock/amazon.titan-image-generator-v2:0",
        provider="bedrock",
        messages=[{"role": "user", "content": "a mountain"}],
        api_key={"api_key": "bedrock-bearer-token"},
        run_prompt_config={},
        organization_id="org-1",
        workspace_id=None,
        user_id=None,
    )
    handler_bad = ImageHandler(ctx_no_region)
    with (
        patch(
            "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.image_handler.litellm.image_generation"
        ) as mock_gen,
        pytest.raises(CustomModelCredentialError, match=AWS_CREDENTIALS_REQUIRED),
    ):
        handler_bad._image_generation_response(0.0)
    mock_gen.assert_not_called()
