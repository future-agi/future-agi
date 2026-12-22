"""Seven DeepEval-style prompt evolution transforms for test-data synthesis."""

from __future__ import annotations

import json
import re
from typing import Any

from agentic_eval.synthesizer.base import (
    BaseEvolution,
    SynthesizerRegistry,
    default_registry,
)
from agentic_eval.synthesizer.config import SynthesisConfig
from agentic_eval.synthesizer.exceptions import SynthesisGenerationError
from agentic_eval.synthesizer.llm_client import SynthesizerLLMClient
from agentic_eval.synthesizer.models import SynthesisRow

_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*(.*?)\s*```\s*$",
    re.DOTALL | re.IGNORECASE,
)


def _strip_code_fence(raw: str) -> str:
    match = _CODE_FENCE_RE.match(raw)
    return match.group(1).strip() if match else raw.strip()


def _parse_evolved_response(
    raw: str,
    fallback_expected: str | None,
) -> tuple[str, str | None]:
    """Parse an evolution LLM response as JSON or plain evolved query text."""
    cleaned = _strip_code_fence(raw)
    if not cleaned:
        raise SynthesisGenerationError("Evolution LLM returned an empty response")

    if cleaned.startswith("{"):
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            evolved_input = str(
                payload.get("input") or payload.get("query") or ""
            ).strip()
            if not evolved_input:
                raise SynthesisGenerationError(
                    "Evolution JSON response must include a non-empty 'input' field"
                )
            raw_expected = payload.get("expected")
            if raw_expected is None and "answer" in payload:
                raw_expected = payload.get("answer")
            evolved_expected = (
                str(raw_expected).strip()
                if raw_expected is not None and str(raw_expected).strip()
                else fallback_expected
            )
            return evolved_input, evolved_expected

    return cleaned, fallback_expected


class _PromptTemplateEvolution(BaseEvolution):
    """Shared LLM-backed base class for single-step row evolutions."""

    name: str = ""
    instruction: str = ""
    system_prompt: str = (
        "You refine evaluation test queries while preserving factual grounding. "
        'Respond with JSON: {"input": "<evolved query>", '
        '"expected": "<updated expected answer or null>"}.'
    )

    def build_prompt(self, row: SynthesisRow, config: SynthesisConfig) -> str:
        """Render the evolution prompt for *row* and *config*."""
        parts = [
            f"Evolution strategy: {self.name}",
            f"Objective: {self.instruction}",
            f"Target language: {config.language}",
        ]
        if config.persona:
            parts.append(f"Target user persona: {config.persona}")
        parts.append(f"Original query:\n{row.input}")
        if row.expected:
            parts.append(f"Original expected answer:\n{row.expected}")
        if row.context:
            joined = "\n---\n".join(row.context)
            parts.append(f"Reference contexts:\n{joined}")
        parts.append(
            "Return a single JSON object with keys 'input' and 'expected' "
            "representing the evolved test case."
        )
        return "\n\n".join(parts)

    def evolve(
        self,
        row: SynthesisRow,
        config: SynthesisConfig,
        llm_client: SynthesizerLLMClient | None = None,
    ) -> SynthesisRow:
        """Apply this evolution to *row* without mutating the original."""
        if llm_client is None:
            raise SynthesisGenerationError(
                f"Evolution '{self.name}' requires an llm_client"
            )
        prompt = self.build_prompt(row, config)
        raw_output = llm_client.generate(
            prompt,
            system_prompt=self.system_prompt,
        )
        evolved_input, evolved_expected = _parse_evolved_response(
            raw_output,
            row.expected,
        )
        prev_history = row.metadata.get("evolution_history")
        history = list(prev_history) if isinstance(prev_history, list) else []
        history.append(self.name)
        new_metadata: dict[str, Any] = {
            **row.metadata,
            "last_evolution": self.name,
            "evolution_history": history,
        }
        return SynthesisRow(
            input=evolved_input,
            expected=evolved_expected,
            context=list(row.context),
            metadata=new_metadata,
            source=row.source,
        )


class EvolveReasoning(_PromptTemplateEvolution):
    """Rewrite a query to require multi-step analytical reasoning."""

    name = "reasoning"
    instruction = (
        "Rewrite the query so that answering it requires explicit multi-step "
        "logical deduction or trade-off analysis rather than simple recall."
    )


class EvolveMulticontext(_PromptTemplateEvolution):
    """Rewrite a query so it synthesizes information across multiple contexts."""

    name = "multicontext"
    instruction = (
        "Rewrite the query so the answer must combine facts from multiple "
        "reference contexts instead of relying on a single passage."
    )


class EvolveConcretizing(_PromptTemplateEvolution):
    """Replace abstract phrasing with concrete entities, numbers, or dates."""

    name = "concretizing"
    instruction = (
        "Make the query more specific by introducing concrete names, dates, "
        "quantities, or realistic operational details consistent with the context."
    )


class EvolveConstrained(_PromptTemplateEvolution):
    """Add explicit formatting, length, or boundary constraints to the query."""

    name = "constrained"
    instruction = (
        "Add clear output format, length, or constraint requirements to the "
        "query while keeping the core question answerable from the context."
    )


class EvolveComparative(_PromptTemplateEvolution):
    """Reframe a query into a structured comparison between two or more items."""

    name = "comparative"
    instruction = (
        "Reframe the query as a direct comparison (for example, comparing "
        "approaches, policies, or entities) grounded in the available context."
    )


class EvolveHypothetical(_PromptTemplateEvolution):
    """Reframe a query with a counterfactual or what-if scenario."""

    name = "hypothetical"
    instruction = (
        "Reframe the query using a plausible counterfactual or 'what if' "
        "assumption and ask for the resulting impact."
    )


class EvolveInBreadth(_PromptTemplateEvolution):
    """Broaden the scope of a query to cover a related higher-level topic."""

    name = "in_breadth"
    instruction = (
        "Expand the query's scope into a closely related broader topic or "
        "adjacent domain question while preserving evaluation relevance."
    )


EVOLUTION_CLASSES: dict[str, type[BaseEvolution]] = {
    EvolveReasoning.name: EvolveReasoning,
    EvolveMulticontext.name: EvolveMulticontext,
    EvolveConcretizing.name: EvolveConcretizing,
    EvolveConstrained.name: EvolveConstrained,
    EvolveComparative.name: EvolveComparative,
    EvolveHypothetical.name: EvolveHypothetical,
    EvolveInBreadth.name: EvolveInBreadth,
}


def register_default_evolutions(
    registry: SynthesizerRegistry | None = None,
    *,
    replace: bool = True,
) -> None:
    """Register all 7 standard evolution transforms on *registry*."""
    target = registry if registry is not None else default_registry
    for cls in EVOLUTION_CLASSES.values():
        target.register_evolution(cls(), replace=replace)


register_default_evolutions()

__all__ = [
    "EVOLUTION_CLASSES",
    "EvolveComparative",
    "EvolveConcretizing",
    "EvolveConstrained",
    "EvolveHypothetical",
    "EvolveInBreadth",
    "EvolveMulticontext",
    "EvolveReasoning",
    "register_default_evolutions",
]
