"""Core test-data synthesizer infrastructure."""

from agentic_eval.synthesizer.base import (
    BaseEvolution,
    BaseSynthesizer,
    SynthesizerRegistry,
    default_registry,
)
from agentic_eval.synthesizer.config import MAX_SYNTHESIS_COUNT, SynthesisConfig
from agentic_eval.synthesizer.dataset_integration import (
    DatasetRowWriter,
    build_dataset_rows,
    insert_synthesized_rows,
)
from agentic_eval.synthesizer.exceptions import (
    DatasetIntegrationError,
    SynthesisConfigError,
    SynthesisGenerationError,
    SynthesizerError,
    UnknownEvolutionError,
    UnknownSynthesizerError,
)
from agentic_eval.synthesizer.llm_client import (
    CallableLLMClient,
    PlatformLLMClient,
    StaticLLMClient,
    SynthesizerLLMClient,
)
from agentic_eval.synthesizer.models import (
    SYNTHETIC_ROW_SOURCE,
    SynthesisResult,
    SynthesisRow,
)
from agentic_eval.synthesizer.pipeline import SynthesisPipeline

__all__ = [
    "BaseEvolution",
    "BaseSynthesizer",
    "CallableLLMClient",
    "DatasetIntegrationError",
    "DatasetRowWriter",
    "MAX_SYNTHESIS_COUNT",
    "PlatformLLMClient",
    "SYNTHETIC_ROW_SOURCE",
    "StaticLLMClient",
    "SynthesisConfig",
    "SynthesisConfigError",
    "SynthesisGenerationError",
    "SynthesisPipeline",
    "SynthesisResult",
    "SynthesisRow",
    "SynthesizerError",
    "SynthesizerLLMClient",
    "SynthesizerRegistry",
    "UnknownEvolutionError",
    "UnknownSynthesizerError",
    "build_dataset_rows",
    "default_registry",
    "insert_synthesized_rows",
]
