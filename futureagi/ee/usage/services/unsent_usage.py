"""Usage events that Redis did not take, kept in this process and sent again.

Sending an event twice is safe: the consumer counts an event_id once. An event
carries the time of its use, so it is counted in the right month when it arrives
late. What is still here when the process ends is lost, and is reported.
"""

from __future__ import annotations

import atexit
import os
import threading
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Self

import structlog

from tfc.logging.sentry import capture_message

logger = structlog.get_logger(__name__)

MAX_KEPT = 10_000
FIRST_WAIT_SECONDS = 1.0
LONGEST_WAIT_SECONDS = 5.0
EXIT_WAIT_SECONDS = 2.0


class UnsentUsage:
    """A bounded queue and the one thread that empties it, oldest event first."""

    def __init__(
        self,
        send: Callable[[dict[str, str]], object],
        *,
        max_kept: int = MAX_KEPT,
        first_wait: float = FIRST_WAIT_SECONDS,
        longest_wait: float = LONGEST_WAIT_SECONDS,
    ) -> None:
        self.send = send
        self._max_kept = max_kept
        self._first_wait = first_wait
        self._longest_wait = longest_wait
        self.forget()

    @classmethod
    def of_this_process(cls, send: Callable[[dict[str, str]], object]) -> Self:
        """The queue of a process: closed at its end, empty in a forked child,
        because the parent sends its own events."""
        unsent = cls(send)
        atexit.register(unsent.close)
        os.register_at_fork(after_in_child=unsent.forget)
        return unsent

    def forget(self) -> None:
        """Start empty."""
        self._lock = threading.Lock()
        self._events: deque[dict[str, str]] = deque()
        self._closing = threading.Event()
        self._thread: threading.Thread | None = None

    def keep(self, fields: dict[str, str]) -> bool:
        """Keep an event until Redis takes it. False when the queue is full."""
        with self._lock:
            if len(self._events) >= self._max_kept:
                return False
            self._events.append(fields)
            if self._thread is None:
                thread = threading.Thread(
                    target=self._run,
                    args=(self._events, self._lock, self._closing),
                    name="unsent-usage",
                    daemon=True,
                )
                try:
                    thread.start()
                except RuntimeError:  # no thread to be had; the next event tries again
                    logger.warning("unsent_usage_thread_not_started")
                else:
                    self._thread = thread
        return True

    def _run(
        self,
        events: deque[dict[str, str]],
        lock: threading.Lock,
        closing: threading.Event,
    ) -> None:
        wait = self._first_wait
        sent = 0
        while True:
            closing.wait(wait)
            while True:
                with lock:
                    fields = events[0] if events else None
                    if fields is None:
                        self._thread = None
                if fields is None:
                    logger.info("unsent_usage_sent", events=sent)
                    return
                try:
                    self.send(fields)
                except Exception:  # noqa: BLE001 - whatever it is, the event stays
                    break
                # Only this thread takes events out, so the first is still the one sent.
                with lock:
                    events.popleft()
                sent += 1
                wait = self._first_wait
            if closing.is_set():
                return
            wait = min(wait * 2, self._longest_wait)

    def close(self) -> None:
        """The process ends: one more try, then report what is lost."""
        self._closing.set()
        thread = self._thread
        if thread is not None:
            thread.join(EXIT_WAIT_SECONDS)
        with self._lock:
            lost = list(self._events)
        if not lost:
            return
        totals: dict[tuple[str, str], float] = defaultdict(float)
        for fields in lost:
            totals[(fields["org_id"], fields["event_type"])] += float(fields["amount"])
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
