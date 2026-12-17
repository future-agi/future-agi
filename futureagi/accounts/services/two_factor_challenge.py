import hashlib
import hmac
import json
import time
import uuid
from typing import cast

import structlog
from django.conf import settings
from django.core.cache import cache

logger = structlog.get_logger(__name__)


def hashed_user_id(user_id) -> str:
    """Return a keyed, non-reversible 16-hex-char digest of a user id for logs."""
    if user_id is None:
        return ""
    raw = str(user_id)
    if not raw:
        return ""
    secret = cast("str | bytes", settings.SECRET_KEY)
    key = secret if isinstance(secret, bytes) else secret.encode()
    return hmac.digest(key, f"2fa-challenge-user:{raw}".encode(), hashlib.sha256).hex()[
        :16
    ]


CHALLENGE_TTL = getattr(settings, "TWO_FACTOR_CHALLENGE_TTL", 300)
MAX_ATTEMPTS = 5
VERIFIED_CHALLENGE_PREFIX = "2fa_challenge:"
UNVERIFIED_CHALLENGE_PREFIX = "2fa_unverified_challenge:"

# Per account, across all of its challenges: (attempts, window in seconds).
ACCOUNT_LIMITS = (
    (15, 15 * 60),
    (50, 24 * 60 * 60),
)


def _attempts_key(challenge_id):
    return f"2fa_challenge_attempts:{challenge_id}"


def _account_key(user_id, window):
    return f"2fa_rate:{user_id}:{window}"


def _invalid_before_key(user_id):
    return f"2fa_challenges_invalid_before:{user_id}"


def _issued_before_invalidation(data) -> bool:
    """Whether the challenge was created before its account's challenges were
    last invalidated, e.g. by a password reset."""
    cutoff: float | None = cache.get(_invalid_before_key(data.get("user_id")))
    if cutoff is None:
        return False
    created_at: float = float(data.get("created_at") or 0)
    return created_at <= cutoff


def _count(key, timeout):
    """Add one to the counter at ``key`` and return the new count.

    The add and the increment are each a single cache operation, so requests
    made at the same time each get their own count.
    """
    cache.add(key, 0, timeout=timeout)
    try:
        return cache.incr(key)
    except ValueError:
        # The counter expired between the two calls: start a new window.
        cache.add(key, 0, timeout=timeout)
        return cache.incr(key)


def log_challenge_outcome(
    outcome: str,
    user_id=None,
    *,
    method: str | None = None,
    methods: list[str] | None = None,
) -> None:
    """Emit a structured 2FA challenge audit event with a pseudonymous user ref.

    Never includes email, password, verification code, or raw challenge id.
    """
    fields: dict[str, object] = {
        "outcome": outcome,
        "user_id_hash": hashed_user_id(user_id),
    }
    if method:
        fields["method"] = method
    if methods is not None:
        fields["methods"] = list(methods)
    if outcome == "rate_limited":
        logger.warning("2fa_challenge_event", **fields)
    else:
        logger.info("2fa_challenge_event", **fields)


def create_challenge(
    user,
    available_methods,
    *,
    password_verified: bool = True,
    client_ip: str | None = None,
    email: str | None = None,
):
    """Create a 2FA challenge token in Redis.
    Returns the challenge ID (UUID string).
    """
    challenge_id = str(uuid.uuid4())
    challenge_data = {
        "user_id": str(user.id),
        "email": email or getattr(user, "email", ""),
        "methods": available_methods,
        "password_verified": bool(password_verified),
        # No longer read here. Kept for one release: the previous version reads
        # it, so a pod still running that version during a rollout or a revert
        # can verify a challenge this version created.
        "attempts": 0,
        "created_at": time.time(),
    }
    if client_ip:
        challenge_data["client_ip"] = client_ip
    # Unverified-password challenges live under a separate key prefix so pods
    # without password_verified awareness never accept them as valid sessions.
    prefix = (
        VERIFIED_CHALLENGE_PREFIX if password_verified else UNVERIFIED_CHALLENGE_PREFIX
    )
    cache.set(
        f"{prefix}{challenge_id}",
        json.dumps(challenge_data),
        timeout=CHALLENGE_TTL,
    )
    log_challenge_outcome("issued", user.id, methods=list(available_methods))
    return challenge_id


def validate_challenge(challenge_id, count_attempt=True):
    """Retrieve and validate a challenge token from Redis.
    Returns the challenge data dict if valid, None if expired/missing/exhausted.
    If count_attempt is True, counts one attempt against the challenge and
    against its account's limits. If count_attempt is False, only checks
    validity without counting (read-only).
    """
    cache_key = f"{VERIFIED_CHALLENGE_PREFIX}{challenge_id}"
    raw = cache.get(cache_key)
    if not raw:
        cache_key = f"{UNVERIFIED_CHALLENGE_PREFIX}{challenge_id}"
        raw = cache.get(cache_key)
    if not raw:
        if count_attempt:
            log_challenge_outcome("expired")
        return None

    data = json.loads(raw)

    if _issued_before_invalidation(data):
        cache.delete(cache_key)
        if count_attempt:
            log_challenge_outcome("expired", data.get("user_id"))
        return None

    if not count_attempt:
        if cache.get(_attempts_key(challenge_id), 0) >= MAX_ATTEMPTS:
            cache.delete(cache_key)
            return None
        return data

    # The attempt is counted before it is checked, so concurrent attempts
    # cannot all pass on the same earlier count.
    if _count(_attempts_key(challenge_id), CHALLENGE_TTL) > MAX_ATTEMPTS:
        cache.delete(cache_key)
        logger.warning("2fa_challenge_rate_limited", challenge_id=challenge_id)
        log_challenge_outcome("rate_limited", data.get("user_id"))
        return None

    user_id = data.get("user_id")
    for limit, window in ACCOUNT_LIMITS:
        if _count(_account_key(user_id, window), window) > limit:
            logger.warning(
                "2fa_account_rate_limited",
                user_id_hash=hashed_user_id(user_id),
                window_seconds=window,
            )
            log_challenge_outcome("rate_limited", user_id)
            return None

    return data


def clear_account_limits(user):
    """Forget an account's counted attempts, after its password was reset."""
    cache.delete_many([_account_key(user.id, window) for _, window in ACCOUNT_LIMITS])


def invalidate_challenges(user):
    """End every challenge the account has open, after its password was reset.

    Challenges are not indexed by account, so this records the moment instead:
    a challenge created at or before it is refused. Any such challenge expires
    within ``CHALLENGE_TTL``, so the marker need not outlive that."""
    cache.set(_invalid_before_key(user.id), time.time(), timeout=CHALLENGE_TTL)


def clear_login_attempts_for_challenge(
    challenge_data, user, fallback_client_ip: str | None = None
) -> None:
    """Clear password-step failure counters once two-factor sign-in succeeds."""
    from accounts.services.auth_security_rate import (
        account_attempt_keys,
        login_attempt_keys,
    )

    email = (
        ((challenge_data or {}).get("email") or getattr(user, "email", "") or "")
        .strip()
        .lower()
    )
    if not email:
        return
    account_attempts_key, _ = account_attempt_keys(email)
    keys = [account_attempts_key]
    peers = {
        peer
        for peer in ((challenge_data or {}).get("client_ip"), fallback_client_ip)
        if peer
    }
    for peer in peers:
        attempts_key, block_key = login_attempt_keys(email, peer)
        keys.extend([attempts_key, block_key])
    cache.delete_many(keys)


def consume_challenge(challenge_id):
    """Delete the challenge token from Redis (single-use)."""
    cache.delete_many(
        [
            f"{VERIFIED_CHALLENGE_PREFIX}{challenge_id}",
            f"{UNVERIFIED_CHALLENGE_PREFIX}{challenge_id}",
        ]
    )
