"""Typed exceptions for the prompt transformation strategy pipeline."""

from __future__ import annotations


class StrategyError(Exception):
    """Base error for strategy registry and pipeline operations."""


class UnknownStrategyError(StrategyError):
    """Raised when a requested strategy name is not registered."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Unknown strategy: '{name}'")


class DuplicateStrategyError(StrategyError):
    """Raised when registering a strategy name that already exists."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Strategy already registered: '{name}'")


class StrategyConfigError(StrategyError):
    """Raised when a strategy step, pipeline config, or return value is invalid."""


class PipelineLimitError(StrategyError):
    """Raised when a pipeline exceeds its configured depth or variant cap."""
