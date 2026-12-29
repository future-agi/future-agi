"""Redis for code that a request waits for.

A Redis that takes connections and does not answer must not hold a request. A
command here waits for a short time only, and after two such waits one after the other
the client does not ask again for a moment: a request asks several times, and the waits
would add up. One slow moment alone does not stop the others, however many asked in it.
The caller gets ``redis.TimeoutError``, and does what it does without Redis.
"""

from __future__ import annotations

import threading
import time
from typing import Any, cast

import redis
from django.conf import settings
from redis.backoff import NoBackoff
from redis.retry import Retry

# So long nothing is asked after so many waits in a row without an answer. Long enough
# for the other commands of a request, short enough that they work again at once when
# Redis is back.
SILENCE_SECONDS = 1.0
WAITS_IN_A_ROW = 2

_ALWAYS_BLOCKING_COMMANDS = frozenset(
    {
        "BLPOP",
        "BRPOP",
        "BRPOPLPUSH",
        "BLMOVE",
        "BLMPOP",
        "BZPOPMIN",
        "BZPOPMAX",
        "BZMPOP",
        "WAIT",
        "WAITAOF",
    }
)
_OPTIONAL_BLOCK_COMMANDS = frozenset({"XREAD", "XREADGROUP"})

_answers_requests = False


def _token_upper(token: Any) -> str:
    if isinstance(token, (bytes, bytearray)):
        return token.decode("ascii", errors="ignore").upper()
    if isinstance(token, str):
        return token.upper()
    return ""


def _is_blocking_command(args: tuple[Any, ...]) -> bool:
    """Return True only when the Redis command itself blocks waiting on events."""
    if not args:
        return False
    cmd = _token_upper(args[0])
    if cmd in _ALWAYS_BLOCKING_COMMANDS:
        return True
    if cmd in _OPTIONAL_BLOCK_COMMANDS:
        return any(_token_upper(arg) == "BLOCK" for arg in args[1:])
    return False


def this_process_answers_requests() -> None:
    """Called where the web server loads the application. Background workers and
    commands do not call it: nobody waits for them, and a counter that was raised
    without an answer in time would be raised once more."""
    global _answers_requests  # noqa: PLW0603 - a process is a web server or it is not
    _answers_requests = True


def answers_requests() -> bool:
    return _answers_requests


def time_limits() -> dict[str, Any]:
    return {
        "socket_connect_timeout": getattr(
            settings, "REDIS_CACHE_SOCKET_CONNECT_TIMEOUT_SECONDS", 1.0
        ),
        "socket_timeout": getattr(settings, "REDIS_CACHE_SOCKET_TIMEOUT_SECONDS", 1.0),
        # A broken connection is made once more. A silent one is not asked again:
        # the command may have been done.
        "retry": Retry(NoBackoff(), 1, supported_errors=(redis.ConnectionError,)),
    }


class RequestRedis(redis.Redis):
    """A client that gives up on a silent Redis."""

    _patient: redis.Redis
    _lock: threading.Lock
    _silent_until = 0.0
    _waits = 0
    _last_wait_ended = 0.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._lock = threading.Lock()

    @classmethod
    def at(cls, url: str) -> RequestRedis:
        client = cast(RequestRedis, cls.from_url(url, decode_responses=True))
        # Options in the URL replace arguments, so the limits are set after it is read.
        client.connection_pool.connection_kwargs.update(time_limits())
        # For commands that say themselves how long they wait.
        client._patient = redis.Redis.from_url(url, decode_responses=True)
        return client

    def execute_command(self, *args: Any, **options: Any) -> Any:
        if _is_blocking_command(args):
            return self._patient.execute_command(*args, **options)
        begun = time.monotonic()
        with self._lock:
            silent_until = self._silent_until
        if begun < silent_until:
            raise redis.TimeoutError("Redis gave no answer a moment ago")
        try:
            answer = super().execute_command(*args, **options)
        except redis.TimeoutError:
            self._gave_no_answer(begun)
            raise
        with self._lock:
            self._waits = 0
        return answer

    def _gave_no_answer(self, begun: float) -> None:
        with self._lock:
            # Those who asked at the same time waited in the same moment: it counts once.
            if begun < self._last_wait_ended:
                return
            self._last_wait_ended = time.monotonic()
            self._waits += 1
            if self._waits >= WAITS_IN_A_ROW:
                # Without an answer the next wait is enough for the next pause.
                self._waits = WAITS_IN_A_ROW - 1
                self._silent_until = self._last_wait_ended + SILENCE_SECONDS
