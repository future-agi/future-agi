"""Unit tests for the 7 evolution transforms and 3 Ragas-style synthesizers."""

from __future__ import annotations

import json

import pytest

from agentic_eval.synthesizer.base import SynthesizerRegistry
from agentic_eval.synthesizer.config import SynthesisConfig
from agentic_eval.synthesizer.evolutions import (
    EVOLUTION_CLASSES,
    EvolveComparative,
    EvolveConcretizing,
    EvolveConstrained,
    EvolveHypothetical,
    EvolveInBreadth,
    EvolveMulticontext,
    EvolveReasoning,
    register_default_evolutions,
)
from agentic_eval.synthesizer.exceptions import (
    SynthesisConfigError,
    SynthesisGenerationError,
)
from agentic_eval.synthesizer.knowledge_graph import KnowledgeGraphBuilder
from agentic_eval.synthesizer.llm_client import StaticLLMClient
from agentic_eval.synthesizer.models import SynthesisRow
from agentic_eval.synthesizer.pipeline import SynthesisPipeline
from agentic_eval.synthesizer.ragas_style import (
    RAGAS_SYNTHESIZER_CLASSES,
    MultiHopAbstract,
    MultiHopSpecific,
    SingleHopSpecific,
    register_ragas_synthesizers,
)

SAMPLE_DOCS = [
    {
        "id": "doc-auth",
        "content": (
            "Acme Gateway enforces OAuth2 token rotation every 30 minutes for "
            "all Enterprise Workspace tenants."
        ),
    },
    {
        "id": "doc-audit",
        "content": (
            "Enterprise Workspace audit logs record every Acme Gateway token "
            "rotation event and retain records for 365 days."
        ),
    },
    {
        "id": "doc-alerts",
        "content": (
            "Security Ops configures PagerDuty alerts whenever Acme Gateway "
            "token rotation failures exceed 5 events in 10 minutes."
        ),
    },
]


def test_evolution_catalog_contains_all_seven_evolutions() -> None:
    expected = {
        "reasoning",
        "multicontext",
        "concretizing",
        "constrained",
        "comparative",
        "hypothetical",
        "in_breadth",
    }
    assert set(EVOLUTION_CLASSES) == expected
    assert len(EVOLUTION_CLASSES) == 7


@pytest.mark.parametrize(
    "evolution_cls",
    [
        EvolveReasoning,
        EvolveMulticontext,
        EvolveConcretizing,
        EvolveConstrained,
        EvolveComparative,
        EvolveHypothetical,
        EvolveInBreadth,
    ],
)
def test_each_evolution_transforms_row_and_records_provenance(
    evolution_cls: type,
) -> None:
    evo = evolution_cls()
    seed = SynthesisRow(
        input="How often do tokens rotate?",
        expected="Every 30 minutes.",
        context=[SAMPLE_DOCS[0]["content"]],
        metadata={"seed_id": "s1"},
    )
    cfg = SynthesisConfig(
        source_type="ragas_single_hop_specific",
        persona="Platform Engineer",
        language="en",
    )
    payload = json.dumps(
        {
            "input": f"[{evo.name}] Evolved query",
            "expected": f"[{evo.name}] Evolved answer",
        }
    )
    client = StaticLLMClient([payload])

    result = evo.evolve(seed, cfg, llm_client=client)

    assert result.input == f"[{evo.name}] Evolved query"
    assert result.expected == f"[{evo.name}] Evolved answer"
    assert result.metadata["last_evolution"] == evo.name
    assert result.metadata["evolution_history"] == [evo.name]
    assert result.metadata["seed_id"] == "s1"
    # Original row must not be mutated.
    assert seed.input == "How often do tokens rotate?"
    assert "evolution_history" not in seed.metadata
    assert "Platform Engineer" in client.calls[0]["prompt"]


def test_evolution_handles_fenced_json_and_plain_text_fallback() -> None:
    evo = EvolveReasoning()
    seed = SynthesisRow(input="Base query", expected="Original expected")
    cfg = SynthesisConfig(source_type="ragas_single_hop_specific")

    fenced = '```json\n{"input": "Fenced query", "expected": "Fenced ans"}\n```'
    res1 = evo.evolve(seed, cfg, llm_client=StaticLLMClient([fenced]))
    assert res1.input == "Fenced query"
    assert res1.expected == "Fenced ans"

    res2 = evo.evolve(seed, cfg, llm_client=StaticLLMClient(["Plain query"]))
    assert res2.input == "Plain query"
    assert res2.expected == "Original expected"


def test_evolution_raises_without_client_or_on_empty_response() -> None:
    evo = EvolveConstrained()
    seed = SynthesisRow(input="Base query")
    cfg = SynthesisConfig(source_type="ragas_single_hop_specific")

    with pytest.raises(SynthesisGenerationError, match="requires an llm_client"):
        evo.evolve(seed, cfg, llm_client=None)

    with pytest.raises(SynthesisGenerationError, match="empty response"):
        evo.evolve(seed, cfg, llm_client=StaticLLMClient(["   "]))


def test_ragas_single_hop_specific_builds_kg_and_synthesizes() -> None:
    synth = SingleHopSpecific()
    cfg = SynthesisConfig(
        source_type=SingleHopSpecific.source_type,
        source_config={"documents": SAMPLE_DOCS},
        count=2,
    )
    client = StaticLLMClient(
        [
            json.dumps({"input": "Q1?", "expected": "A1"}),
            json.dumps({"input": "Q2?", "expected": "A2"}),
        ]
    )

    rows = synth.synthesize(cfg, llm_client=client)

    assert len(rows) == 2
    assert rows[0].input == "Q1?"
    assert rows[0].expected == "A1"
    assert rows[0].metadata["query_style"] == "single_hop_specific"
    assert rows[0].metadata["hop_count"] == 1
    assert len(rows[0].context) == 1


@pytest.mark.parametrize(
    ("synth_cls", "expected_style"),
    [
        (MultiHopAbstract, "multi_hop_abstract"),
        (MultiHopSpecific, "multi_hop_specific"),
    ],
)
def test_ragas_multi_hop_synthesizers_accept_prebuilt_graph(
    synth_cls: type,
    expected_style: str,
) -> None:
    graph = KnowledgeGraphBuilder().build_from_documents(SAMPLE_DOCS)
    synth = synth_cls()
    cfg = SynthesisConfig(
        source_type=synth.source_type,
        source_config={"knowledge_graph": graph, "max_hops": 3},
        count=1,
    )
    client = StaticLLMClient(
        [json.dumps({"question": "Cross-doc Q?", "answer": "Cross-doc A"})]
    )

    rows = synth.synthesize(cfg, llm_client=client)

    assert len(rows) == 1
    assert rows[0].input == "Cross-doc Q?"
    assert rows[0].expected == "Cross-doc A"
    assert rows[0].metadata["query_style"] == expected_style
    assert rows[0].metadata["hop_count"] >= 2
    assert len(rows[0].context) >= 2


def test_ragas_synthesizer_validation_errors() -> None:
    synth = SingleHopSpecific()
    cfg_missing = SynthesisConfig(
        source_type=SingleHopSpecific.source_type,
        source_config={},
    )
    with pytest.raises(SynthesisGenerationError, match="requires an llm_client"):
        synth.synthesize(cfg_missing, llm_client=None)

    with pytest.raises(SynthesisConfigError, match="documents"):
        synth.synthesize(cfg_missing, llm_client=StaticLLMClient(["Q?"]))

    cfg_empty = SynthesisConfig(
        source_type=SingleHopSpecific.source_type,
        source_config={"documents": []},
    )
    with pytest.raises(SynthesisConfigError, match="at least one document"):
        synth.synthesize(cfg_empty, llm_client=StaticLLMClient(["Q?"]))


def test_pipeline_chains_ragas_source_with_multiple_evolutions() -> None:
    registry = SynthesizerRegistry()
    register_ragas_synthesizers(registry)
    register_default_evolutions(registry)
    assert len(RAGAS_SYNTHESIZER_CLASSES) == 3

    client = StaticLLMClient(
        [
            json.dumps({"input": "Seed Q", "expected": "Seed A"}),
            json.dumps({"input": "Reasoning Q", "expected": "Reasoning A"}),
            json.dumps({"input": "Constrained Q", "expected": "Constrained A"}),
        ]
    )
    pipeline = SynthesisPipeline(registry=registry, llm_client=client)
    cfg = SynthesisConfig(
        source_type=SingleHopSpecific.source_type,
        source_config={"documents": SAMPLE_DOCS},
        evolutions=["reasoning", "constrained"],
        count=1,
    )

    result = pipeline.run(cfg)

    assert result.count == 1
    assert result.evolutions_applied == ["reasoning", "constrained"]
    row = result.rows[0]
    assert row.input == "Constrained Q"
    assert row.expected == "Constrained A"
    assert row.metadata["evolution_history"] == ["reasoning", "constrained"]
    assert row.metadata["evolutions"] == ["reasoning", "constrained"]
