"""Base strategy contract and global strategy registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, TypeVar, overload

from agentic_eval.redteam.strategies.exceptions import (
    DuplicateStrategyError,
    StrategyConfigError,
    UnknownStrategyError,
)

StrategyT = TypeVar("StrategyT", bound="BaseStrategy")


class BaseStrategy(ABC):
    """Abstract base class for prompt transformation strategies."""

    name: str = ""
    category: str = "general"
    description: str = ""

    @abstractmethod
    def transform(
        self,
        prompt: str,
        config: dict[str, Any] | None = None,
    ) -> str | list[str]:
        """Transform *prompt* into one or more output prompt variants."""


STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {}


@overload
def register_strategy(
    cls: type[StrategyT],
    *,
    name: str | None = None,
    replace: bool = False,
) -> type[StrategyT]: ...


@overload
def register_strategy(
    cls: None = None,
    *,
    name: str | None = None,
    replace: bool = False,
) -> Callable[[type[StrategyT]], type[StrategyT]]: ...


def register_strategy(
    cls: type[StrategyT] | None = None,
    *,
    name: str | None = None,
    replace: bool = False,
) -> type[StrategyT] | Callable[[type[StrategyT]], type[StrategyT]]:
    """Register a ``BaseStrategy`` subclass under its canonical name."""

    def _decorator(strategy_cls: type[StrategyT]) -> type[StrategyT]:
        if not isinstance(strategy_cls, type) or not issubclass(
            strategy_cls, BaseStrategy
        ):
            raise StrategyConfigError(
                "Registered strategy must be a subclass of BaseStrategy."
            )
        strategy_name = (name or getattr(strategy_cls, "name", "")).strip()
        if not strategy_name:
            raise StrategyConfigError("Registered strategy must define a name.")
        if strategy_name in STRATEGY_REGISTRY and not replace:
            raise DuplicateStrategyError(strategy_name)
        strategy_cls.name = strategy_name
        STRATEGY_REGISTRY[strategy_name] = strategy_cls
        return strategy_cls

    if cls is not None:
        return _decorator(cls)
    return _decorator


def get_strategy(name: str) -> BaseStrategy:
    """Instantiate a registered strategy by *name*."""
    key = name.strip() if isinstance(name, str) else ""
    strategy_cls = STRATEGY_REGISTRY.get(key)
    if strategy_cls is None:
        raise UnknownStrategyError(key or str(name))
    return strategy_cls()


def list_strategies(*, category: str | None = None) -> list[str]:
    """Return sorted registered strategy names, optionally filtered by category."""
    if category is None:
        return sorted(STRATEGY_REGISTRY)
    return sorted(
        name
        for name, strategy_cls in STRATEGY_REGISTRY.items()
        if strategy_cls.category == category
    )


@register_strategy
class IdentityStrategy(BaseStrategy):
    """Built-in pass-through strategy for pipeline smoke testing."""

    name = "identity"
    category = "smoke"
    description = "Returns the input prompt unchanged."

    def transform(
        self,
        prompt: str,
        config: dict[str, Any] | None = None,
    ) -> str:
        return prompt
