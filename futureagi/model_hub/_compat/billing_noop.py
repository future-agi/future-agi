"""Pass-through compatibility adapter when credit-ledger billing is decoupled.

Keeps non-billing Datasets & Experiments execution paths functional without
introducing credit holds, billing ledger writes, or pricing changes.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

PAYER_CREDITS = "credits"
PURPOSE_EXPERIMENT_PROMPT = "experiment_prompt"
PURPOSE_PROMPT_PLAYGROUND = "prompt_playground"
PURPOSE_LEGACY_OPTIMIZER = "legacy_optimizer"


class ManagedCreditRefusal(Exception):
    """Base exception type for managed credit refusals (never raised by noop)."""


class ManagedCallRefusal(ManagedCreditRefusal):
    """Managed call refusal base type."""


class CreditHoldMissingError(ManagedCallRefusal):
    """Raised if a managed hold is required without active ledger."""


class ManagedRowLimitsUnavailableError(ManagedCallRefusal, ValueError):
    """Typed refusal for unavailable row limits."""


class ManagedRowLimitsUnsupportedModelError(ManagedCallRefusal, ValueError):
    """Typed refusal for unsupported model row limits."""


@dataclass
class _NoopRoute:
    provider: str | None = None
    route: Any = None


@dataclass
class _NoopMeter:
    metered: bool = False
    route: _NoopRoute = field(default_factory=_NoopRoute)


def call_meter(*args: Any, **kwargs: Any) -> _NoopMeter:
    return _NoopMeter()


def require_single_billing_path(*args: Any, **kwargs: Any) -> None:
    return None


def run_metered(
    meter: Any,
    fn: Callable[[], Any],
    *args: Any,
    **kwargs: Any,
) -> tuple[Any, None]:
    return fn(), None


async def arun_metered(
    meter: Any,
    fn: Callable[[], Awaitable[Any]],
    *args: Any,
    **kwargs: Any,
) -> tuple[Any, None]:
    return await fn(), None


def observe_value_info(*args: Any, **kwargs: Any) -> None:
    return None


def is_managed_refusal(exc: BaseException) -> bool:
    return isinstance(exc, ManagedCreditRefusal)


def is_terminal_refusal(exc: BaseException) -> bool:
    return isinstance(
        exc, (ManagedRowLimitsUnavailableError, ManagedRowLimitsUnsupportedModelError)
    )


def refusal_cell_info(exc: BaseException) -> dict[str, Any]:
    return {"reason": str(exc)}


def refusal_activity_error(exc: BaseException) -> dict[str, str]:
    return {"message": str(exc), "type": type(exc).__name__}


def bind_tenancy(*args: Any, **kwargs: Any) -> None:
    return None


def route_operation(purpose: str = "") -> str:
    return purpose


def refuse_legacy_managed_optimizer(*args: Any, **kwargs: Any) -> None:
    return None


@contextmanager
def settlement_sink():
    yield []


@contextmanager
def unmetered_surface(_surface: str = ""):
    yield


def current_managed_call() -> None:
    return None


def require_managed_hold(*args: Any, **kwargs: Any) -> None:
    return None


def mark_gateway_sent(*args: Any, **kwargs: Any) -> None:
    return None


def note_gateway_response(*args: Any, **kwargs: Any) -> None:
    return None


def note_gateway_billed_cost(*args: Any, **kwargs: Any) -> None:
    return None


def note_gateway_failure(*args: Any, **kwargs: Any) -> None:
    return None
