"""One wall-clock budget shared by every phase of a request's reads.

Standard library only, so the storage clients can import it anywhere.
"""

from __future__ import annotations

import time
from dataclasses import dataclass


class ReadDeadlineExceeded(TimeoutError):
    """A request-owned read pipeline exhausted its single wall deadline."""


@dataclass(frozen=True)
class ReadDeadline:
    """One monotonic wall budget shared by every phase of an API read."""

    total_ms: int
    started: float
    # Read only by the ClickHouse query service, which asks the server to stop
    # at the deadline when it is set. The TrajectDB client always stops there.
    enforce_on_server: bool = False

    @classmethod
    def start(cls, total_ms: int, *, enforce_on_server: bool = False) -> ReadDeadline:
        if total_ms <= 0:
            raise ValueError("read deadline must be positive")
        return cls(
            total_ms=int(total_ms),
            started=time.monotonic(),
            enforce_on_server=enforce_on_server,
        )

    def elapsed_ms(self) -> float:
        return (time.monotonic() - self.started) * 1000

    def remaining_ms(self, cap_ms: int | None = None, *, floor_ms: int = 25) -> int:
        remaining = int(self.total_ms - self.elapsed_ms())
        if remaining < floor_ms:
            raise ReadDeadlineExceeded("read deadline exceeded")
        if cap_ms is None:
            return remaining
        if cap_ms <= 0:
            raise ValueError("read timeout cap must be positive")
        return min(int(cap_ms), remaining)
