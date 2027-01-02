"""Carry the SDK guardrail deadline across synchronous evaluator calls."""

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agentic_eval.core_evals.fi_utils.exceptions import UpstreamUnavailableError

DEFAULT_PROTECT_TIMEOUT_SECONDS = 20.0


def positive_timeout_seconds(name: str, default: float) -> float:
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    try:
        raw = getattr(settings, name, None)
        if isinstance(raw, bool) or raw is None:
            return default
        value = float(raw)
    except (ImproperlyConfigured, TypeError, ValueError, OverflowError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def protect_timeout_seconds() -> float:
    return positive_timeout_seconds(
        "PROTECT_TIMEOUT_SECONDS", DEFAULT_PROTECT_TIMEOUT_SECONDS
    )


@dataclass(frozen=True)
class ProtectDeadline:
    """Absolute cutoff for one rule, including setup, retries and backoff."""

    expires_at: float
    request_deadline: float

    @classmethod
    def for_check(cls, request_deadline: float) -> "ProtectDeadline":
        now = time.monotonic()
        if now >= request_deadline:
            raise UpstreamUnavailableError("Evaluation request timed out")
        check_deadline = now + protect_timeout_seconds()
        return cls(min(check_deadline, request_deadline), request_deadline)

    def timeout_is_request_wide(self) -> bool:
        # A gateway may report the shorter timeout just before the local cutoff.
        return (
            self.expires_at == self.request_deadline
            or time.monotonic() >= self.request_deadline
        )

    def remaining(self) -> float:
        now = time.monotonic()
        if now >= self.request_deadline:
            raise UpstreamUnavailableError("Evaluation request timed out")
        if now >= self.expires_at:
            raise TimeoutError("Protect check timed out")
        return self.expires_at - now


current_protect_deadline: ContextVar[ProtectDeadline | None] = ContextVar(
    "current_protect_deadline", default=None
)


@contextmanager
def protect_deadline_scope(deadline: ProtectDeadline | None) -> Iterator[None]:
    # A nested evaluation must see its own budget, even when it has none.
    if deadline is not None:
        deadline.remaining()
    token = current_protect_deadline.set(deadline)
    try:
        yield
    except TimeoutError as exc:
        if deadline is not None and deadline.timeout_is_request_wide():
            raise UpstreamUnavailableError("Evaluation request timed out") from exc
        raise
    finally:
        current_protect_deadline.reset(token)
