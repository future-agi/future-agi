"""Observe charge-capable calls during one synchronous evaluator execution."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

try:
    from agentic_eval.core.utils.paid_dispatch import (
        mark_paid_dispatch,
        track_paid_dispatch,
    )
except ImportError:

    def mark_paid_dispatch(*_args, **_kwargs) -> None:
        return None

    @contextmanager
    def track_paid_dispatch(_attempt=None) -> Iterator[None]:
        yield


@dataclass
class _Attempt:
    paid_call_started: bool = False


@contextmanager
def on_paid_call_failure(record_unknown: Callable[[], None]) -> Iterator[None]:
    attempt = _Attempt()
    with track_paid_dispatch(attempt):
        try:
            yield
        except BaseException:
            if attempt.paid_call_started:
                record_unknown()
            raise


__all__ = ["mark_paid_dispatch", "on_paid_call_failure", "track_paid_dispatch"]
