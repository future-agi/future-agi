"""Unit tests for simulation audio-input evaluation model resolution."""

import pytest

from simulate.services.harness_evals import (
    FALLBACK_EVAL_MODEL,
    resolve_simulation_eval_model,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("model", ["turing_flash", "turing_small", "TURING_FLASH"])
@pytest.mark.parametrize(
    "mapping",
    [
        {"input": "recording_url"},
        {"audio": "call.assistant_recording"},
        {"customer": "customer_recording"},
        {"stereo": "stereo_recording_url"},
        {"voice": "voice_recording"},
        {"url": "audio_url"},
    ],
)
def test_audio_mapping_promotes_unsupported_turing_models_to_turing_large(
    model, mapping
):
    assert resolve_simulation_eval_model(model, mapping) == FALLBACK_EVAL_MODEL


@pytest.mark.parametrize("model", ["turing_flash", "turing_small", "gpt-4o", None])
def test_text_only_mapping_preserves_configured_model(model):
    mapping = {"input": "transcript", "context": "agent_prompt"}
    assert resolve_simulation_eval_model(model, mapping) == model


@pytest.mark.parametrize("model", ["turing_large", "gemini-2.5-pro", None])
def test_audio_mapping_preserves_audio_capable_or_unset_model(model):
    mapping = {"input": "recording_url"}
    assert resolve_simulation_eval_model(model, mapping) == model
