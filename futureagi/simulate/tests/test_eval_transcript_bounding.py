"""Unit tests for bounding native evaluation transcripts to what a judge reads."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator import (
    evaluator as judge,
)
from simulate.models import CallExecution
from simulate.services.test_executor import TestExecutor, _bound_eval_transcript
from simulate.temporal.activities.xl import (
    MAX_EVAL_TRANSCRIPT_CHARS,
    _build_transcript_data,
)

MARKER = "transcript truncated to fit evaluation budget"


def _chat_call(turns: list[tuple[str, str]], **call_metadata: str) -> SimpleNamespace:
    messages = [SimpleNamespace(role=role, messages=[text]) for role, text in turns]

    class _QuerySet:
        def order_by(self, *_args):
            return self

        def exists(self):
            return True

        def __iter__(self):
            return iter(messages)

    return SimpleNamespace(
        id="call-1",
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        recording_url="",
        stereo_recording_url="",
        chat_messages=_QuerySet(),
        call_metadata=call_metadata,
        test_execution_id=None,
        provider_call_data={},
    )


def _transcripts(call_execution: SimpleNamespace) -> list[dict[str, str]]:
    """The transcripts of both evaluation paths, which must agree."""
    executor = TestExecutor.__new__(TestExecutor)
    both = [
        _build_transcript_data(call_execution),
        executor._get_call_transcript_data(call_execution),
    ]
    for key in ("transcript", "user_chat_transcript", "assistant_chat_transcript"):
        assert both[0][key] == both[1][key]
    return both


@pytest.mark.unit
class TestBoundEvalTranscript:
    def test_limit_is_the_judges_own_limit(self) -> None:
        assert MAX_EVAL_TRANSCRIPT_CHARS == judge._MAX_CONTEXT_CHARS

    @pytest.mark.parametrize("length", [31, 90_000, MAX_EVAL_TRANSCRIPT_CHARS])
    def test_transcript_the_judge_can_read_is_returned_unchanged(self, length) -> None:
        text = "x" * length
        assert _bound_eval_transcript(text) == text

    def test_longer_transcript_keeps_opening_and_ending_and_says_so(self) -> None:
        raw = "OPENING_CONTEXT " + "m" * MAX_EVAL_TRANSCRIPT_CHARS + " ENDING_OUTCOME"

        bounded = _bound_eval_transcript(raw)

        assert len(bounded) == MAX_EVAL_TRANSCRIPT_CHARS
        assert bounded.startswith("OPENING_CONTEXT ")
        assert bounded.endswith(" ENDING_OUTCOME")
        assert MARKER in bounded

    def test_long_agent_prompt_and_chat_reach_the_judge_whole(self) -> None:
        agent_prompt = "RULE_FIRST " + "r" * 30_000 + " RULE_LAST"
        turns = [
            ("user" if i % 2 else "assistant", f"TURN_{i}: " + "x" * 2_000)
            for i in range(40)
        ]

        for data in _transcripts(_chat_call(turns, agent_description=agent_prompt)):
            assert agent_prompt in data["transcript"]
            assert all(text in data["transcript"] for _role, text in turns)
            assert all(MARKER not in str(value) for value in data.values())

    def test_chat_over_the_limit_is_bounded_on_both_paths(self) -> None:
        turns = [("user", f"TURN_{i}: " + "x" * 2_000) for i in range(120)]

        for data in _transcripts(_chat_call(turns)):
            for key in ("transcript", "user_chat_transcript"):
                assert len(data[key]) <= MAX_EVAL_TRANSCRIPT_CHARS
                assert "TURN_0:" in data[key]
                assert "TURN_119:" in data[key]
                assert "TURN_60:" not in data[key]
                assert MARKER in data[key]
