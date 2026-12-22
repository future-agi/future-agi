"""Unit tests for the agentic_eval test-data synthesizer subsystem."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from agentic_eval.synthesizer import (
    SYNTHETIC_ROW_SOURCE,
    BaseEvolution,
    BaseSynthesizer,
    CallableLLMClient,
    DatasetIntegrationError,
    PlatformLLMClient,
    StaticLLMClient,
    SynthesisConfig,
    SynthesisGenerationError,
    SynthesisPipeline,
    SynthesisRow,
    SynthesizerRegistry,
    UnknownEvolutionError,
    UnknownSynthesizerError,
    build_dataset_rows,
    insert_synthesized_rows,
)


class _DummySynthesizer(BaseSynthesizer):
    source_type = "from_docs"

    def synthesize(self, config, llm_client=None):
        docs = config.source_config.get("docs", [])
        rows: list[SynthesisRow] = []
        for idx, doc in enumerate(docs):
            text = (
                llm_client.generate(f"Generate question for: {doc}")
                if llm_client is not None
                else f"Question {idx}: {doc}"
            )
            rows.append(
                SynthesisRow(
                    input=text,
                    expected=f"Answer {idx}",
                    context=[doc],
                    metadata={"doc_index": idx},
                )
            )
        return rows


class _PrefixEvolution(BaseEvolution):
    name = "reasoning"

    def evolve(self, row, config, llm_client=None):
        prefix = (
            llm_client.generate(f"Evolve: {row.input}")
            if llm_client is not None
            else f"Reason about: {row.input}"
        )
        return SynthesisRow(
            input=prefix,
            expected=row.expected,
            context=list(row.context),
            metadata={**row.metadata, "evolved_reasoning": True},
        )


class _RecordingWriter:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []

    def insert_rows(self, dataset_id: str, rows: list[dict[str, Any]]) -> int:
        if self.fail:
            raise RuntimeError("db unavailable")
        self.calls.append((dataset_id, rows))
        return len(rows)


@pytest.mark.unit
def test_synthesis_config_validation_and_normalization() -> None:
    cfg = SynthesisConfig(
        source_type="  from_docs ",
        evolutions=[" reasoning ", "multicontext"],
        count=5,
        language=" en ",
        persona="QA engineer",
    )
    assert cfg.source_type == "from_docs"
    assert cfg.evolutions == ["reasoning", "multicontext"]
    assert cfg.language == "en"
    assert cfg.persona == "QA engineer"

    with pytest.raises(ValidationError):
        SynthesisConfig(source_type="   ")

    with pytest.raises(ValidationError):
        SynthesisConfig(source_type="from_docs", count=0)

    with pytest.raises(ValidationError):
        SynthesisConfig(source_type="from_docs", evolutions=[" "])

    with pytest.raises(ValidationError):
        SynthesisConfig(source_type="from_docs", language=" a ")

    with pytest.raises(ValidationError):
        SynthesisConfig(source_type="from_docs", unknown_field="nope")


@pytest.mark.unit
def test_registry_register_lookup_duplicate_and_unknown_errors() -> None:
    registry = SynthesizerRegistry()
    synth = _DummySynthesizer()
    evo = _PrefixEvolution()

    registry.register_synthesizer(synth)
    registry.register_evolution(evo)

    assert registry.get_synthesizer("from_docs") is synth
    assert registry.get_evolution("reasoning") is evo
    assert registry.list_synthesizers() == ["from_docs"]
    assert registry.list_evolutions() == ["reasoning"]

    with pytest.raises(ValueError, match="already registered"):
        registry.register_synthesizer(synth)

    registry.register_synthesizer(synth, replace=True)

    with pytest.raises(UnknownSynthesizerError):
        registry.get_synthesizer("missing_source")

    with pytest.raises(UnknownEvolutionError):
        registry.get_evolution("missing_evolution")


@pytest.mark.unit
def test_pipeline_runs_source_evolutions_deduplication_and_count_cap() -> None:
    registry = SynthesizerRegistry()
    registry.register_synthesizer(_DummySynthesizer())
    registry.register_evolution(_PrefixEvolution())

    # 3 docs where first two collapse to the same evolved input after whitespace/case
    llm = StaticLLMClient(
        [
            "seed-1",
            "seed-2",
            "seed-3",
            "How does caching work?",
            "  how does   caching work? ",
            "How does sharding work?",
        ]
    )
    pipeline = SynthesisPipeline(registry=registry, llm_client=llm)
    cfg = SynthesisConfig(
        source_type="from_docs",
        source_config={"docs": ["doc-a", "doc-b", "doc-c"]},
        evolutions=["reasoning"],
        count=2,
        persona="platform-user",
        language="en",
    )

    result = pipeline.run(cfg)

    assert result.count == 2
    assert result.source_type == "from_docs"
    assert result.evolutions_applied == ["reasoning"]
    assert [r.input for r in result.rows] == [
        "How does caching work?",
        "How does sharding work?",
    ]
    assert all(r.source == SYNTHETIC_ROW_SOURCE for r in result.rows)
    assert result.rows[0].metadata["source_type"] == "from_docs"
    assert result.rows[0].metadata["evolutions"] == ["reasoning"]
    assert result.rows[0].metadata["persona"] == "platform-user"
    assert result.rows[0].metadata["evolved_reasoning"] is True
    assert len(llm.calls) == 6


@pytest.mark.unit
def test_llm_clients_handle_success_and_failures() -> None:
    callable_client = CallableLLMClient(
        lambda prompt, system_prompt=None, temperature=None: f"ok:{prompt}"
    )
    assert callable_client.generate("ping") == "ok:ping"

    def _boom(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("boom")

    failing_client = CallableLLMClient(_boom)
    with pytest.raises(SynthesisGenerationError, match="boom"):
        failing_client.generate("ping")

    static = StaticLLMClient(["one"])
    assert static.generate("first") == "one"
    with pytest.raises(SynthesisGenerationError, match="no remaining responses"):
        static.generate("second")

    captured_init: dict[str, Any] = {}
    captured_call: dict[str, Any] = {}

    class _FakeLLM:
        def __init__(self, *, model_name: str, temperature: float, provider: str = ""):
            captured_init["model_name"] = model_name
            captured_init["temperature"] = temperature
            captured_init["provider"] = provider
            self.provider = provider or "openai"

        def call_llm(self, *, prompt: list[dict[str, str]], provider: str) -> str:
            captured_call["prompt"] = prompt
            captured_call["provider"] = provider
            return f"{len(prompt)}:{captured_init['temperature']}:{provider}"

    platform_client = PlatformLLMClient(
        model="gpt-4o-mini",
        provider="openai",
        temperature=0.2,
        client_factory=lambda **kw: _FakeLLM(**kw),
    )
    assert platform_client.generate("hi", system_prompt="sys") == "2:0.2:openai"
    assert captured_init == {
        "model_name": "gpt-4o-mini",
        "temperature": 0.2,
        "provider": "openai",
    }
    assert captured_call["provider"] == "openai"
    assert captured_call["prompt"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]


@pytest.mark.unit
def test_dataset_integration_builds_and_inserts_synthetic_rows() -> None:
    registry = SynthesizerRegistry()
    registry.register_synthesizer(_DummySynthesizer())
    pipeline = SynthesisPipeline(registry=registry)
    cfg = SynthesisConfig(
        source_type="from_docs",
        source_config={"docs": ["alpha", "beta"]},
        count=2,
    )
    result = pipeline.run(cfg)

    payloads = build_dataset_rows(result, input_column="query")
    assert len(payloads) == 2
    assert payloads[0]["source"] == "synthetic"
    assert payloads[0]["cells"]["query"] == "Question 0: alpha"
    assert payloads[0]["cells"]["context"] == ["alpha"]
    assert payloads[0]["synthesis_metadata"]["source_type"] == "from_docs"

    writer = _RecordingWriter()
    inserted = insert_synthesized_rows("ds-123", result, writer, input_column="query")
    assert inserted == 2
    assert writer.calls[0][0] == "ds-123"

    with pytest.raises(DatasetIntegrationError, match="must not be blank"):
        insert_synthesized_rows("   ", result, writer)

    failing_writer = _RecordingWriter(fail=True)
    with pytest.raises(DatasetIntegrationError, match="db unavailable"):
        insert_synthesized_rows("ds-123", result, failing_writer)
