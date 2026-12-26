"""Unit tests for Vapi end-reason precedence and trailing transcript recovery."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.testing import ActivityEnvironment

from ee.voice.services.vapi_service import VapiService
from ee.voice.temporal.activities import voice_xl
from ee.voice.temporal.activities.voice_xl import (
    _apply_client_ended_reason,
    _should_override_ended_reason,
    fetch_verified_client_call_data,
)
from simulate.temporal.types.activities import FetchClientCallInput
from simulate.utils.ended_reason import ENDED_REASON_SOURCE_KEY, EndedReasonSource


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


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_initiated_call", "initial_reason", "expected_reason", "expect_override"),
    [
        (True, "assistant-ended-call", "exceeded-max-duration", True),
        (False, "assistant-ended-call", "exceeded-max-duration", True),
        (True, None, "exceeded-max-duration", True),
        (False, None, None, False),
    ],
)
async def test_fetch_verified_client_call_data_applies_ended_reason_precedence(
    read_initiated_call,
    initial_reason,
    expected_reason,
    expect_override,
):
    """Trusted-path (trust_result=True) Vapi enrichment applies the same end-reason
    precedence and records EndedReasonSource.PROVIDER via set_ended_reason."""
    call_id = "00000000-0000-0000-0000-000000000123"
    primary_call_id = "vapi-primary-1"
    discovered_call_id = "vapi-customer-2"
    target_call_id = primary_call_id if read_initiated_call else discovered_call_id

    locked_call = SimpleNamespace(
        id=call_id,
        status="completed",
        ended_reason=initial_reason,
        call_metadata={},
        customer_call_id=None,
        customer_cost_breakdown=None,
        customer_latency_metrics=None,
        provider_call_data={
            "vapi": {
                "id": primary_call_id,
                "startedAt": "2026-01-01T00:00:00Z",
            }
        },
        analysis_data=None,
        call_summary=None,
        recording_url=None,
        stereo_recording_url=None,
        recording_available=False,
        transcript_available=False,
        customer_log_url=None,
        created_at=None,
        updated_at=None,
        started_at=None,
        ended_at=None,
        duration_seconds=0.0,
        cost_cents=0,
    )

    client_call_data = SimpleNamespace(
        raw_log={"vapi": {"id": target_call_id}},
        performance_metrics={},
        log_url=None,
        analysis_data={},
        summary=None,
        recording_url=None,
        ended_reason="exceeded-max-duration",
        recording_available=False,
        transcript_available=False,
    )

    fake_vapi_service = MagicMock()
    fake_vapi_service.find_client_call.return_value = discovered_call_id
    fake_vapi_service.get_call.return_value = client_call_data
    fake_vapi_service.get_customer_metrics.return_value = SimpleNamespace(
        system_metrics={}, cost_breakdown={}, total_cost=0.0
    )
    fake_vapi_service.get_recording_urls.return_value = {}

    captured_update_fields: list[str] = []

    def fake_persist(_cid, claimed_id, apply_fn):
        locked_call.customer_call_id = claimed_id
        captured_update_fields.extend(apply_fn(locked_call))
        return locked_call

    inp = FetchClientCallInput(
        call_id=call_id,
        client_api_key="client-key",
        client_provider="vapi",
        client_assistant_id="asst-1",
        expected_provider_call_id=primary_call_id,
        read_initiated_call=read_initiated_call,
    )

    with (
        patch.object(voice_xl.activity, "logger", MagicMock()),
        patch.object(voice_xl, "CallExecution") as mock_call_model,
        patch.object(voice_xl, "is_customer_call_id_claimed", return_value=False),
        patch.object(
            voice_xl, "persist_claimed_customer_call", side_effect=fake_persist
        ),
        patch(
            "ee.voice.services.vapi_service.VapiService",
            return_value=fake_vapi_service,
        ),
        patch(
            "simulate.temporal.activities.xl._inject_client_tool_calls",
            new=AsyncMock(),
        ),
    ):
        mock_call_model.DoesNotExist = type("DoesNotExist", (Exception,), {})
        mock_call_model.objects.aget = AsyncMock(return_value=locked_call)
        result = await ActivityEnvironment().run(fetch_verified_client_call_data, inp)

    assert result.success is True
    assert locked_call.ended_reason == expected_reason
    if expect_override:
        assert "ended_reason" in captured_update_fields
        assert "call_metadata" in captured_update_fields
        assert locked_call.call_metadata[ENDED_REASON_SOURCE_KEY].startswith(
            f"{EndedReasonSource.PROVIDER}:"
        )
    else:
        assert "ended_reason" not in captured_update_fields
        assert ENDED_REASON_SOURCE_KEY not in locked_call.call_metadata


@pytest.mark.unit
def test_apply_client_ended_reason_respects_allow_fill_empty():
    call = SimpleNamespace(ended_reason=None, call_metadata={})
    fields: list[str] = []
    assert (
        _apply_client_ended_reason(
            call, "exceeded-max-duration", fields, allow_fill_empty=False
        )
        is False
    )
    assert call.ended_reason is None
    assert fields == []
