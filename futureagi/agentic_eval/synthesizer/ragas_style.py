"""Ragas-style knowledge-graph query synthesizers for evaluation datasets."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from agentic_eval.synthesizer.base import (
    BaseSynthesizer,
    SynthesizerRegistry,
    default_registry,
)
from agentic_eval.synthesizer.config import SynthesisConfig
from agentic_eval.synthesizer.exceptions import (
    SynthesisConfigError,
    SynthesisGenerationError,
)
from agentic_eval.synthesizer.knowledge_graph import (
    KnowledgeGraph,
    KnowledgeGraphBuilder,
    KnowledgeGraphConfig,
    MultiHopCluster,
    SingleHopSample,
)
from agentic_eval.synthesizer.llm_client import SynthesizerLLMClient
from agentic_eval.synthesizer.models import SYNTHETIC_ROW_SOURCE, SynthesisRow

_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*(.*?)\s*```\s*$",
    re.DOTALL | re.IGNORECASE,
)


def _strip_code_fence(raw: str) -> str:
    match = _CODE_FENCE_RE.match(raw)
    return match.group(1).strip() if match else raw.strip()


def _parse_qa_response(raw: str) -> tuple[str, str | None]:
    """Parse a JSON QA pair (or plain question text) from an LLM completion."""
    cleaned = _strip_code_fence(raw)
    if not cleaned:
        raise SynthesisGenerationError("Synthesizer LLM returned an empty response")

    if cleaned.startswith("{"):
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            question = str(
                payload.get("input") or payload.get("question") or ""
            ).strip()
            if not question:
                raise SynthesisGenerationError(
                    "Synthesizer JSON response must include a non-empty question"
                )
            raw_answer = payload.get("expected")
            if raw_answer is None:
                raw_answer = payload.get("answer")
            answer = (
                str(raw_answer).strip()
                if raw_answer is not None and str(raw_answer).strip()
                else None
            )
            return question, answer

    return cleaned, None


def _resolve_knowledge_graph(config: SynthesisConfig) -> KnowledgeGraph:
    """Return a KnowledgeGraph from ``source_config`` or build one from docs."""
    src = config.source_config
    existing = src.get("knowledge_graph")
    if isinstance(existing, KnowledgeGraph):
        return existing

    documents = src.get("documents")
    if not isinstance(documents, Sequence) or isinstance(documents, (str, bytes)):
        raise SynthesisConfigError(
            "Ragas-style synthesizers require 'knowledge_graph' or a non-empty "
            "'documents' sequence in source_config"
        )
    if len(documents) == 0:
        raise SynthesisConfigError("'documents' must contain at least one document")

    kg_cfg_raw = src.get("knowledge_graph_config")
    if isinstance(kg_cfg_raw, KnowledgeGraphConfig):
        kg_cfg = kg_cfg_raw
    elif isinstance(kg_cfg_raw, dict):
        kg_cfg = KnowledgeGraphConfig(**kg_cfg_raw)
    else:
        kg_cfg = KnowledgeGraphConfig()

    builder = KnowledgeGraphBuilder(config=kg_cfg)
    return builder.build_from_documents(documents)


class _BaseRagasSynthesizer(BaseSynthesizer):
    """Shared base class for knowledge-graph grounded query synthesizers."""

    query_style: str = ""
    instruction: str = ""
    system_prompt: str = (
        "You generate grounded evaluation question-answer pairs strictly from "
        "the supplied reference passages. Respond with JSON: "
        '{"input": "<question>", "expected": "<grounded answer>"}.'
    )

    def _render_prompt(
        self,
        contexts: Sequence[str],
        *,
        entities: Sequence[str],
        config: SynthesisConfig,
    ) -> str:
        parts = [
            f"Query style: {self.query_style}",
            f"Objective: {self.instruction}",
            f"Language: {config.language}",
        ]
        if config.persona:
            parts.append(f"User persona: {config.persona}")
        if entities:
            parts.append("Key entities: " + ", ".join(entities[:10]))
        formatted_contexts = "\n---\n".join(
            f"[Passage {idx + 1}]\n{text}" for idx, text in enumerate(contexts)
        )
        parts.append(f"Reference passages:\n{formatted_contexts}")
        parts.append(
            "Return a single JSON object with keys 'input' and 'expected'."
        )
        return "\n\n".join(parts)

    def _generate_row(
        self,
        *,
        contexts: list[str],
        entities: Sequence[str],
        extra_metadata: dict[str, Any],
        config: SynthesisConfig,
        llm_client: SynthesizerLLMClient,
    ) -> SynthesisRow:
        prompt = self._render_prompt(contexts, entities=entities, config=config)
        raw = llm_client.generate(prompt, system_prompt=self.system_prompt)
        question, answer = _parse_qa_response(raw)
        metadata: dict[str, Any] = {
            "query_style": self.query_style,
            **extra_metadata,
        }
        return SynthesisRow(
            input=question,
            expected=answer,
            context=contexts,
            metadata=metadata,
            source=SYNTHETIC_ROW_SOURCE,
        )


class SingleHopSpecific(_BaseRagasSynthesizer):
    """Synthesize specific fact-lookup queries from single document chunks."""

    source_type = "ragas_single_hop_specific"
    query_style = "single_hop_specific"
    instruction = (
        "Generate a specific, factual question answerable directly from the "
        "single provided passage and supply the concise grounded answer."
    )

    def synthesize(
        self,
        config: SynthesisConfig,
        llm_client: SynthesizerLLMClient | None = None,
    ) -> list[SynthesisRow]:
        if llm_client is None:
            raise SynthesisGenerationError(
                f"Synthesizer '{self.source_type}' requires an llm_client"
            )
        graph = _resolve_knowledge_graph(config)
        require_entities = bool(
            config.source_config.get("require_entities", False)
        )
        samples: list[SingleHopSample] = graph.extract_single_hop_samples(
            max_samples=config.count,
            require_entities=require_entities,
        )
        rows: list[SynthesisRow] = []
        for sample in samples[: config.count]:
            rows.append(
                self._generate_row(
                    contexts=sample.to_context_list(),
                    entities=sample.entities or sample.keyphrases,
                    extra_metadata={
                        "node_ids": [sample.node_id],
                        "entities": list(sample.entities),
                        "hop_count": 1,
                    },
                    config=config,
                    llm_client=llm_client,
                )
            )
        return rows


class _MultiHopRagasSynthesizer(_BaseRagasSynthesizer):
    """Shared multi-hop cluster extraction for multi-hop Ragas synthesizers."""

    def synthesize(
        self,
        config: SynthesisConfig,
        llm_client: SynthesizerLLMClient | None = None,
    ) -> list[SynthesisRow]:
        if llm_client is None:
            raise SynthesisGenerationError(
                f"Synthesizer '{self.source_type}' requires an llm_client"
            )
        graph = _resolve_knowledge_graph(config)
        max_hops = int(config.source_config.get("max_hops", 3))
        min_weight = float(config.source_config.get("min_weight", 0.0))
        clusters: list[MultiHopCluster] = graph.extract_multi_hop_clusters(
            max_hops=max_hops,
            max_clusters=config.count,
            min_weight=min_weight,
        )
        rows: list[SynthesisRow] = []
        for cluster in clusters[: config.count]:
            rows.append(
                self._generate_row(
                    contexts=cluster.to_context_list(),
                    entities=cluster.connecting_entities,
                    extra_metadata={
                        "node_ids": list(cluster.node_ids),
                        "connecting_entities": list(cluster.connecting_entities),
                        "hop_count": cluster.hop_count,
                        "cluster_score": cluster.score,
                    },
                    config=config,
                    llm_client=llm_client,
                )
            )
        return rows


class MultiHopAbstract(_MultiHopRagasSynthesizer):
    """Synthesize high-level conceptual queries spanning multiple documents."""

    source_type = "ragas_multi_hop_abstract"
    query_style = "multi_hop_abstract"
    instruction = (
        "Generate an abstract, conceptual question that requires synthesizing "
        "themes or principles across all provided passages."
    )


class MultiHopSpecific(_MultiHopRagasSynthesizer):
    """Synthesize specific cross-document fact-connection queries."""

    source_type = "ragas_multi_hop_specific"
    query_style = "multi_hop_specific"
    instruction = (
        "Generate a specific multi-hop question that connects concrete facts "
        "from at least two provided passages via their shared entities."
    )


RAGAS_SYNTHESIZER_CLASSES: dict[str, type[BaseSynthesizer]] = {
    SingleHopSpecific.source_type: SingleHopSpecific,
    MultiHopAbstract.source_type: MultiHopAbstract,
    MultiHopSpecific.source_type: MultiHopSpecific,
}


def register_ragas_synthesizers(
    registry: SynthesizerRegistry | None = None,
    *,
    replace: bool = True,
) -> None:
    """Register all 3 Ragas-style synthesizers on *registry*."""
    target = registry if registry is not None else default_registry
    for cls in RAGAS_SYNTHESIZER_CLASSES.values():
        target.register_synthesizer(cls(), replace=replace)


register_ragas_synthesizers()

__all__ = [
    "MultiHopAbstract",
    "MultiHopSpecific",
    "RAGAS_SYNTHESIZER_CLASSES",
    "SingleHopSpecific",
    "register_ragas_synthesizers",
]
