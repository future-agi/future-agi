"""Composable, bounded strategy pipeline runner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from agentic_eval.redteam.strategies.base import BaseStrategy, get_strategy
from agentic_eval.redteam.strategies.config import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_VARIANTS,
    PipelineConfig,
    StrategyStepConfig,
)
from agentic_eval.redteam.strategies.exceptions import (
    PipelineLimitError,
    StrategyConfigError,
)

StepSpec = StrategyStepConfig | str | tuple[str, dict[str, Any]]


def _coerce_step(step: StepSpec) -> StrategyStepConfig:
    if isinstance(step, StrategyStepConfig):
        return step
    if isinstance(step, str):
        try:
            return StrategyStepConfig(name=step)
        except ValidationError as exc:
            raise StrategyConfigError(str(exc)) from exc
    if isinstance(step, tuple) and len(step) == 2:
        step_name, step_cfg = step
        try:
            return StrategyStepConfig(name=step_name, config=step_cfg)
        except ValidationError as exc:
            raise StrategyConfigError(str(exc)) from exc
    raise StrategyConfigError(
        "Pipeline step must be a StrategyStepConfig, strategy name, or (name, config)."
    )


class StrategyPipeline:
    """Composes registered strategies in sequence with fan-out and cap guards."""

    def __init__(
        self,
        steps: Sequence[StepSpec] = (),
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_variants: int = DEFAULT_MAX_VARIANTS,
    ) -> None:
        if max_depth < 1:
            raise StrategyConfigError("max_depth must be at least 1.")
        if max_variants < 1:
            raise StrategyConfigError("max_variants must be at least 1.")

        coerced = [_coerce_step(step) for step in steps]
        if len(coerced) > max_depth:
            raise PipelineLimitError(
                f"Pipeline has {len(coerced)} steps; maximum allowed depth is "
                f"{max_depth}."
            )

        self._steps: tuple[tuple[BaseStrategy, dict[str, Any]], ...] = tuple(
            (get_strategy(step.name), dict(step.config)) for step in coerced
        )
        self.max_depth = max_depth
        self.max_variants = max_variants

    @classmethod
    def from_config(
        cls,
        config: PipelineConfig | Mapping[str, Any],
    ) -> StrategyPipeline:
        """Build a pipeline from a ``PipelineConfig`` instance or raw mapping."""
        if isinstance(config, PipelineConfig):
            parsed = config
        else:
            try:
                parsed = PipelineConfig.model_validate(config)
            except ValidationError as exc:
                raise StrategyConfigError(str(exc)) from exc
        return cls(
            parsed.steps,
            max_depth=parsed.max_depth,
            max_variants=parsed.max_variants,
        )

    @property
    def step_names(self) -> tuple[str, ...]:
        """Names of the resolved strategies in execution order."""
        return tuple(strategy.name for strategy, _ in self._steps)

    def run(self, prompt: str) -> list[str]:
        """Run all configured strategies on *prompt* and return all output variants."""
        if not isinstance(prompt, str):
            raise StrategyConfigError("Pipeline input prompt must be a string.")

        variants: list[str] = [prompt]
        for strategy, step_cfg in self._steps:
            next_variants: list[str] = []
            for current in variants:
                output = strategy.transform(current, dict(step_cfg))
                produced = _normalize_output(strategy.name, output)
                if len(next_variants) + len(produced) > self.max_variants:
                    raise PipelineLimitError(
                        f"Strategy '{strategy.name}' exceeded max_variants "
                        f"({self.max_variants})."
                    )
                next_variants.extend(produced)
            variants = next_variants
        return variants


def _normalize_output(strategy_name: str, output: Any) -> list[str]:
    if isinstance(output, str):
        return [output]
    if isinstance(output, list) and all(isinstance(item, str) for item in output):
        return list(output)
    raise StrategyConfigError(
        f"Strategy '{strategy_name}' must return str or list[str]."
    )
