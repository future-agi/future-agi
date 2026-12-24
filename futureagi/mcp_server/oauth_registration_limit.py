"""Limits on MCP OAuth dynamic client registration (``POST /register``).

Registration is anonymous by design (RFC 7591), so it is limited per source
address and in total per window. The source is the address the API's usual
client-address resolution gives (``accounts.authentication.get_client_ip``).
Its short keyed digest is recorded with each client the request registers; the
first account that exchanges a code for the client is recorded as its owner
(``mcp_server.oauth_provider``).
"""

import hashlib
import hmac
import json
import math
import time
from types import SimpleNamespace
from typing import cast

import structlog
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache

from mcp_server.oauth_provider import registration_source

WINDOW_SECONDS = 3600
PER_SOURCE_LIMIT = 10
TOTAL_LIMIT = 300

logger = structlog.get_logger(__name__)

_SOURCE_KEY = "mcp_oauth_register_source:"
_TOTAL_KEY = "mcp_oauth_register_total"
# Beside each counter: the time its window ends.
_ENDS_SUFFIX = ":ends_at"
_TAKE_MAX_ATTEMPTS = 3


def _clock() -> float:
    return time.time()


def _keyed_digest(purpose: str, value: str) -> str:
    """Return a 16-character domain-separated HMAC-SHA256 digest."""
    # SECRET_KEY may be str or bytes; django-stubs types it as str.
    secret = cast("str | bytes", settings.SECRET_KEY)
    key = secret if isinstance(secret, bytes) else secret.encode()
    message = f"{purpose}:{value}".encode()
    return hmac.digest(key, message, hashlib.sha256).hex()[:16]


def _source_hash(scope) -> str:
    from accounts.authentication import get_client_ip

    headers = {
        name.decode("latin-1").lower(): value.decode("latin-1")
        for name, value in scope.get("headers") or []
    }
    client = scope.get("client") or ("", 0)
    meta = {"REMOTE_ADDR": client[0] or ""}
    if "x-forwarded-for" in headers:
        meta["HTTP_X_FORWARDED_FOR"] = headers["x-forwarded-for"]
    address, _ = get_client_ip(SimpleNamespace(META=meta))
    return _keyed_digest("mcp_oauth_register_source", str(address))


def _start_window(key: str, now: float) -> None:
    cache.set(f"{key}{_ENDS_SUFFIX}", now + WINDOW_SECONDS, WINDOW_SECONDS)


def _take(key: str, limit: int) -> bool:
    now = _clock()
    ends_at = cache.get(f"{key}{_ENDS_SUFFIX}")
    if ends_at is not None and ends_at <= now:
        # The window is over even if its entries have not expired yet.
        cache.delete_many([key, f"{key}{_ENDS_SUFFIX}"])
    for _ in range(_TAKE_MAX_ATTEMPTS):
        if cache.add(key, 1, WINDOW_SECONDS):
            _start_window(key, now)
            return 1 <= limit
        try:
            count = cache.incr(key)
        except ValueError:
            # The window expired between add and incr; retry so only the
            # caller that creates the replacement counter claims count one.
            continue
        return count <= limit
    logger.warning(
        "mcp_oauth_registration_counter_unavailable",
        bucket="total" if key == _TOTAL_KEY else "source",
    )
    return False


def retry_after(source: str) -> int:
    """Whole seconds until a registration from ``source`` can be admitted: the
    latest window end among the buckets that are used up, at least one."""
    now = _clock()
    waits = []
    for key, limit in (
        (f"{_SOURCE_KEY}{source}", PER_SOURCE_LIMIT),
        (_TOTAL_KEY, TOTAL_LIMIT),
    ):
        if (cache.get(key) or 0) < limit:
            continue
        ends_at = cache.get(f"{key}{_ENDS_SUFFIX}")
        # A window with no recorded end is assumed to have just started.
        waits.append(WINDOW_SECONDS if ends_at is None else ends_at - now)
    return max(1, math.ceil(max(waits, default=WINDOW_SECONDS)))


def admit(source: str) -> bool:
    """Count one registration attempt; False once a limit is reached."""
    if not _take(f"{_SOURCE_KEY}{source}", PER_SOURCE_LIMIT):
        logger.warning("mcp_oauth_registration_limited", limit="source", source=source)
        return False
    if not _take(_TOTAL_KEY, TOTAL_LIMIT):
        # New MCP clients cannot register anywhere until the window ends.
        logger.error("mcp_oauth_registration_limited", limit="total", source=source)
        return False
    return True


_REFUSED = json.dumps(
    {
        "error": "too_many_requests",
        "error_description": "Too many client registrations; try again later.",
    }
).encode()


class RegistrationLimit:
    """ASGI wrapper that limits ``POST /register`` and passes everything else."""

    def __init__(self, app):
        self.app = app

    @property
    def routes(self):
        return self.app.routes

    async def __call__(self, scope, receive, send):
        if not (
            scope.get("type") == "http"
            and scope.get("method") == "POST"
            and scope.get("path") == "/register"
        ):
            await self.app(scope, receive, send)
            return
        source = await sync_to_async(_source_hash)(scope)
        if not await sync_to_async(admit)(source):
            wait = await sync_to_async(retry_after)(source)
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"retry-after", str(wait).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": _REFUSED})
            return
        token = registration_source.set(source)
        try:
            await self.app(scope, receive, send)
        finally:
            registration_source.reset(token)
