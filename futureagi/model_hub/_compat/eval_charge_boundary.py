"""Observe charge-capable calls during one synchronous evaluator execution."""  # noqa: FORMAT

from collections.abc import Callable, Iterator  # noqa: I001
from contextlib import contextmanager
from dataclasses import dataclass

from agentic_eval.core.utils.paid_dispatch import (
    mark_paid_dispatch,
    track_paid_dispatch,
)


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


def run_evaluator(evaluator, params):
    """Adapters with unpaid preflight report dispatch; opaque runs may charge.

    A completed evaluator run is also charge-capable (the per-run fee), even
    if processing the returned response subsequently fails.
    """
    run = evaluator.run
    if getattr(type(evaluator), "paid_call_started", None) is False:
        evaluator.paid_call_started = False
    try:
        result = run(**params)
    except BaseException:
        if getattr(evaluator, "paid_call_started", True) is not False:
            mark_paid_dispatch()
        raise
    mark_paid_dispatch()
    return result
