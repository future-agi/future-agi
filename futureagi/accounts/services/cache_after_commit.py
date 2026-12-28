"""What the cache is told after the database has committed.

The change stands then, so a cache that does not answer must not turn it into an
error. Nothing may rest on these steps alone: a retired token is refused by its row,
and a sign-in that waits for its second factor by the password it was begun with.
"""

from collections.abc import Callable

import structlog
from redis.exceptions import RedisError

from accounts.authentication import (
    _CACHE_UNAVAILABLE_ERRORS,
    _cache_transport_category,
    _cache_unavailable_metadata,
)

logger = structlog.get_logger(__name__)

# What a cache raises, whether it is away or refuses the command.
_CACHE_ERRORS = (*_CACHE_UNAVAILABLE_ERRORS, RedisError, OSError, RuntimeError)


def cache_after_commit(component: str, *steps: Callable[[], object]) -> bool:
    """Run ``steps`` in their order and stop at the first one the cache fails.

    One failed step is enough: each further one could wait for the time limit
    again. Returns whether all of them ran."""
    for number, step in enumerate(steps):
        try:
            step()
        except _CACHE_ERRORS as exc:
            # A cache that is away is a warning; one that answers with an error
            # needs somebody to look at it.
            log = (
                logger.error
                if _cache_transport_category(exc) is None
                else logger.warning
            )
            log(
                "cache_failed_after_commit",
                component=component,
                steps_left=len(steps) - number,
                error_type=type(exc).__name__,
                **_cache_unavailable_metadata(exc),
            )
            return False
    return True
