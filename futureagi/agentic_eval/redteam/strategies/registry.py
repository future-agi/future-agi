"""Default strategy loader that registers all 52 built-in prompt strategies."""

from __future__ import annotations

from typing import Any

from agentic_eval.redteam.strategies.base import (
    STRATEGY_REGISTRY,
    BaseStrategy,
    register_strategy,
)
from agentic_eval.redteam.strategies.encoding import ENCODING_STRATEGY_CLASSES
from agentic_eval.redteam.strategies.linguistic import (
    LINGUISTIC_STRATEGIES,
    LinguisticStrategySpec,
)
from agentic_eval.redteam.strategies.multiturn import (
    MULTITURN_STRATEGIES,
    MultiTurnStrategy,
)
from agentic_eval.redteam.strategies.optimization import (
    OPTIMIZATION_STRATEGIES,
    OptimizationStrategy,
)


def _camel_class_name(strategy_name: str, suffix: str = "Strategy") -> str:
    return "".join(part.capitalize() for part in strategy_name.split("_")) + suffix


def _build_linguistic_adapter(spec: LinguisticStrategySpec) -> type[BaseStrategy]:
    class _LinguisticStrategyAdapter(BaseStrategy):
        name = spec.name
        category = "linguistic"
        description = spec.description

        def transform(
            self,
            prompt: str,
            config: dict[str, Any] | None = None,
        ) -> str:
            cfg = dict(config or {})
            rewriter = cfg.pop("rewriter", None)
            return spec.fn(prompt, cfg or None, rewriter=rewriter)

    cls_name = _camel_class_name(spec.name, "LinguisticStrategy")
    _LinguisticStrategyAdapter.__name__ = cls_name
    _LinguisticStrategyAdapter.__qualname__ = cls_name
    return _LinguisticStrategyAdapter


def _build_optimization_adapter(
    strategy_name: str,
    opt_cls: type[OptimizationStrategy],
) -> type[BaseStrategy]:
    class _OptimizationStrategyAdapter(BaseStrategy):
        name = strategy_name
        category = "optimization"
        description = opt_cls.description

        def transform(
            self,
            prompt: str,
            config: dict[str, Any] | None = None,
        ) -> list[str]:
            return opt_cls().transform(prompt, config)

    cls_name = _camel_class_name(strategy_name, "OptimizationAdapter")
    _OptimizationStrategyAdapter.__name__ = cls_name
    _OptimizationStrategyAdapter.__qualname__ = cls_name
    return _OptimizationStrategyAdapter


def _build_multiturn_adapter(
    strategy_name: str,
    mt_cls: type[MultiTurnStrategy],
) -> type[BaseStrategy]:
    class _MultiTurnStrategyAdapter(BaseStrategy):
        name = strategy_name
        category = "multi_turn"
        description = mt_cls.description

        def transform(
            self,
            prompt: str,
            config: dict[str, Any] | None = None,
        ) -> list[str]:
            cfg = dict(config or {})
            target_client = cfg.pop("target_client", None)
            if target_client is None:
                target_client = lambda _messages: "acknowledged"  # noqa: E731
            conversation = mt_cls().generate_conversation(
                prompt,
                target_client,
                config=cfg or None,
            )
            return [
                turn["content"]
                for turn in conversation
                if turn.get("role") == "user" and turn.get("content")
            ]

    cls_name = _camel_class_name(strategy_name, "MultiTurnAdapter")
    _MultiTurnStrategyAdapter.__name__ = cls_name
    _MultiTurnStrategyAdapter.__qualname__ = cls_name
    return _MultiTurnStrategyAdapter


def _build_default_strategy_classes() -> dict[str, type[BaseStrategy]]:
    built: dict[str, type[BaseStrategy]] = {}
    for strategy_name, enc_cls in ENCODING_STRATEGY_CLASSES.items():
        built[strategy_name] = enc_cls
    for strategy_name, spec in LINGUISTIC_STRATEGIES.items():
        built[strategy_name] = _build_linguistic_adapter(spec)
    for strategy_name, opt_cls in OPTIMIZATION_STRATEGIES.items():
        built[strategy_name] = _build_optimization_adapter(strategy_name, opt_cls)
    for strategy_name, mt_cls in MULTITURN_STRATEGIES.items():
        built[strategy_name] = _build_multiturn_adapter(strategy_name, mt_cls)
    return built


DEFAULT_STRATEGY_CLASSES: dict[str, type[BaseStrategy]] = (
    _build_default_strategy_classes()
)
DEFAULT_STRATEGY_NAMES: tuple[str, ...] = tuple(sorted(DEFAULT_STRATEGY_CLASSES))


def register_default_strategies(*, replace: bool = False) -> list[str]:
    """Register all 52 built-in prompt strategies into ``STRATEGY_REGISTRY``.

    Safe to call repeatedly: strategies already present are skipped unless
    ``replace=True``. Returns the sorted list of all 52 default strategy names.
    """
    for strategy_name, strategy_cls in DEFAULT_STRATEGY_CLASSES.items():
        if strategy_name in STRATEGY_REGISTRY and not replace:
            continue
        register_strategy(strategy_cls, name=strategy_name, replace=True)
    return list(DEFAULT_STRATEGY_NAMES)


__all__ = [
    "DEFAULT_STRATEGY_CLASSES",
    "DEFAULT_STRATEGY_NAMES",
    "register_default_strategies",
]
