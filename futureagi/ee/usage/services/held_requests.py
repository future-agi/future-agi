"""The gateway requests that were let in and are not counted yet.

An organization can set a limit at which its gateway requests pause. A request is
counted from its log, some seconds after its answer, and the pause comes then. Until
then the gateway keeps a place for the request (``internal/plugins/quota/places.go``)
and lets in no more requests than the limit has left.

A place is freed here when the request does not count. When it counts, the usage event
takes its id along, and the billing service frees the place in the step in which it
raises the counter. A place that nobody frees ends by itself.

An organization without such a limit has no places.
"""

from __future__ import annotations

import functools
from collections.abc import Iterable

import redis
import structlog
from django.conf import settings

logger = structlog.get_logger(__name__)

SCOPE = "gateway_requests"
# The logs wait for this, and the count of their requests comes after it.
TIMEOUT_SECONDS = 1
# The property of a usage event that names the requests whose places it ends.
EVENT_PROPERTY = "held_requests"


def pause_at_key(org_id: str) -> str:
    """Where the billing service tells the gateway at how many requests it pauses."""
    return f"pause_at:{org_id}:{SCOPE}"


def places_key(org_id: str) -> str:
    """A sorted set: request id, and when its place ends (Unix ms)."""
    return f"held:{org_id}:{SCOPE}"


@functools.cache
def _redis() -> redis.Redis:
    return redis.Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=TIMEOUT_SECONDS,
        socket_timeout=TIMEOUT_SECONDS,
    )


def settle(org_id: str, *, logged: Iterable[str], counted: Iterable[str]) -> list[str]:
    """Free the places of the logged requests that do not count.

    Returns those of the counted ones that hold a place, for ``EVENT_PROPERTY``.
    Never raises: the requests are counted whatever becomes of their places.
    """
    try:
        ids = [request_id for request_id in dict.fromkeys(logged) if request_id]
        key = places_key(org_id)
        client = _redis()
        if not ids or not client.exists(key):
            return []
        with client.pipeline(transaction=False) as pipe:
            for request_id in ids:
                pipe.zscore(key, request_id)
            ends = pipe.execute()
        held = {i for i, end in zip(ids, ends, strict=True) if end is not None}
        used = held.intersection(counted)
        if held - used:
            client.zrem(key, *(held - used))
        return [request_id for request_id in ids if request_id in used]
    except Exception:  # noqa: BLE001 - the places end by themselves
        logger.warning("held_requests_not_settled", org_id=org_id, exc_info=True)
        return []
