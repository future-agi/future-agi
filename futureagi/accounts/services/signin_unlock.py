"""One-time emailed unlock tokens for accounts blocked by failed sign-in attempts."""

from __future__ import annotations

import hashlib
import secrets
import time
from urllib.parse import urlencode

import redis
import structlog
from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail

from accounts.models import User
from accounts.services.auth_security_rate import (
    account_attempt_keys,
    account_failure_limit,
    clear_signin_pair,
    login_attempt_keys,
)
from tfc.utils.email import email_delivery_configured

logger = structlog.get_logger(__name__)

SIGNIN_UNLOCK_TOKEN_PREFIX = "signin_unlock_token_v1:"
SIGNIN_UNLOCK_USED_PREFIX = "signin_unlock_used_v1:"
SIGNIN_UNLOCK_COOLDOWN_PREFIX = "signin_unlock_cooldown_v1:"
SIGNIN_UNLOCK_PASS_PREFIX = "signin_unlock_pass_v1:"
DEFAULT_SIGNIN_UNLOCK_TOKEN_TTL_SECONDS = 900
DEFAULT_SIGNIN_UNLOCK_COOLDOWN_SECONDS = 300
DEFAULT_SIGNIN_UNLOCK_PASS_TTL_SECONDS = 300


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _token_digest(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _email_digest(email: str) -> str:
    return hashlib.sha256(_normalize_email(email).encode("utf-8")).hexdigest()


def _token_ttl_seconds() -> int:
    return max(
        60,
        int(
            getattr(
                settings,
                "SIGNIN_UNLOCK_TOKEN_TTL_SECONDS",
                DEFAULT_SIGNIN_UNLOCK_TOKEN_TTL_SECONDS,
            )
        ),
    )


def _cooldown_seconds() -> int:
    return max(
        1,
        int(
            getattr(
                settings,
                "SIGNIN_UNLOCK_EMAIL_COOLDOWN_SECONDS",
                DEFAULT_SIGNIN_UNLOCK_COOLDOWN_SECONDS,
            )
        ),
    )


def _pass_ttl_seconds() -> int:
    return max(
        60,
        int(
            getattr(
                settings,
                "SIGNIN_UNLOCK_PASS_TTL_SECONDS",
                DEFAULT_SIGNIN_UNLOCK_PASS_TTL_SECONDS,
            )
        ),
    )


def _unlock_pass_key(email: str, client_ip: str) -> str:
    raw = f"{_normalize_email(email)}|{client_ip.strip()}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"{SIGNIN_UNLOCK_PASS_PREFIX}{digest}"


def grant_owner_signin_pass(email: str, client_ip: str) -> None:
    """Grant a short-lived single-use sign-in pass for ``(email, client_ip)``.

    Stores a fresh random nonce so a subsequent unlock link can immediately
    grant a new single-use pass for the same ``(email, client_ip)`` pair while
    an account-wide block remains active for all other peers.
    """
    if not email or not client_ip:
        return
    pass_id = secrets.token_urlsafe(16)
    cache.set(_unlock_pass_key(email, client_ip), pass_id, _pass_ttl_seconds())


def has_owner_signin_pass(email: str, client_ip: str) -> bool:
    """Return True if an active owner sign-in pass exists for ``(email, client_ip)``."""
    if not email or not client_ip:
        return False
    try:
        pass_id = cache.get(_unlock_pass_key(email, client_ip))
    except (redis.RedisError, OSError, RuntimeError):
        return False
    return isinstance(pass_id, str) and bool(pass_id)


def consume_owner_signin_pass(email: str, client_ip: str) -> bool:
    """Atomically claim a granted single-use sign-in pass for ``(email, client_ip)``."""
    if not email or not client_ip:
        return False
    pass_key = _unlock_pass_key(email, client_ip)
    try:
        pass_id = cache.get(pass_key)
        if not isinstance(pass_id, str) or not pass_id:
            return False
        used_key = f"{SIGNIN_UNLOCK_USED_PREFIX}pass:{pass_id}"
        if not cache.add(used_key, 1, _pass_ttl_seconds()):
            return False
        cache.delete(pass_key)
    except (redis.RedisError, OSError, RuntimeError):
        return False
    return True


def is_account_signin_blocked(email: str) -> bool:
    """Return True when ``email`` has an active account-wide sign-in block or
    has reached the account-wide failed-attempt limit."""
    if not isinstance(email, str) or not email.strip():
        return False
    attempts_key, block_key = account_attempt_keys(email)
    block = cache.get(block_key)
    if isinstance(block, dict) and block.get("expiry", 0) > time.time():
        return True
    attempts = cache.get(attempts_key)
    try:
        return bool(int(attempts) >= account_failure_limit())
    except (TypeError, ValueError):
        return False


def is_signin_unlock_email_enabled() -> bool:
    """Return False only when sign-in unlock link emails are explicitly disabled."""
    return bool(getattr(settings, "SIGNIN_UNLOCK_EMAIL_ENABLED", True))


def build_signin_unlock_url(raw_token: str) -> str:
    """Build the frontend sign-in unlock URL for a one-time unlock token.

    Like a password-reset link, it prefers the configured public frontend
    origin (``FRONTEND_BASE_URL``) over ``APP_BASE_URL``.
    """
    base_url = str(
        getattr(settings, "FRONTEND_BASE_URL", "")
        or getattr(settings, "APP_BASE_URL", "")
        or ""
    ).rstrip("/")
    query = urlencode({"token": raw_token})
    return f"{base_url}/auth/jwt/unlock-account?{query}"


def issue_signin_unlock_token(user: User) -> str | None:
    """Issue a one-time unlock token for ``user`` unless in email cooldown.

    Stores only the SHA-256 digest of the token in cache (zero DB writes) and
    enforces a per-account cooldown via atomic ``cache.add`` so repeated
    requests cannot flood the owner's inbox.
    """
    normalized = _normalize_email(user.email)
    cooldown_key = f"{SIGNIN_UNLOCK_COOLDOWN_PREFIX}{_email_digest(normalized)}"
    if not cache.add(cooldown_key, 1, _cooldown_seconds()):
        return None

    raw_token = secrets.token_urlsafe(32)
    digest = _token_digest(raw_token)
    cache.set(
        f"{SIGNIN_UNLOCK_TOKEN_PREFIX}{digest}",
        {"user_id": str(user.pk), "email": normalized},
        _token_ttl_seconds(),
    )
    logger.info("signin_unlock_token_issued", user_id=str(user.pk))
    return raw_token


def send_signin_unlock_email(user: User, raw_token: str) -> bool:
    """Send the one-time sign-in unlock link email to ``user``."""
    unlock_url = build_signin_unlock_url(raw_token)
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@futureagi.com")
    ttl_minutes = max(1, _token_ttl_seconds() // 60)
    subject = "Unlock your sign-in"
    body = (
        "Too many failed sign-in attempts were recorded for your account.\n\n"
        f"Use this one-time link within {ttl_minutes} minutes to unlock sign-in:\n"
        f"{unlock_url}\n\n"
        "Open it on the device and network you sign in from.\n\n"
        "If you did not request this, you can safely ignore this email."
    )
    sent = send_mail(
        subject=subject,
        message=body,
        from_email=from_email,
        recipient_list=[user.email],
        fail_silently=False,
    )
    return bool(sent)


def request_signin_unlock(email: str) -> bool:
    """Send a one-time unlock email if ``email`` belongs to an active account
    that is currently blocked by the account-wide sign-in failure limit.

    Enabled by default whenever an email backend that delivers is configured;
    set ``SIGNIN_UNLOCK_EMAIL_ENABLED=False`` to suppress unlock emails.
    Callers should return a uniform response regardless of the boolean result
    so unknown, inactive, or unblocked accounts are not distinguishable.
    """
    if not is_signin_unlock_email_enabled():
        return False
    if not isinstance(email, str) or not email.strip():
        return False
    normalized = _normalize_email(email)
    if not is_account_signin_blocked(normalized):
        return False
    # A backend that delivers nothing may print the message, link included.
    if not email_delivery_configured():
        return False
    user = User.objects.filter(email__iexact=normalized, is_active=True).first()
    if user is None:
        return False
    token = issue_signin_unlock_token(user)
    if token is None:
        return False
    return send_signin_unlock_email(user, token)


def consume_signin_unlock_token(
    raw_token: str,
    *,
    client_ip: str | None = None,
    keep_account_block: bool = False,
) -> tuple[bool, str | None]:
    """Consume a one-time unlock token for its account.

    Uses an atomic single-use claim key so concurrent requests presenting the
    same token cannot both succeed. When ``keep_account_block`` is True and
    ``client_ip`` is provided, clears only this peer's block and grants a
    single-use owner sign-in pass for ``(email, client_ip)`` so the account-wide
    block stays in force for all other peers. A redeeming peer's admission
    sign-in pair for the email is cleared too, so its own earlier attempts do
    not hold back that sign-in. Returns ``(True, normalized_email)`` on success
    or ``(False, None)`` when invalid, expired, or already consumed.
    """
    if not isinstance(raw_token, str) or not raw_token.strip():
        return False, None

    digest = _token_digest(raw_token.strip())
    token_key = f"{SIGNIN_UNLOCK_TOKEN_PREFIX}{digest}"
    payload = cache.get(token_key)
    if not isinstance(payload, dict) or not payload.get("email"):
        return False, None

    used_key = f"{SIGNIN_UNLOCK_USED_PREFIX}{digest}"
    if not cache.add(used_key, 1, _token_ttl_seconds()):
        return False, None

    cache.delete(token_key)

    email = _normalize_email(str(payload["email"]))
    keys_to_clear: list[str] = [
        f"{SIGNIN_UNLOCK_COOLDOWN_PREFIX}{_email_digest(email)}",
    ]
    if not keep_account_block:
        keys_to_clear.extend(account_attempt_keys(email))
    if client_ip:
        keys_to_clear.extend(login_attempt_keys(email, client_ip))
        if keep_account_block:
            grant_owner_signin_pass(email, client_ip)
    cache.delete_many(keys_to_clear)
    if client_ip:
        clear_signin_pair(email, client_ip)
    logger.info("signin_unlock_token_consumed", user_id=str(payload.get("user_id", "")))
    return True, email
