"""Base synthesizer and evolution interfaces plus plugin registry."""

from __future__ import annotations

from abc import ABC, abstractmethod

from agentic_eval.synthesizer.config import SynthesisConfig
from agentic_eval.synthesizer.exceptions import (
    UnknownEvolutionError,
    UnknownSynthesizerError,
)
from agentic_eval.synthesizer.llm_client import SynthesizerLLMClient
from agentic_eval.synthesizer.models import SynthesisRow


class BaseSynthesizer(ABC):
    """Abstract base class for source-specific test-data synthesizers."""

    source_type: str = ""

    @abstractmethod
    def synthesize(
        self,
        config: SynthesisConfig,
        llm_client: SynthesizerLLMClient | None = None,
    ) -> list[SynthesisRow]:
        """Generate seed rows for the configured source."""


class BaseEvolution(ABC):
    """Abstract base class for row-level evolution transforms."""

    name: str = ""

    @abstractmethod
    def evolve(
        self,
        row: SynthesisRow,
        config: SynthesisConfig,
        llm_client: SynthesizerLLMClient | None = None,
    ) -> SynthesisRow:
        """Transform a single SynthesisRow and return the evolved row."""


class SynthesizerRegistry:
    """Registry mapping source types to synthesizers and names to evolutions."""

    def __init__(self) -> None:
        self._synthesizers: dict[str, BaseSynthesizer] = {}
        self._evolutions: dict[str, BaseEvolution] = {}

    def register_synthesizer(
        self,
        synthesizer: BaseSynthesizer,
        *,
        replace: bool = False,
    ) -> None:
        key = synthesizer.source_type.strip()
        if not key:
            raise ValueError("synthesizer.source_type must be a non-empty string")
        if key in self._synthesizers and not replace:
            raise ValueError(f"Synthesizer '{key}' is already registered")
        self._synthesizers[key] = synthesizer

    def register_evolution(
        self,
        evolution: BaseEvolution,
        *,
        replace: bool = False,
    ) -> None:
        key = evolution.name.strip()
        if not key:
            raise ValueError("evolution.name must be a non-empty string")
        if key in self._evolutions and not replace:
            raise ValueError(f"Evolution '{key}' is already registered")
        self._evolutions[key] = evolution

    def get_synthesizer(self, source_type: str) -> BaseSynthesizer:
        key = source_type.strip()
        if key not in self._synthesizers:
            raise UnknownSynthesizerError(f"Unknown synthesizer source_type: '{key}'")
        return self._synthesizers[key]

    def get_evolution(self, name: str) -> BaseEvolution:
        key = name.strip()
        if key not in self._evolutions:
            raise UnknownEvolutionError(f"Unknown evolution: '{key}'")
        return self._evolutions[key]

    def list_synthesizers(self) -> list[str]:
        return sorted(self._synthesizers)

    def list_evolutions(self) -> list[str]:
        return sorted(self._evolutions)


default_registry = SynthesizerRegistry()
