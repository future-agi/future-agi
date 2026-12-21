"""Unit tests for bounding native evaluation transcripts to the eval budget."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from simulate.models import CallExecution
from simulate.services.harness_call_context import MAX_TRANSCRIPT_CHARS
from simulate.services.test_executor import TestExecutor, _bound_eval_transcript


@pytest.mark.unit
class TestBoundEvalTranscript:
    def test_short_transcript_is_returned_unchanged(self) -> None:
        text = "user: hello\nassistant: hi there"
        assert _bound_eval_transcript(text) == text

    def test_long_transcript_is_bounded_and_preserves_opening_and_ending(self) -> None:
        opening = "OPENING_CONTEXT " + ("a" * 30_000)
        middle = "MIDDLE_NOISE " + ("m" * 30_000)
        ending = ("z" * 30_000) + " ENDING_OUTCOME"
        raw = f"{opening}\n{middle}\n{ending}"
        assert len(raw) > MAX_TRANSCRIPT_CHARS

        bounded = _bound_eval_transcript(raw)

        assert len(bounded) <= MAX_TRANSCRIPT_CHARS
        assert bounded.startswith("OPENING_CONTEXT ")
        assert bounded.endswith(" ENDING_OUTCOME")
        assert "transcript truncated to fit evaluation budget" in bounded

    def test_get_call_transcript_data_bounds_long_text_transcript(self) -> None:
        long_turn = "x" * 2_000
        messages = [
            SimpleNamespace(role="user", messages=[f"TURN_{i}: {long_turn}"])
            for i in range(40)
        ]

        class _QuerySet:
            def all(self):
                return self

            def order_by(self, *_args):
                return self

            def exists(self):
                return True

            def __iter__(self):
                return iter(messages)

        call_execution = SimpleNamespace(
            id="call-1",
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            recording_url="",
            stereo_recording_url="",
            chat_messages=_QuerySet(),
            call_metadata={},
            test_execution_id=None,
            provider_call_data={},
        )

        executor = TestExecutor.__new__(TestExecutor)
        data = executor._get_call_transcript_data(call_execution)

        assert len(data["transcript"]) <= MAX_TRANSCRIPT_CHARS
        assert len(data["user_chat_transcript"]) <= MAX_TRANSCRIPT_CHARS
        assert "TURN_0:" in data["transcript"]
        assert "TURN_39:" in data["transcript"]
