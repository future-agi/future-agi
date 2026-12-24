"""SynthesisPipeline: orchestrates source generation, evolutions, and row limits."""

from __future__ import annotations

from agentic_eval.synthesizer.base import (
    BaseEvolution,
    SynthesizerRegistry,
    default_registry,
)
from agentic_eval.synthesizer.config import SynthesisConfig
from agentic_eval.synthesizer.llm_client import SynthesizerLLMClient
from agentic_eval.synthesizer.models import (
    SYNTHETIC_ROW_SOURCE,
    SynthesisResult,
    SynthesisRow,
)


def _normalized_input_key(text: str) -> str:
    return " ".join(text.strip().lower().split())


class SynthesisPipeline:
    """Runs a registered synthesizer followed by an ordered evolution chain."""

    def __init__(
        self,
        *,
        registry: SynthesizerRegistry | None = None,
        llm_client: SynthesizerLLMClient | None = None,
    ) -> None:
        self._registry = registry if registry is not None else default_registry
        self._llm_client = llm_client

    def run(
        self,
        config: SynthesisConfig,
        *,
        llm_client: SynthesizerLLMClient | None = None,
    ) -> SynthesisResult:
        """Execute source synthesis, apply evolutions, deduplicate, and bound count."""
        client = llm_client if llm_client is not None else self._llm_client
        synthesizer = self._registry.get_synthesizer(config.source_type)
        evolutions: list[BaseEvolution] = [
            self._registry.get_evolution(name) for name in config.evolutions
        ]

        seed_rows = synthesizer.synthesize(config, llm_client=client)
        processed: list[SynthesisRow] = []
        seen_inputs: set[str] = set()

        for seed in seed_rows:
            if len(processed) >= config.count:
                break
            current = seed
            applied_names: list[str] = []
            for evolution in evolutions:
                current = evolution.evolve(current, config, llm_client=client)
                applied_names.append(evolution.name)

            if config.deduplicate:
                key = _normalized_input_key(current.input)
                if key in seen_inputs:
                    continue
                seen_inputs.add(key)

            merged_metadata = {
                **current.metadata,
                "source_type": config.source_type,
                "language": config.language,
                "evolutions": applied_names,
            }
            if config.persona is not None:
                merged_metadata.setdefault("persona", config.persona)

            processed.append(
                SynthesisRow(
                    input=current.input,
                    expected=current.expected,
                    context=list(current.context),
                    metadata=merged_metadata,
                    source=SYNTHETIC_ROW_SOURCE,
                )
            )

        return SynthesisResult(
            rows=processed,
            source_type=config.source_type,
            evolutions_applied=list(config.evolutions),
            metadata={
                "requested_count": config.count,
                "produced_count": len(processed),
                "language": config.language,
            },
        )
