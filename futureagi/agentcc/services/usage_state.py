"""Lets the gateway check that it reads usage pauses where this platform writes them.

The gateway refuses an organization whose usage is paused. It has to read that in
the Redis database this platform writes to (settings.REDIS_URL), which is not
always the one the gateway keeps its own state in. A gateway that reads another
one finds no pause and cannot tell. So a random mark is kept in this Redis and
sent along with the org configs: a gateway that does not find the mark says so in
its log and on /readyz (agentcc-gateway cmd/agentcc/wiring_usage_state.go).
"""

import functools
import secrets

import redis
import structlog
from django.conf import settings
from redis.backoff import NoBackoff
from redis.retry import Retry

logger = structlog.get_logger(__name__)

HEADER = "X-Agentcc-Usage-State-Mark"
MARK_KEY = "usage_state:mark"
TIMEOUT_SECONDS = 1


@functools.cache
def _redis() -> redis.Redis:
    """A client that gives up soon: the gateway waits for its org configs."""
    return redis.Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=TIMEOUT_SECONDS,
        socket_timeout=TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0),
    )


def usage_state_mark() -> str | None:
    """The mark, or None where no usage is counted or Redis does not answer."""
    if not settings.USAGE_EVENTS_ENABLED:
        return None
    try:
        client = _redis()
        # Every worker and every replica sends the mark that the first one made.
        client.set(MARK_KEY, secrets.token_hex(16), nx=True)
        return client.get(MARK_KEY)
    except (redis.RedisError, OSError, ValueError) as error:
        logger.warning("usage_state_mark_failed", error=type(error).__name__)
        return None
