"""Redis for code that a request waits for.

A Redis that takes connections and does not answer must not hold a request. A
command here waits for a short time only, and after one such wait the client does
not ask again for a moment: a request asks several times, and the waits would add
up. The caller gets ``redis.TimeoutError``, and does what it does without Redis.
"""

from __future__ import annotations

import time
from typing import Any

import redis
from django.conf import settings
from redis.backoff import NoBackoff
from redis.retry import Retry

# So long nothing is asked after a wait without an answer.
SILENCE_SECONDS = 3.0

_answers_requests = False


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

    _silent_until = 0.0

    @classmethod
    def at(cls, url: str) -> RequestRedis:
        client = cls.from_url(url, decode_responses=True)
        # Options in the URL replace arguments, so the limits are set after it is read.
        client.connection_pool.connection_kwargs.update(time_limits())
        # For commands that say themselves how long they wait.
        client._patient = redis.Redis.from_url(url, decode_responses=True)
        return client

    def execute_command(self, *args: Any, **options: Any) -> Any:
        if b"BLOCK" in args or "BLOCK" in args:
            return self._patient.execute_command(*args, **options)
        if time.monotonic() < self._silent_until:
            raise redis.TimeoutError("Redis gave no answer a moment ago")
        try:
            return super().execute_command(*args, **options)
        except redis.TimeoutError:
            self._silent_until = time.monotonic() + SILENCE_SECONDS
            raise
