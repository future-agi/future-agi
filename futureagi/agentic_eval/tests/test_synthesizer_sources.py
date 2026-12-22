"""Unit tests for standalone test-data synthesis generation sources."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agentic_eval.synthesizer.sources import (
    PROMPTS_DIR,
    SynthConversationalMultiturn,
    SynthesizedRow,
    SynthFromContexts,
    SynthFromDocs,
    SynthFromGoldens,
    SynthFromScratch,
    SynthesisSourceError,
    chunk_text,
    get_synthesis_source,
    list_synthesis_sources,
)


class _RecordingLLMClient:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
    ) -> str:
        self.calls.append(
            {
                "prompt": prompt,
                "system_prompt": system_prompt,
                "temperature": temperature,
            }
        )
        return self._responses[len(self.calls) - 1]


def test_registry_and_prompt_templates_exist():
    assert list_synthesis_sources() == [
        "conversational_multiturn",
        "from_contexts",
        "from_docs",
        "from_goldens",
        "from_scratch",
    ]
    for filename in (
        "from_docs.txt",
        "from_contexts.txt",
        "from_scratch.txt",
        "from_goldens.txt",
        "conversational.txt",
    ):
        assert (PROMPTS_DIR / filename).is_file()

    assert isinstance(get_synthesis_source("from_scratch"), SynthFromScratch)
    with pytest.raises(SynthesisSourceError, match="Unknown synthesis source"):
        get_synthesis_source("nonexistent")


def test_synth_from_docs_chunks_kb_and_injects_persona_and_language():
    payload = json.dumps([{"input": "What is the SLA?", "expected": "99.9% uptime."}])
    client = _RecordingLLMClient([payload, payload])
    source = SynthFromDocs(llm_client=client)

    rows = source.generate(
        {
            "kb_id": "kb-42",
            "kb_loader": lambda kb_id: [
                {"id": kb_id, "content": "Section one text. " * 6}
            ],
            "chunk_size": 40,
            "persona": "skeptical enterprise buyer",
            "language": "es",
        },
        count=2,
    )

    assert len(rows) == 2
    assert all(isinstance(r, SynthesizedRow) for r in rows)
    assert rows[0].metadata["generator"] == "from_docs"
    assert rows[0].metadata["document_id"] == "kb-42"
    assert rows[0].metadata["language"] == "es"
    assert rows[0].metadata["persona"] == "skeptical enterprise buyer"
    assert len(rows[0].context) == 1
    assert "skeptical enterprise buyer" in client.calls[0]["system_prompt"]
    assert "'es'" in client.calls[0]["system_prompt"]


def test_synth_from_contexts_generates_grounded_rows():
    client = _RecordingLLMClient(
        [
            json.dumps([{"input": "Q1", "expected": "A1"}]),
            json.dumps([{"input": "Q2", "expected": "A2"}]),
        ]
    )
    rows = SynthFromContexts(llm_client=client).generate(
        {"contexts": ["Context alpha", "Context beta"], "language": "fr"},
        count=2,
    )

    assert [(r.input, r.expected, r.context) for r in rows] == [
        ("Q1", "A1", ["Context alpha"]),
        ("Q2", "A2", ["Context beta"]),
    ]
    assert rows[0].metadata["generator"] == "from_contexts"
    assert "'fr'" in client.calls[0]["system_prompt"]


def test_synth_from_scratch_generates_from_topic():
    client = _RecordingLLMClient(
        [
            "```json\n"
            + json.dumps(
                [
                    {"input": "Explain rate limits.", "expected": "Use token bucket."},
                    {"input": "Explain retries.", "expected": "Use jittered backoff."},
                ]
            )
            + "\n```"
        ]
    )
    rows = SynthFromScratch(llm_client=client).generate(
        {"topic": "API reliability", "persona": "new developer", "temperature": 0.2},
        count=2,
    )

    assert len(rows) == 2
    assert rows[0].metadata["topic"] == "API reliability"
    assert client.calls[0]["temperature"] == 0.2
    assert "new developer" in client.calls[0]["system_prompt"]


def test_synth_from_goldens_evolves_rows_preserving_context():
    client = _RecordingLLMClient(
        [json.dumps([{"input": "Harder Q?", "expected": "Detailed A."}])]
    )
    golden = SynthesizedRow(
        input="Simple Q?",
        expected="Short A.",
        context=["Original fact"],
    )
    rows = SynthFromGoldens(llm_client=client).generate(
        {"goldens": [golden], "evolution": "multi_context"},
        count=1,
    )

    assert len(rows) == 1
    assert rows[0].input == "Harder Q?"
    assert rows[0].context == ["Original fact"]
    assert rows[0].metadata["evolution"] == "multi_context"


def test_synth_conversational_multiturn_preserves_turns_and_persona():
    dialogue = {
        "turns": [
            {"role": "user", "content": "My order arrived damaged."},
            {"role": "assistant", "content": "I can arrange a replacement right away."},
            {"role": "user", "content": "How fast will it ship?"},
            {"role": "assistant", "content": "Next business day at no cost."},
        ],
        "expected": "Replacement arranged with next-day shipping.",
    }
    client = _RecordingLLMClient([json.dumps(dialogue)])
    rows = SynthConversationalMultiturn(llm_client=client).generate(
        {
            "topic": "order replacement",
            "persona": "frustrated customer",
            "language": "de",
            "turns": 4,
        },
        count=1,
    )

    assert len(rows) == 1
    assert rows[0].metadata["turn_count"] == 4
    assert rows[0].metadata["persona"] == "frustrated customer"
    assert rows[0].expected == "Replacement arranged with next-day shipping."
    assert "user: My order arrived damaged." in rows[0].input
    assert "frustrated customer" in client.calls[0]["system_prompt"]


def test_validation_and_malformed_json_errors():
    bad_client = _RecordingLLMClient(["not-valid-json"])
    with pytest.raises(SynthesisSourceError, match="invalid JSON"):
        SynthFromScratch(llm_client=bad_client).generate({"topic": "billing"}, count=1)

    with pytest.raises(SynthesisSourceError, match="positive integer"):
        SynthFromScratch(llm_client=bad_client).generate({"topic": "billing"}, count=0)

    with pytest.raises(SynthesisSourceError, match="llm_client"):
        SynthFromScratch().generate({"topic": "billing"}, count=1)

    with pytest.raises(SynthesisSourceError, match="chunk_size"):
        chunk_text("hello", chunk_size=0)
