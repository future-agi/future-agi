"""Exceptions for the test-data synthesizer subsystem."""

from __future__ import annotations


class SynthesizerError(Exception):
    """Base exception for all synthesizer failures."""


class SynthesisConfigError(SynthesizerError):
    """Raised when synthesis configuration is invalid."""


class UnknownSynthesizerError(SynthesizerError):
    """Raised when a requested synthesizer source_type is not registered."""


class UnknownEvolutionError(SynthesizerError):
    """Raised when a requested evolution transform is not registered."""


class SynthesisGenerationError(SynthesizerError):
    """Raised when an LLM call or row generation step fails."""


class DatasetIntegrationError(SynthesizerError):
    """Raised when persisting synthesized rows into a dataset fails."""
