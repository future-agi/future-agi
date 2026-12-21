"""Unit tests for Vapi end-reason precedence and trailing transcript recovery."""

from unittest.mock import patch

import pytest

from ee.voice.services.vapi_service import VapiService
from ee.voice.temporal.activities.voice_xl import _should_override_ended_reason


@pytest.fixture
def vapi_service():
    with patch.dict(
        "os.environ",
        {"VAPI_API_KEY": "test-key", "VAPI_API_BASE_URL": "https://api.vapi.ai"},
    ):
        return VapiService(api_key="test-key")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("existing", "client_reason", "expected"),
    [
        ("assistant-ended-call", "exceeded-max-duration", True),
        ("customer-ended-call", "exceeded-max-duration", True),
        ("assistant-ended-call", "silence-timed-out", True),
        (None, "assistant-ended-call", True),
        ("", "exceeded-max-duration", True),
        ("assistant-ended-call", "customer-ended-call", False),
        ("exceeded-max-duration", "assistant-ended-call", False),
        ("exceeded-max-duration", "silence-timed-out", False),
        ("assistant-ended-call", None, False),
        ("assistant-ended-call", "", False),
    ],
)
def test_should_override_ended_reason(existing, client_reason, expected):
    assert _should_override_ended_reason(existing, client_reason) is expected


@pytest.mark.unit
def test_get_call_transcript_recovers_missing_trailing_turn_from_artifact_transcript(
    vapi_service,
):
    call_data = {
        "id": "call-max-dur",
        "endedReason": "exceeded-max-duration",
        "artifact": {
            "messages": [
                {
                    "role": "system",
                    "message": "System prompt",
                    "time": 0,
                    "endTime": 0,
                    "secondsFromStart": 0,
                },
                {
                    "role": "bot",
                    "message": "Hello, how can I help?",
                    "time": 1000,
                    "endTime": 2500,
                    "secondsFromStart": 1.0,
                },
                {
                    "role": "user",
                    "message": "I need my order status.",
                    "time": 3000,
                    "endTime": 4500,
                    "secondsFromStart": 3.0,
                },
            ],
            "transcript": (
                "AI: Hello, how can I help?\n"
                "User: I need my order status.\n"
                "AI: Let me look that up for you right now."
            ),
        },
    }

    result = vapi_service.get_call_transcript(call_data)
    turns = result["transcripts"]

    assert [t["speaker_role"] for t in turns] == ["system", "bot", "user", "bot"]
    assert turns[-1]["content"] == "Let me look that up for you right now."
    assert turns[-1]["start_time_ms"] == 4500
    assert turns[-1]["end_time_ms"] == 4500


@pytest.mark.unit
def test_get_call_transcript_completes_truncated_final_turn(vapi_service):
    call_data = {
        "id": "call-truncated",
        "artifact": {
            "messages": [
                {
                    "role": "bot",
                    "message": "Sure, your confirmation number is",
                    "time": 1000,
                    "endTime": 2000,
                    "secondsFromStart": 1.0,
                }
            ],
            "transcript": "AI: Sure, your confirmation number is ABC-123.",
        },
    }

    result = vapi_service.get_call_transcript(call_data)
    turns = result["transcripts"]

    assert len(turns) == 1
    assert turns[0]["content"] == "Sure, your confirmation number is ABC-123."


@pytest.mark.unit
def test_get_call_transcript_does_not_duplicate_matching_messages(vapi_service):
    call_data = {
        "id": "call-complete",
        "artifact": {
            "messages": [
                {
                    "role": "bot",
                    "message": "Hello!",
                    "time": 1000,
                    "endTime": 1500,
                    "secondsFromStart": 1.0,
                },
                {
                    "role": "user",
                    "message": "Goodbye.",
                    "time": 2000,
                    "endTime": 2500,
                    "secondsFromStart": 2.0,
                },
            ],
            "transcript": "AI: Hello!\nUser: Goodbye.",
        },
    }

    result = vapi_service.get_call_transcript(call_data)
    assert len(result["transcripts"]) == 2
