"""Custom ElevenLabs voices must reach the SDK with their own voice ID.

A saved custom voice arrives at ``elevenlabs_speech_response`` as
``{"voice": "<display name>", "voice_id": "<ElevenLabs voice ID>"}`` (see
``normalize_voice_config`` and ``resolve_voice_id``). ElevenLabs voice IDs are
20 characters long.
"""

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.run_prompt.other_services.elevenlabs_response import (
    VOICE_ID_MAP,
    elevenlabs_speech_response,
)

pytestmark = pytest.mark.unit

# A real-shaped ElevenLabs voice ID that is not one of the built-in voices.
CUSTOM_VOICE_ID = "Hi6tnmUNNYzDCgW5eJyH"


def _resolved_voice_id(config):
    """Run the TTS handler with a fake client and return the voice ID it sends."""
    captured = {}

    class _FakeTextToSpeech:
        def convert(self, **kwargs):
            captured.update(kwargs)
            return iter([b"audio"])

    class _FakeClient:
        def __init__(self, api_key):
            self.text_to_speech = _FakeTextToSpeech()

    run_prompt = SimpleNamespace(
        model="elevenlabs/eleven_multilingual_v2",
        run_prompt_config=config,
        _get_input_text_from_messages=lambda: "hello",
        _format_audio_output=lambda audio, start, text: audio,
    )
    with patch(
        "tfc.utils.lazy_extras.load_extra",
        return_value=SimpleNamespace(ElevenLabs=_FakeClient),
    ):
        elevenlabs_speech_response(run_prompt, time.time(), api_key="test-key")
    return captured["voice_id"]


def test_custom_voice_id_is_sent_as_is():
    assert len(CUSTOM_VOICE_ID) == 20
    assert CUSTOM_VOICE_ID not in VOICE_ID_MAP.values()
    config = {"voice": "My Narrator", "voice_id": CUSTOM_VOICE_ID}
    assert _resolved_voice_id(config) == CUSTOM_VOICE_ID


def test_raw_voice_id_without_a_name_is_sent_as_is():
    assert _resolved_voice_id({"voice_id": CUSTOM_VOICE_ID}) == CUSTOM_VOICE_ID


def test_built_in_voice_name_still_maps_to_its_id():
    assert _resolved_voice_id({"voice": "Rachel"}) == VOICE_ID_MAP["Rachel"]


def test_voice_name_passed_as_voice_id_still_maps():
    assert _resolved_voice_id({"voice_id": "rachel"}) == VOICE_ID_MAP["Rachel"]


def test_unknown_short_value_falls_back_to_a_built_in_voice():
    assert _resolved_voice_id({"voice_id": "nope"}) in VOICE_ID_MAP.values()


@pytest.mark.parametrize(
    "value",
    [
        "My Narrator Voice v2",  # space
        "my-narrator-voice-v2",  # hyphen
        "my_narrator_voice_v2",  # underscore
        "my.narrator.voice.v2",  # dot
    ],
)
def test_twenty_char_name_with_punctuation_falls_back(value):
    assert len(value) == 20
    assert _resolved_voice_id({"voice_id": value}) in VOICE_ID_MAP.values()
