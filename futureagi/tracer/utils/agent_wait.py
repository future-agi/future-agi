"""How many agent calls of this process may wait for a running query at once.

A waiting call keeps its thread, and the in-app agent and the MCP server have few
of them, so waits without a limit would hold up every other tool.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import BoundedSemaphore

MAX_WAITING_CALLS = 4

_places = BoundedSemaphore(MAX_WAITING_CALLS)


@contextmanager
def place_to_wait() -> Iterator[bool]:
    """Whether this call may wait; False at once when enough others already do."""
    free = _places.acquire(blocking=False)
    try:
        yield free
    finally:
        if free:
            _places.release()
