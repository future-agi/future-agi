"""Reserve authentication work in a shared peer and peer/identity window.

AUTH_SECURITY_IP_LIMIT and AUTH_SECURITY_PAIR_LIMIT default to the existing
hourly limit; AUTH_SECURITY_WINDOW_SECONDS defaults to one hour. All editions
but OSS (which skips admission) require shared Redis unless the gate is
explicitly disabled. LocMemCache is a
single-worker option only for tests or AUTH_SECURITY_ALLOW_LOCAL_FALLBACK.
Rejected requests do not extend the window. Completed sign-ins, refreshes,
sign-in unlocks and marketplace verifications release their own reservation, in
the peer and the pair window alike; successful signup and reset work stays
counted. A failed release is logged and never changes the response. A completed
password reset, once it commits, or a redeemed sign-in unlock clears the sign-in
pair of its email from the peer that completed it; every other key keeps its
count.

The peer budget (every identity from one peer) applies only while
AUTH_TRUSTED_PROXY_CIDRS is set. Without it the peer is the connection address,
which behind a proxy is the proxy's own, shared by every client; the peer and
identity budget still applies. Each route group (sign-in and refresh, sign-in
unlock, signup, password reset, marketplace verify) has a peer budget of its
own, so resets from one address never spend its sign-in and refresh budget.

The identity is the email; a refresh is keyed on its refresh token, a sign-in
unlock on its link token, and a marketplace verification on its marketplace
token. A token reaches a key only as a keyed digest.

Failed sign-ins are counted per peer and email. Each sign-in also reserves one
attempt in the count of its email, shared by every peer, before its password is
checked. Past MAX_LOGIN_ATTEMPTS_PER_ACCOUNT (default three times
MAX_LOGIN_ATTEMPTS) the sign-in is answered as blocked with no password check,
so more peers, at once or one after another, cannot add guesses on one account.
"""

import hashlib
import hmac
import json
import math
import os
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from typing import cast
from urllib.parse import parse_qs
from uuid import uuid4

import redis
import structlog
from django.conf import settings
from django.core.cache import cache, caches
from django.core.cache.backends.locmem import LocMemCache
from django.core.cache.backends.redis import RedisCache
from django.http import JsonResponse
from redis.backoff import NoBackoff
from redis.retry import Retry

from tfc.utils.client_ip import get_auth_peer, trusted_proxies_configured

logger = structlog.get_logger(__name__)

_ROUTES = {
    "/accounts/login/": "signin",
    "/accounts/token/": "signin",
    "/accounts/token/refresh/": "refresh",
    "/accounts/signin-unlock/redeem/": "signin-unlock",
    "/accounts/2fa/verify/totp/": "2fa-verify",
    "/accounts/2fa/verify/recovery/": "2fa-verify",
    "/accounts/2fa/verify/passkey/": "2fa-verify",
    "/accounts/signup/": "signup",
    "/accounts/password-reset-initiate/": "reset",
    "/accounts/aws-marketplace/signup/": "aws-signup",
    "/accounts/aws-marketplace/verify-token/": "aws-verify",
    "/accounts/gcp-marketplace/signup/": "gcp-signup",
    "/accounts/gcp-marketplace/verify-token/": "gcp-verify",
}
# The peer budget each route spends. A group's work never spends another's.
_GROUPS = {
    "signin": "signin",
    "refresh": "signin",
    "2fa-verify": "signin",
    "signin-unlock": "signin-unlock",
    "signup": "signup",
    "aws-signup": "signup",
    "gcp-signup": "signup",
    "reset": "reset",
    "aws-verify": "marketplace-verify",
    "gcp-verify": "marketplace-verify",
}
# Marketplace verify posts carry no email: each is keyed on its token field.
_TOKEN_FIELDS = {
    "aws-verify": "x-amzn-marketplace-token",
    "gcp-verify": "x-gcp-marketplace-token",
}
# JSON routes keyed on a token in the body instead of an email.
_JSON_TOKEN_FIELDS = {"refresh": "refresh", "signin-unlock": "token"}
# Routes whose successes give back their reservation.
_RELEASED_ON_SUCCESS = frozenset(
    {"signin", "refresh", "2fa-verify", "signin-unlock", "aws-verify", "gcp-verify"}
)
_BODY_LIMIT = 64 * 1024
_LOCAL_LOCK = threading.Lock()
_LOCAL_PEER_FAILURES: dict[str, list[float]] = {}
_LOCAL_PEER_MAX_KEYS = 4096
# Set once the skipped peer budget has been logged in this process.
_PEER_BUDGET_LOGGED = threading.Event()
_PEER_BUDGET_LOCK = threading.Lock()
_RESERVE = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local window, member, wait = tonumber(ARGV[1]), ARGV[2], 0
for i, key in ipairs(KEYS) do
    redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
    local count, limit = redis.call('ZCARD', key), tonumber(ARGV[2+i])
    if count >= limit then
        local next = redis.call('ZRANGE', key, count-limit, count-limit, 'WITHSCORES')
        wait = math.max(wait, 1, math.ceil(tonumber(next[2]) + window - now))
    end
end
if wait > 0 then return wait end
for _, key in ipairs(KEYS) do
    redis.call('ZADD', key, now, member)
    redis.call('EXPIRE', key, window)
end
return 0
"""
_RELEASE = "for _, key in ipairs(KEYS) do redis.call('ZREM', key, ARGV[1]) end return 1"
_CLEAR = "for _, key in ipairs(KEYS) do redis.call('DEL', key) end return 1"


def _option(name, default):
    return getattr(settings, name, os.getenv(name, default))


def _flag(name, default):
    value = str(_option(name, default)).lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError("Invalid admission setting")


def _digest(*parts):
    message = json.dumps(parts, separators=(",", ":")).encode()
    # SECRET_KEY may be str or bytes; mypy reads the setting as str.
    secret = cast("str | bytes", settings.SECRET_KEY)
    key = secret if isinstance(secret, bytes) else secret.encode()
    return hmac.digest(key, message, hashlib.sha256).hex()


def _email_identity(email):
    """The email as the sign-in view reads it for its account lookup: stripped,
    then lowercased. Each key then follows the one account that lookup finds."""
    return email.strip().lower()


def login_attempt_keys(email, client_ip):
    identity = _digest("login-failure", client_ip, _email_identity(email))
    return f"login_attempts_v2:{identity}", f"login_block_v2:{identity}"


def account_attempt_keys(email):
    """The failure counter and block of one email, shared by every peer."""
    identity = _digest("account-failure", _email_identity(email))
    return f"account_attempts_v2:{identity}", f"account_block_v2:{identity}"


def account_failure_limit():
    """Failed sign-ins one email takes from all peers together before it is
    blocked. The default stays above MAX_LOGIN_ATTEMPTS, so one peer's
    failures never block the account for the others."""
    default = 3 * max(1, settings.MAX_LOGIN_ATTEMPTS)
    return max(1, int(_option("MAX_LOGIN_ATTEMPTS_PER_ACCOUNT", default)))


def record_login_failure(email, client_ip):
    return _count_failure(login_attempt_keys(email, client_ip)[0])


def record_peer_signin_failure(client_ip):
    """Track failed sign-ins from a source across all target addresses.

    Uses process-local bounded timestamps alongside the shared Redis admission
    window so no extra cache keys pollute the admin blocked-keys inventory.
    """
    digest = _digest("peer-failures", client_ip)
    now = time.monotonic()
    window = max(1, int(_option("AUTH_SECURITY_WINDOW_SECONDS", 3600)))
    with _LOCAL_LOCK:
        cutoff = now - window
        entries = [t for t in _LOCAL_PEER_FAILURES.get(digest, []) if t > cutoff]
        entries.append(now)
        if (
            digest not in _LOCAL_PEER_FAILURES
            and len(_LOCAL_PEER_FAILURES) >= _LOCAL_PEER_MAX_KEYS
        ):
            _LOCAL_PEER_FAILURES.pop(next(iter(_LOCAL_PEER_FAILURES)))
        _LOCAL_PEER_FAILURES[digest] = entries
        return len(entries)


def peer_signin_failure_count(client_ip, *, reserved: bool = False) -> int:
    """Return recent failed sign-in count for this source across addresses."""
    now_mono = time.monotonic()
    window = max(1, int(_option("AUTH_SECURITY_WINDOW_SECONDS", 3600)))
    digest = _digest("peer-failures", client_ip)
    with _LOCAL_LOCK:
        cutoff = now_mono - window
        entries = [t for t in _LOCAL_PEER_FAILURES.get(digest, []) if t > cutoff]
        if entries:
            _LOCAL_PEER_FAILURES[digest] = entries
        else:
            _LOCAL_PEER_FAILURES.pop(digest, None)
        local_count = len(entries)

    shared_count = 0
    if trusted_proxies_configured():
        peer_key = f"{_peer_prefix(client_ip)}:signin"
        try:
            backend = _backend()
            if backend is not None:
                now_wall = time.time()
                raw_count = int(
                    backend.zcount(_store_key(peer_key), now_wall - window, "+inf")
                )
            else:
                with _LOCAL_LOCK:
                    bucket = cache.get(peer_key, {})
                    raw_count = sum(1 for t in bucket.values() if t > now_mono - window)
            shared_count = max(0, raw_count - (1 if reserved else 0))
        except Exception:  # noqa: BLE001 - best-effort signal
            shared_count = 0

    return max(local_count, shared_count)


def reserve_account_attempt(email):
    """Reserve one attempt in the count of the email, shared by every peer,
    before its password is checked, and return the count with it.

    Past account_failure_limit() the attempt is given back at once and None is
    returned: the sign-in is refused with no password check, and the window
    keeps its end. A wrong password keeps the attempt as its failure, a
    verified password deletes the count, and release_account_attempt gives
    back an attempt that ends in neither.
    """
    return _count_failure(account_attempt_keys(email)[0], account_failure_limit())


def release_account_attempt(email):
    """Give back one attempt reserve_account_attempt took. A failed give-back
    is logged and raises nothing: the count still ends with its window."""
    _give_back(account_attempt_keys(email)[0])


def _count_failure(key, limit=None):
    """Add one to the count at ``key`` and return the new count. Past
    ``limit`` the one is given back, None is returned, and the window keeps
    its end."""
    timeout = settings.FAILED_ATTEMPTS_TIMEOUT
    for _ in range(2):
        if cache.add(key, 1, timeout):
            return 1
        try:
            count = cache.incr(key)
        except ValueError:
            # The key expired or a successful login removed it. Never set a
            # replacement count over a competing worker's increment.
            continue
        if limit is not None and count > limit:
            _give_back(key)
            return None
        cache.touch(key, timeout)
        return count
    raise redis.RedisError("Login counter unavailable")


def _give_back(key):
    try:
        cache.decr(key)
    except ValueError:
        # The count expired, or a verified password or a reset deleted it.
        return
    except Exception as exc:  # noqa: BLE001 - store boundary; the window ends it
        logger.warning(
            "login_account_release_failed",
            error_type=type(exc).__name__,
        )


def admission_route(path):
    return _ROUTES.get(path.removeprefix("/api") if path.startswith("/api/") else path)


def _form_value(request, field):
    """The first value of a form field, parsed from the body the way the
    marketplace verify views parse it."""
    try:
        values = parse_qs(request.body.decode("utf-8")).get(field)
    except ValueError:
        return ""
    return values[0] if values else ""


def _identity(request, route):
    if route in _TOKEN_FIELDS:
        # Kept as sent: like a refresh token, it reaches a key only as a digest.
        return _form_value(request, _TOKEN_FIELDS[route])
    content_type = request.content_type or ""
    if content_type == "application/json" or content_type.endswith("+json"):
        try:
            data = json.loads(request.body)
        except (ValueError, RecursionError):
            data = {}
    else:
        data = request.POST
    field = _JSON_TOKEN_FIELDS.get(route, "email")
    value = data.get(field) if isinstance(data, dict) else None
    if not isinstance(value, str):
        return ""
    return value if route in _JSON_TOKEN_FIELDS else _email_identity(value)


@lru_cache(maxsize=8)
def _bounded_connection(pool):
    options = dict(pool.connection_kwargs)
    options.update(
        socket_connect_timeout=2,
        socket_timeout=2,
        retry_on_timeout=False,
        retry=Retry(NoBackoff(), 0),
    )
    return redis.Redis(
        connection_pool=redis.ConnectionPool(
            connection_class=pool.connection_class, **options
        )
    )


def _backend():
    store = caches["default"]
    if isinstance(store, RedisCache):
        # _cache is the client of Django's own RedisCache; its stubs omit it.
        connection = store._cache.get_client(write=True)  # type: ignore[attr-defined]
    elif hasattr(store, "client"):
        connection = store.client.get_client(write=True)
    elif isinstance(store, LocMemCache) and (
        getattr(settings, "TESTING", False)
        or _flag("AUTH_SECURITY_ALLOW_LOCAL_FALLBACK", False)
    ):
        return None
    else:
        raise ValueError("Shared Redis admission state is required")
    return _bounded_connection(connection.connection_pool)


@dataclass
class Reservation:
    keys: tuple
    member: str
    backend: redis.Redis | None
    window: int

    def release(self):
        if self.backend is not None:
            self.backend.eval(_RELEASE, len(self.keys), *self.keys, self.member)
            return
        with _LOCAL_LOCK:
            for key in self.keys:
                items = cache.get(key, {})
                items.pop(self.member, None)
                cache.set(key, items, self.window)


def _peer_is_routable(peer: str | None) -> bool:
    """Whether ``peer`` is a routable client address (handles IPv4, IPv6, and IPv6 /64)."""
    if not peer:
        return False
    import ipaddress

    from tfc.utils.client_ip import _is_routable

    try:
        addr = ipaddress.ip_network(str(peer).strip(), strict=False).network_address
    except ValueError:
        return False
    addr = getattr(addr, "ipv4_mapped", None) or addr
    # A loopback peer is a local proxy or sidecar, never the client itself.
    if addr.is_loopback:
        return False
    return bool(_is_routable(addr))


def _peer_budget_applies(peer: str | None = None):
    """Whether the budget shared by every identity from one peer applies.

    With AUTH_TRUSTED_PROXY_CIDRS set, always True. Without it, a directly
    connected client with a routable address still spends the per-address
    budget, while a private/proxy-like connection address skips it so clients
    behind an unlisted proxy never share one budget.
    """
    if trusted_proxies_configured():
        return True
    with _PEER_BUDGET_LOCK:
        first = not _PEER_BUDGET_LOGGED.is_set()
        _PEER_BUDGET_LOGGED.set()
    if first:
        logger.warning(
            "auth_admission_peer_budget_skipped",
            setting="AUTH_TRUSTED_PROXY_CIDRS",
            reason="setting_unset",
        )
    return _peer_is_routable(peer)


def _peer_prefix(peer):
    """The prefix of each admission key of one peer (get_auth_peer's value)."""
    digest = _digest("peer", peer)
    return f"auth-admission:{{{digest}}}"


def _pair_key(prefix, route, identity):
    """The key of one route and identity from the peer of ``prefix``."""
    return f"{prefix}:{_digest(route, identity)}"


def _store_key(key):
    """The key as the Redis scripts name it: with the prefix and version the
    cache adds to its own keys."""
    return str(cache.make_key(key))


def _reserve(request, route):
    peer = get_auth_peer(request)
    prefix = _peer_prefix(peer)
    # One peer key per route group; the pair key names the route and identity.
    keys: tuple[str, ...] = (
        f"{prefix}:{_GROUPS[route]}",
        _pair_key(prefix, route, _identity(request, route)),
    )
    window = max(1, int(_option("AUTH_SECURITY_WINDOW_SECONDS", 3600)))
    default = getattr(settings, "MAX_LOGIN_ATTEMPTS_PER_HOUR", 10)
    pair = max(1, int(_option("AUTH_SECURITY_PAIR_LIMIT", default)))
    if route == "signin":
        pair = min(pair, max(1, settings.MAX_LOGIN_ATTEMPTS))
    limits: tuple[int, ...] = (
        max(1, int(_option("AUTH_SECURITY_IP_LIMIT", default))),
        pair,
    )
    if not _peer_budget_applies(peer):
        # Keep only the peer and identity budget.
        keys, limits = keys[1:], limits[1:]
    backend = _backend()
    member = uuid4().hex
    if backend is not None:
        keys = tuple(_store_key(key) for key in keys)
        wait = backend.eval(_RESERVE, len(keys), *keys, window, member, *limits)
    else:
        with _LOCAL_LOCK:
            now = time.monotonic()
            buckets = [
                {k: t for k, t in cache.get(key, {}).items() if t > now - window}
                for key in keys
            ]
            wait = max(
                (
                    max(1, math.ceil(sorted(bucket.values())[-limit] + window - now))
                    for bucket, limit in zip(buckets, limits, strict=True)
                    if len(bucket) >= limit
                ),
                default=0,
            )
            if not wait:
                for key, bucket in zip(keys, buckets, strict=True):
                    bucket[member] = now
                    cache.set(key, bucket, window)
    return Reservation(keys, member, backend, window), int(wait)


def _error(status, code, message, retry):
    response = JsonResponse(
        {"status": False, "result": {"error_code": code, "error": message}},
        status=status,
    )
    response["Retry-After"] = str(retry)
    response["Cache-Control"] = "no-store"
    return response


def _unavailable():
    return _error(503, "AUTH_RATE_LIMIT_UNAVAILABLE", "Admission unavailable.", 2)


def _release(reservation, route):
    """Give a reservation back. Its outcome never changes the response: a
    sign-in or refresh may already have issued credentials, and a reservation
    that stays still ends with its window."""
    try:
        reservation.release()
    except Exception as exc:  # noqa: BLE001 - store boundary; the window ends it
        logger.warning(
            "auth_admission_release_failed",
            route=route,
            error_type=type(exc).__name__,
        )


def clear_signin_pair(email, peer):
    """Remove the sign-in pair of one email from one peer, as a completed
    password reset or sign-in unlock does. ``peer`` is get_auth_peer of the
    request; the key is built as admit builds it. The peer's own budget and the
    pairs of other peers keep their counts. A failed removal is logged and
    raises nothing: the pair still ends with its window."""
    try:
        key = _pair_key(_peer_prefix(peer), "signin", _email_identity(email))
        backend = _backend()
        if backend is not None:
            backend.eval(_CLEAR, 1, _store_key(key))
            return
        with _LOCAL_LOCK:
            cache.delete(key)
    except Exception as exc:  # noqa: BLE001 - store boundary; the window ends it
        logger.warning(
            "auth_admission_clear_failed",
            error_type=type(exc).__name__,
        )


def admit(request, route, get_response):
    if request.method != "POST":
        return get_response(request)
    try:
        enabled = _flag("AUTH_SECURITY_RATE_LIMIT_ENABLED", True)
    except ValueError:
        logger.error("auth_admission_flag_invalid")
        return _unavailable()
    if not enabled:
        return get_response(request)
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
        body = getattr(request, "_body", None)
        if body is None and length <= _BODY_LIMIT:
            body = request.read(_BODY_LIMIT + 1)
        # body is bytes here: it is None only past _BODY_LIMIT, which returns 413
        # first, and request.read returns bytes.
        if length > _BODY_LIMIT or len(cast(bytes, body)) > _BODY_LIMIT:
            return _error(413, "AUTH_REQUEST_TOO_LARGE", "Request is too large.", 1)
        request._body = body
        request._stream = BytesIO(cast(bytes, body))
        reservation, wait = _reserve(request, route)
    except Exception as exc:  # noqa: BLE001 - store boundary; fails closed
        logger.warning(
            "auth_admission_unavailable",
            route=route,
            error_type=type(exc).__name__,
        )
        return _unavailable()
    if wait:
        return _error(
            429, "AUTH_RATE_LIMITED", "Too many authentication attempts.", wait
        )
    try:
        request._auth_admission_reserved = True
        response = get_response(request)
    except Exception:
        # Re-raised below: the handler error is preserved.
        _release(reservation, route)
        raise
    data = getattr(response, "data", None)
    result = data.get("result") if isinstance(data, dict) else None
    unexpected = (
        route == "signin"
        and isinstance(result, dict)
        and result.get("error_code") == "LOGIN_UNEXPECTED_ERROR"
    )
    challenge_stage = route == "signin" and (
        (isinstance(data, dict) and bool(data.get("requires_2fa")))
        or (isinstance(result, dict) and bool(result.get("requires_2fa")))
    )
    pre_auth_validation = bool(
        getattr(request, "_pre_auth_validation_error", False)
    ) and route in ("signin", "signup", "aws-signup", "gcp-signup", "2fa-verify")
    if (
        response.status_code >= 500
        or unexpected
        or pre_auth_validation
        or (
            route in _RELEASED_ON_SUCCESS
            and response.status_code < 400
            and not challenge_stage
        )
    ):
        # Every key the request reserved, the peer key as well as the pair key.
        _release(reservation, route)
    return response
