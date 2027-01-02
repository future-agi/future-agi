import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import NotRequired, TypedDict, cast

import structlog
from django.conf import settings
from django.core.cache import cache

from accounts.services.handoff_exchange import binder_digest, binder_matches_digest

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


def _password_digest(user) -> str:
    """A keyed digest of the stored password hash; the hash itself stays out of the
    cache."""
    secret = cast("str | bytes", settings.SECRET_KEY)
    key = secret if isinstance(secret, bytes) else secret.encode()
    stored = f"2fa-challenge-password:{getattr(user, 'password', '')}"
    return hmac.digest(key, stored.encode(), hashlib.sha256).hex()


def begun_with_current_password(challenge: "TwoFactorChallenge", user) -> bool:
    """Whether the account still has the password it had when the challenge was made.

    ``invalidate_challenges`` lives in the cache alone, so it is lost with it. This
    asks the account: ``user`` is read from the database after the challenge. A
    challenge of the version before this one has no digest and passes."""
    known = challenge.get("password_digest")
    return known is None or hmac.compare_digest(known, _password_digest(user))


CHALLENGE_TTL = getattr(settings, "TWO_FACTOR_CHALLENGE_TTL", 300)
MAX_ATTEMPTS = 5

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


class SamlChallengeAttempt(TypedDict):
    """The SAML login a challenge completes; its org, IdP and generation stay
    on the ``SamlLoginAttempt`` row, which the SAML minter re-checks."""

    attempt_id: str
    not_on_or_after: datetime | None


class TwoFactorChallenge(TypedDict):
    user_id: str
    email: str
    methods: list[str]
    attempts: int
    created_at: float
    saml: NotRequired[SamlChallengeAttempt]
    binder_digest: NotRequired[str]
    password_digest: NotRequired[str]


def create_challenge(
    user,
    available_methods,
    *,
    saml_attempt: SamlChallengeAttempt | None = None,
    binder: str | None = None,
) -> str:
    """Create a 2FA challenge token in Redis.
    Returns the challenge ID (UUID string). ``saml_attempt`` makes a passed
    challenge mint the SAML-scoped credential; ``binder`` binds the challenge
    to the browser that holds it (only its digest is stored).
    """
    challenge_id = str(uuid.uuid4())
    challenge_data: dict[str, object] = {
        "user_id": str(user.id),
        "email": getattr(user, "email", ""),
        "methods": available_methods,
        # No longer read here. Kept for one release: the previous version reads
        # it, so a pod still running that version during a rollout or a revert
        # can verify a challenge this version created.
        "attempts": 0,
        "created_at": time.time(),
        "password_digest": _password_digest(user),
    }
    if saml_attempt is not None:
        deadline = saml_attempt["not_on_or_after"]
        challenge_data["saml"] = {
            "attempt_id": str(saml_attempt["attempt_id"]),
            "not_on_or_after": None if deadline is None else deadline.timestamp(),
        }
    if binder is not None:
        challenge_data["binder_digest"] = binder_digest(binder)
    cache.set(
        f"2fa_challenge:{challenge_id}",
        json.dumps(challenge_data),
        timeout=CHALLENGE_TTL,
    )
    log_challenge_outcome("issued", user.id, methods=list(available_methods))
    return challenge_id


class _MalformedChallenge(Exception):
    pass


def _read_record(data: dict) -> TwoFactorChallenge:
    """Turn the stored record into its typed form; the stored SAML deadline
    (epoch seconds) becomes an aware datetime here only."""
    record = cast(TwoFactorChallenge, dict(data))
    if "saml" in data:
        saml = data["saml"]
        if not isinstance(saml, dict) or not isinstance(saml.get("attempt_id"), str):
            raise _MalformedChallenge
        deadline = saml.get("not_on_or_after")
        if deadline is not None and not isinstance(deadline, (int, float)):
            raise _MalformedChallenge
        record["saml"] = {
            "attempt_id": saml["attempt_id"],
            "not_on_or_after": (
                None if deadline is None else datetime.fromtimestamp(deadline, tz=UTC)
            ),
        }
    return record


def validate_challenge(
    challenge_id,
    count_attempt=True,
    *,
    binders: Iterable[str] = (),
    check_binding: bool = True,
) -> TwoFactorChallenge | None:
    """Retrieve and validate a challenge token from Redis.
    Returns the challenge record if valid, None if expired/missing/exhausted.
    If count_attempt is True, counts one attempt against the challenge and
    against its account's limits. If count_attempt is False, only checks
    validity without counting (read-only).
    A challenge bound to a browser is refused, before any attempt is counted,
    unless one of ``binders`` matches it. Only a caller that mints nothing may
    pass ``check_binding=False``.
    """
    cache_key = f"2fa_challenge:{challenge_id}"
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

    try:
        record = _read_record(data)
    except _MalformedChallenge:
        cache.delete(cache_key)
        log_challenge_outcome("expired", data.get("user_id"))
        return None

    # A token without its browser's cookie spends none of the challenge's or
    # the account's attempts.
    if (
        check_binding
        and "binder_digest" in data
        and not binder_matches_digest(data["binder_digest"], tuple(binders))
    ):
        log_challenge_outcome("browser_unbound", data.get("user_id"))
        return None

    if not count_attempt:
        if cache.get(_attempts_key(challenge_id), 0) >= MAX_ATTEMPTS:
            cache.delete(cache_key)
            return None
        return record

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

    return record


def clear_account_limits(user):
    """Forget an account's counted attempts, after its password was reset."""
    cache.delete_many([_account_key(user.id, window) for _, window in ACCOUNT_LIMITS])


def invalidate_challenges(user):
    """End every challenge the account has open, after its password was reset.

    Challenges are not indexed by account, so this records the moment instead:
    a challenge created at or before it is refused. Any such challenge expires
    within ``CHALLENGE_TTL``, so the marker need not outlive that."""
    cache.set(_invalid_before_key(user.id), time.time(), timeout=CHALLENGE_TTL)


def consume_challenge(challenge_id):
    """Delete the challenge token from Redis (single-use)."""
    cache.delete(f"2fa_challenge:{challenge_id}")
