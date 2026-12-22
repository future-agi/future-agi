"""Prompt transformation strategy registry and composable pipeline runner."""

from __future__ import annotations

from agentic_eval.redteam.strategies.base import (
    STRATEGY_REGISTRY,
    BaseStrategy,
    IdentityStrategy,
    get_strategy,
    list_strategies,
    register_strategy,
)
from agentic_eval.redteam.strategies.config import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_VARIANTS,
    PipelineConfig,
    StrategyStepConfig,
)
from agentic_eval.redteam.strategies.exceptions import (
    DuplicateStrategyError,
    PipelineLimitError,
    StrategyConfigError,
    StrategyError,
    UnknownStrategyError,
)
from agentic_eval.redteam.strategies.pipeline import StrategyPipeline

__all__ = [
    "BaseStrategy",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_VARIANTS",
    "DuplicateStrategyError",
    "IdentityStrategy",
    "PipelineConfig",
    "PipelineLimitError",
    "STRATEGY_REGISTRY",
    "StrategyConfigError",
    "StrategyError",
    "StrategyPipeline",
    "StrategyStepConfig",
    "UnknownStrategyError",
    "get_strategy",
    "list_strategies",
    "register_strategy",
]
