"""Compaction must not drop newly aged-out messages from the summary input."""

import asyncio
from types import SimpleNamespace

from ee.falcon_ai.context_manager import ContextManager

DECISION = "The final choice is Cedar"


def _history():
    messages = []
    for i in range(1, 26):
        role = "user" if i % 2 else "assistant"
        if i <= 16:
            content = f"filler {i} " + "x" * 2100
        elif i == 17:
            content = DECISION
        else:
            content = f"later message {i}"
        messages.append({"role": role, "content": content})
    messages[-1] = {"role": "user", "content": "What was the final choice?"}
    return messages


class _StubClient:
    def __init__(self):
        self.inputs = []

    async def generate_summary(self, system_prompt, conversation_text):
        # Mirrors the real client, which keeps only the first 30000 chars.
        sent = conversation_text[:30000]
        self.inputs.append(sent)
        return "Decision recorded: Cedar" if DECISION in sent else "No decision."


def test_aged_out_decision_is_in_summary_input_with_prior_summary():
    manager = ContextManager()
    conversation = SimpleNamespace(
        id="c1", context_summary="Earlier summary. " * 2000, total_tokens=0
    )

    text = manager._build_compaction_text(conversation, _history()[:17])

    assert len(text) <= 30000
    assert DECISION in text
    assert text.startswith("Previous summary:")
    # The newest message sits last, after the older ones that still fit.
    assert text.rstrip().endswith(DECISION)


def test_compaction_carries_decision_into_persisted_summary():
    manager = ContextManager()
    conversation = SimpleNamespace(
        id="c1", context_summary="Earlier summary.", total_tokens=0
    )
    client = _StubClient()
    pending = {}

    _, recent = asyncio.run(
        manager.compact_if_needed(
            conversation, _history(), client, pending_updates=pending
        )
    )

    assert DECISION in client.inputs[0]
    assert pending["context_summary"] == "Decision recorded: Cedar"
    assert len(recent) == manager.KEEP_RECENT_MESSAGES


def test_compaction_keeps_uncompacted_history_when_summary_is_empty():
    class _EmptySummaryClient:
        async def generate_summary(self, system_prompt, conversation_text):
            return ""

    manager = ContextManager()
    history = _history()
    conversation = SimpleNamespace(
        id="c1", context_summary="Earlier summary.", total_tokens=999
    )
    pending = {}

    _, returned = asyncio.run(
        manager.compact_if_needed(
            conversation, history, _EmptySummaryClient(), pending_updates=pending
        )
    )

    assert returned == history
    assert conversation.context_summary == "Earlier summary."
    assert pending == {}
