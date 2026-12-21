"""Unit tests for voice eval transcript fallback when CallTranscript rows are absent."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.models.test_execution import CallExecution
from simulate.temporal.activities.xl import _build_transcript_data


def _make_voice_call(provider_call_data, call_metadata=None, has_rows=False):
    qs = MagicMock()
    qs.exists.return_value = has_rows
    qs.order_by.return_value = qs
    qs.__iter__.return_value = iter([])

    transcripts_manager = MagicMock()
    transcripts_manager.all.return_value = qs

    return SimpleNamespace(
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        transcripts=transcripts_manager,
        call_metadata=call_metadata or {},
        provider_call_data=provider_call_data,
        test_execution_id=None,
        recording_url="",
        stereo_recording_url="",
    )


def test_vapi_artifact_messages_populate_transcript_when_rows_missing():
    call = _make_voice_call(
        provider_call_data={
            "vapi": {
                "artifact": {
                    "messages": [
                        {"role": "system", "message": "Internal prompt"},
                        {"role": "bot", "message": "Hello, how can I help?"},
                        {"role": "user", "message": "I need my order status."},
                    ]
                }
            }
        }
    )
    with patch(
        "simulate.temporal.activities.xl.with_speakers", side_effect=lambda q: q
    ):
        data = _build_transcript_data(call)

    assert "Hello, how can I help?" in data["transcript"]
    assert "I need my order status." in data["transcript"]
    assert "Internal prompt" not in data["transcript"]


def test_retell_transcript_with_tool_calls_populates_when_rows_missing():
    call = _make_voice_call(
        provider_call_data={
            "retell": {
                "transcript_with_tool_calls": [
                    {"role": "agent", "content": "Welcome to support."},
                    {"role": "tool_call_invocation", "content": "lookup()"},
                    {"role": "user", "content": "Reset my password please."},
                ]
            }
        }
    )
    with patch(
        "simulate.temporal.activities.xl.with_speakers", side_effect=lambda q: q
    ):
        data = _build_transcript_data(call)

    assert "Welcome to support." in data["transcript"]
    assert "Reset my password please." in data["transcript"]
    assert "lookup()" not in data["transcript"]


def test_bland_concatenated_transcript_string_fallback():
    call = _make_voice_call(
        provider_call_data={
            "bland": {
                "concatenated_transcript": "assistant: Hi there\nuser: Checking my balance"
            }
        }
    )
    with patch(
        "simulate.temporal.activities.xl.with_speakers", side_effect=lambda q: q
    ):
        data = _build_transcript_data(call)

    assert "Checking my balance" in data["transcript"]


def test_empty_provider_call_data_keeps_transcript_empty():
    call = _make_voice_call(provider_call_data={})
    with patch(
        "simulate.temporal.activities.xl.with_speakers", side_effect=lambda q: q
    ):
        data = _build_transcript_data(call)

    assert data["transcript"] == ""
