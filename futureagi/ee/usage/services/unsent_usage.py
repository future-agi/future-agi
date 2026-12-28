"""Usage that Redis did not take, kept in this process and sent again.

Only usage that is counted once, however often it is reported, belongs here: see
``emit``. It carries the time of its use, so it is counted in the right month when
it arrives late. What is still here when the process ends is
lost, and is reported, and so is what is being sent for the first time just then:
Redis can take seconds to refuse, or not answer at all.
"""

from __future__ import annotations

import atexit
import os
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Self

import structlog

from tfc.logging.sentry import capture_message

logger = structlog.get_logger(__name__)

MAX_KEPT = 10_000
FIRST_WAIT_SECONDS = 1.0
LONGEST_WAIT_SECONDS = 5.0
EXIT_WAIT_SECONDS = 2.0


@dataclass(frozen=True)
class Unsent:
    """One report of usage: how it is sent, and what is lost if it never is.

    ``send`` is called until it does not raise, so doing it twice has to be safe.
    """

    org_id: str
    event_type: str
    amount: float
    send: Callable[[], object]


class UnsentUsage:
    """A bounded queue and the one thread that empties it."""

    def __init__(
        self,
        *,
        max_kept: int = MAX_KEPT,
        first_wait: float = FIRST_WAIT_SECONDS,
        longest_wait: float = LONGEST_WAIT_SECONDS,
    ) -> None:
        self._max_kept = max_kept
        self._first_wait = first_wait
        self._longest_wait = longest_wait
        self.forget()

    @classmethod
    def of_this_process(cls) -> Self:
        """The queue of a process: closed at its end, empty in a forked child,
        because the parent sends its own."""
        unsent = cls()
        atexit.register(unsent.close)
        os.register_at_fork(after_in_child=unsent.forget)
        return unsent

    def forget(self) -> None:
        """Start empty."""
        self._lock = threading.Lock()
        self._waiting: deque[Unsent] = deque()
        self._first_tries: set[Unsent] = set()
        self._first_tries_done = threading.Condition(self._lock)
        self._closing = threading.Event()
        self._thread: threading.Thread | None = None

    @contextmanager
    def first_try(self, usage: Unsent) -> Iterator[None]:
        """The caller sends ``usage`` itself in here, and keeps it when that fails.
        Until one of the two is done, the end of the process knows of it."""
        with self._lock:
            self._first_tries.add(usage)
        try:
            yield
        finally:
            with self._lock:
                self._first_tries.discard(usage)
                self._first_tries_done.notify_all()

    def keep(self, usage: Unsent) -> bool:
        """Keep it until Redis takes it. False when the queue is full, or closed
        because the process ends."""
        with self._lock:
            if self._closing.is_set() or len(self._waiting) >= self._max_kept:
                return False
            self._waiting.append(usage)
            if self._thread is None:
                thread = threading.Thread(
                    target=self._run,
                    args=(self._waiting, self._lock, self._closing),
                    name="unsent-usage",
                    daemon=True,
                )
                try:
                    thread.start()
                except RuntimeError:  # no thread to be had; the next one tries again
                    logger.warning("unsent_usage_thread_not_started")
                else:
                    self._thread = thread
        return True

    def _run(
        self,
        waiting: deque[Unsent],
        lock: threading.Lock,
        closing: threading.Event,
    ) -> None:
        wait = self._first_wait
        sent = 0
        while True:
            closing.wait(wait)
            while True:
                # Only this thread takes anything out, so the first stays the first.
                with lock:
                    usage = waiting[0] if waiting else None
                    if usage is None:
                        self._thread = None
                if usage is None:
                    logger.info("unsent_usage_sent", events=sent)
                    return
                try:
                    usage.send()
                except Exception:  # noqa: BLE001 - whatever it is, the usage stays
                    # Another one is first next time: one that cannot be sent
                    # must not hold up the rest.
                    with lock:
                        waiting.rotate(-1)
                    break
                with lock:
                    waiting.popleft()
                sent += 1
                wait = self._first_wait
            if closing.is_set():
                return
            wait = min(wait * 2, self._longest_wait)

    def close(self) -> None:
        """The process ends: one more try, then report what is lost."""
        self._closing.set()
        end = time.monotonic() + EXIT_WAIT_SECONDS
        thread = self._thread
        if thread is not None:
            thread.join(EXIT_WAIT_SECONDS)
        with self._lock:
            self._first_tries_done.wait_for(
                lambda: not self._first_tries, max(0, end - time.monotonic())
            )
            # One whose first try has just failed can be in both.
            lost = list(dict.fromkeys([*self._waiting, *self._first_tries]))
            self._waiting.clear()
            self._first_tries.clear()
        if not lost:
            return
        totals: dict[tuple[str, str], float] = defaultdict(float)
        for usage in lost:
            totals[(usage.org_id, usage.event_type)] += usage.amount
        report = [
            {"org_id": org_id, "event_type": event_type, "amount": amount}
            for (org_id, event_type), amount in totals.items()
        ]
        logger.error("unsent_usage_lost_at_exit", events=len(lost), lost=report)
        capture_message(
            "unsent_usage_lost_at_exit",
            level="error",
            tags={"alarm": "emit_failed_total"},
            context={"billing": {"events": len(lost), "lost": report}},
        )
