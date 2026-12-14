"""ElevenLabs voice resolution around the Default voice retirement.

ElevenLabs retires its Default voices on 2026-12-31 (accounts created after
March 2026 already can't use them). These tests drive
``elevenlabs_speech_response`` with a fake SDK client and check which voice ID
reaches ``text_to_speech.convert``.
"""

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from agentic_eval.core_evals.run_prompt.other_services import elevenlabs_response
from agentic_eval.core_evals.run_prompt.other_services.elevenlabs_response import (
    VOICE_ID_MAP,
    elevenlabs_speech_response,
)

pytestmark = pytest.mark.unit

# Retired Default voices and the replacements ElevenLabs lists for them:
# https://elevenlabs.io/docs/help-center/product/voices/my-voices/what-are-default-voices
RETIRED_TO_REPLACEMENT = {
    # name: (retired ID, replacement name, replacement ID)
    "Roger": ("CwhRBWXzGAHq8TQ4Fs17", "Darian", "gOupLcAkjEnguROwi4oS"),
    "Sarah": ("EXAVITQu4vr4xnSDxMaL", "Talia", "OZ0L6eISlOejga3XjDFt"),
    "Laura": ("FGY2WhTYpPnrIDTdsKH5", "Elara", "WQP7cQUF5aAS6Axh5yaa"),
    "Charlie": ("IKne3meq5aSn9XLyUdCD", "Baxter", "jSuBIjxMKhqIfb0wCK1F"),
    "George": ("JBFqnCBsd6RMkjVDRZzb", "Eldrin", "6WwXjDDEMyNmFG95zycZ"),
    "Callum": ("N2lVS1w4EtoT3dr4eOWO", "Callum", "fs2OqxduwXgp9foh2xjK"),
    "River": ("SAz9YHcvj6GT2YYXdXww", "Elowen", "dvbL7qkNGZY1IqPGZAjM"),
    "Harry": ("SOYHLrjzK2X1ezoPC6cr", "Kaelen", "10NkTYmU7tSz3Kkl3Lex"),
    "Liam": ("TX3LPaxmHKxFdv7VOQHJ", "Lawrence", "ktkP7Nsj67dw2zcplQYt"),
    "Alice": ("Xb7hH8MSUJpSbSDYk0k2", "Alicia", "BFd5oBc2DDna33pSi4Gf"),
    "Matilda": ("XrExE9yKIg1WjnnlVkGX", "Maisie", "QtY3JBOUKEB5xzrRfOKc"),
    "Will": ("bIHbv24MWmeRgasZH58o", "Warren", "7QN34D2r3hCNwbOYIeK0"),
    "Jessica": ("cgSgspJ2msm6clMCkdW9", "Jade", "g7LVvkPWALzPxOQbF6OE"),
    "Eric": ("cjVigY5qzO86Huf0OWal", "Eddie", "l7kNoIfnJKPg7779LI2t"),
    "Chris": ("iP95p4xoKVk53GoZ742B", "Caleb", "AaOhDHYJ1XLZk74lXhdE"),
    "Brian": ("nPczCjzI2devNBz1zQrb", "Sawyer", "8dEUmyPMdDdK91vboYih"),
    "Daniel": ("onwK4e9ZLuTAKqWW03F9", "Finley", "fnYMz3F5gMEDGMWcH1ex"),
    "Lily": ("pFZP5JQG7iQjIQuC4Bku", "Florence", "22N9cF8z0o7y23njdyaY"),
    "Bill": ("pqHfZKP75CvOlQylNhV4", "Wyatt", "FrS6cKLB1wg4WYgPa9GW"),
}
RETIRED_IDS = {retired_id for retired_id, _, _ in RETIRED_TO_REPLACEMENT.values()}
ELEVENLABS_TTS_MODELS = [
    m
    for m in AVAILABLE_MODELS
    if isinstance(m, dict)
    and m.get("providers") == "elevenlabs"
    and m.get("mode") == "tts"
]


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


@pytest.mark.parametrize("name", sorted(RETIRED_TO_REPLACEMENT))
def test_retired_voice_name_resolves_to_its_replacement(name):
    _, _, replacement_id = RETIRED_TO_REPLACEMENT[name]
    assert _resolved_voice_id({"voice": name}) == replacement_id


@pytest.mark.parametrize("name", sorted(RETIRED_TO_REPLACEMENT))
def test_retired_voice_id_resolves_to_its_replacement(name):
    retired_id, _, replacement_id = RETIRED_TO_REPLACEMENT[name]
    assert _resolved_voice_id({"voice_id": retired_id}) == replacement_id


@pytest.mark.parametrize("name", sorted(RETIRED_TO_REPLACEMENT))
def test_retired_voice_id_in_voice_field_resolves_to_its_replacement(name):
    retired_id, _, replacement_id = RETIRED_TO_REPLACEMENT[name]
    assert _resolved_voice_id({"voice": retired_id}) == replacement_id


@pytest.mark.parametrize(
    "replacement_name, replacement_id",
    sorted({(new, new_id) for _, new, new_id in RETIRED_TO_REPLACEMENT.values()}),
)
def test_replacement_voice_name_resolves(replacement_name, replacement_id):
    assert _resolved_voice_id({"voice": replacement_name}) == replacement_id


def test_fallback_voice_is_not_retired():
    assert _resolved_voice_id({}) not in RETIRED_IDS


def test_voice_map_never_points_at_a_retired_voice():
    still_retired = {
        name: vid for name, vid in VOICE_ID_MAP.items() if vid in RETIRED_IDS
    }
    assert still_retired == {}


def test_unrelated_voice_id_is_passed_through_unchanged():
    custom_id = "customVoiceIdFromLibrary1"
    assert _resolved_voice_id({"voice_id": custom_id}) == custom_id


CUSTOM_VOICE_NAMES = sorted(
    {new for _, new, _ in RETIRED_TO_REPLACEMENT.values()} | {"Alice", "eddie"}
)


@pytest.mark.parametrize(
    "custom_id", ["myCustomVoiceId00001", "customVoiceIdFromLibrary1"]
)
@pytest.mark.parametrize("name", CUSTOM_VOICE_NAMES)
def test_custom_voice_named_like_a_stock_voice_keeps_its_id(name, custom_id):
    # The frontend and experiment runner send the custom voice's display name
    # in `voice` and its provider ID in `voice_id`.
    assert _resolved_voice_id({"voice": name, "voice_id": custom_id}) == custom_id


@pytest.mark.parametrize("name", sorted(RETIRED_TO_REPLACEMENT))
def test_retired_voice_id_with_display_name_resolves_to_its_replacement(name):
    retired_id, _, replacement_id = RETIRED_TO_REPLACEMENT[name]
    assert _resolved_voice_id({"voice": name, "voice_id": retired_id}) == replacement_id


@pytest.mark.parametrize("model", ELEVENLABS_TTS_MODELS, ids=lambda m: m["model_name"])
def test_model_voice_list_offers_no_retired_voices(model):
    offered = set(model["supported_voices"])
    retired_names = set(RETIRED_TO_REPLACEMENT) - {"Callum"}  # Callum keeps its name
    assert offered & retired_names == set()
    # Every offered voice must resolve to a real ID, not the fallback.
    assert all(name in elevenlabs_response.VOICE_ID_MAP for name in offered)


def test_every_elevenlabs_tts_model_was_checked():
    assert {m["model_name"] for m in ELEVENLABS_TTS_MODELS} >= {
        "eleven_v3",
        "eleven_multilingual_v2",
        "eleven_flash_v2_5",
        "eleven_turbo_v2_5",
    }
