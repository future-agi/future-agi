"""Tests for assert_recording_slot_available error accuracy."""

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from simulate.temporal.activities.xl import assert_recording_slot_available


def test_missing_per_channel_track_with_stereo_available_does_not_contradict_itself():
    transcript_data = {
        "voice_recording": "https://cdn.example.test/combined.wav",
        "stereo_recording": "https://cdn.example.test/stereo.wav",
        "assistant_recording": "",
        "customer_recording": "",
    }
    with pytest.raises(EvalConfigError) as exc_info:
        assert_recording_slot_available(
            "output",
            "call.assistant_recording",
            "",
            transcript_data,
        )
    message = str(exc_info.value)
    assert "Available recordings: stereo_recording, voice_recording." in message
    assert "no stereo" not in message.lower()
    assert "combined-only" not in message.lower()


def test_missing_stereo_on_combined_only_call_reports_combined_recording():
    transcript_data = {
        "voice_recording": "https://cdn.example.test/combined.wav",
        "stereo_recording": "",
    }
    with pytest.raises(EvalConfigError) as exc_info:
        assert_recording_slot_available(
            "input_audio",
            "call.stereo_recording",
            "",
            transcript_data,
        )
    message = str(exc_info.value)
    assert "this call only has a combined recording" in message
    assert "Available recordings: voice_recording." in message


def test_missing_recording_when_call_has_no_recordings():
    with pytest.raises(EvalConfigError) as exc_info:
        assert_recording_slot_available(
            "input_audio",
            "call.voice_recording",
            "",
            {},
        )
    message = str(exc_info.value)
    assert "this call has no recordings" in message
    assert "Available recordings" not in message


def test_present_recording_does_not_raise():
    assert_recording_slot_available(
        "input_audio",
        "call.voice_recording",
        "https://cdn.example.test/combined.wav",
        {"voice_recording": "https://cdn.example.test/combined.wav"},
    )
