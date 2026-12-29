"""Let model transports report dispatch to the current synchronous eval attempt.

The owner is a per-execution object, not a process-wide flag. A worker that
inherits or explicitly binds the same owner reports into the same attempt.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol


class DispatchOwner(Protocol):
    paid_call_started: bool


_owner: ContextVar[DispatchOwner | None] = ContextVar(
    "eval_dispatch_owner", default=None
)


@contextmanager
def track_paid_dispatch(owner: DispatchOwner) -> Iterator[None]:
    token = _owner.set(owner)
    try:
        yield
    finally:
        _owner.reset(token)


def dispatch_worker(function):
    """Carry only the dispatch owner into a worker, not other request context."""
    owner = _owner.get()
    if owner is None:
        return function

    def run(*args, **kwargs):
        with track_paid_dispatch(owner):
            return function(*args, **kwargs)

    return run


def mark_paid_dispatch() -> None:
    owner = _owner.get()
    if owner is not None:
        owner.paid_call_started = True
