"""Saved tool call summaries reach the model on follow-up turns."""

import asyncio
import json
import uuid
from types import SimpleNamespace

from ee.falcon_ai.context_manager import ContextManager


def _tool_message(summary="List with 3 items", full="x" * 500):
    return {
        "role": "assistant",
        "content": "Done.",
        "tool_calls": [
            {
                "call_id": "call_1",
                "tool_name": "list_datasets",
                "status": "completed",
                "result_summary": summary,
                "result_full": full,
                "step": 1,
            }
        ],
    }


def _filler(count):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i}"}
        for i in range(count)
    ]


class _FakeLLM:
    def __init__(self):
        self.inputs = []

    async def generate_summary(self, prompt, text):
        self.inputs.append(text)
        return "summary"


class TestToolCallSummaries:
    def test_recent_prompt_carries_summary(self):
        history = [{"role": "user", "content": "List datasets"}, _tool_message()]

        messages = ContextManager().prepare_messages(
            "You are Falcon.", history, "How many datasets?"
        )

        text = json.dumps(messages)
        assert "list_datasets" in text
        assert "List with 3 items" in text

    def test_light_compaction_keeps_summary(self):
        history = [_tool_message()] + _filler(ContextManager.KEEP_RECENT_MESSAGES)

        compacted = ContextManager().light_compact(history)

        assert "List with 3 items" in compacted[0]["content"]
        assert "list_datasets" in compacted[0]["content"]

    def test_summarizer_input_carries_summary(self):
        manager = ContextManager()
        history = [_tool_message()] + _filler(20)
        assert len(history) == 21
        llm = _FakeLLM()
        conversation = SimpleNamespace(
            id=uuid.uuid4(), context_summary="", total_tokens=0
        )

        asyncio.run(
            manager.compact_if_needed(conversation, history, llm, pending_updates={})
        )

        assert len(llm.inputs) == 1
        assert "list_datasets: List with 3 items" in llm.inputs[0]

    def test_summary_is_bounded_and_full_result_is_not_used(self):
        long_summary = "word  " * 200
        call = _tool_message(summary=long_summary, full="SECRET-FULL-RESULT")

        line = ContextManager.format_tool_summary(call["tool_calls"][0])
        empty = ContextManager.format_tool_summary(
            _tool_message(summary="", full="SECRET-FULL-RESULT")["tool_calls"][0]
        )

        assert len(line) <= ContextManager.MAX_TOOL_SUMMARY_CHARS + 3
        assert "  " not in line
        assert empty == ""


def test_arguments_nested_too_deeply_end_no_turn():
    from ee.falcon_ai.context_manager import _call_arguments

    deep = '{"rows": ' + "[" * 100_000 + "]" * 100_000 + "}"
    assert _call_arguments({"function": {"arguments": deep}}) == {}
    assert _call_arguments({"function": {"arguments": '{"exact": true}'}}) == {
        "exact": True
    }


def test_a_call_nested_too_deeply_is_sent_to_the_model_without_arguments():
    from ee.falcon_ai.llm_client import FalconLLMClient

    deep = '{"rows": ' + "[" * 100_000 + "]" * 100_000 + "}"
    call = {"id": "call_1", "function": {"name": "tally_rows", "arguments": deep}}
    _, sent = FalconLLMClient()._convert_messages_to_anthropic(
        [
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_1", "content": "Invalid arguments"},
        ]
    )
    assert sent[0]["content"][0]["input"] == {}
