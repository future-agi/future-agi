"""Step-up re-authentication: re-check the signed-in person's credential and
stamp THEIR current browser session.

A success sets ``AuthToken.interactive_auth_at`` on the ACCESS token the
request itself carries, and on no other row. The time comes from the server
clock, or from an IdP ``auth_time`` that was verified first; a client value is
never read as a time. The session counts as stepped up for
``STEP_UP_WINDOW_SECONDS`` after that.

Refusals carry one of three codes: ``step_up_invalid`` (wrong credential, or a
state that is spent, expired or not this browser's), ``step_up_unavailable``
(the person has no such credential, or the method is not configured; never a
silent pass) and ``step_up_rate_limited`` (``MAX_FAILURES`` failures per person
inside ``FAILURE_WINDOW_SECONDS``).
"""

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.auth_token import (
    OAUTH_GITHUB_ORIGIN,
    OAUTH_GOOGLE_ORIGIN,
    OAUTH_MICROSOFT_ORIGIN,
    AuthToken,
    AuthTokenType,
)
from accounts.models.sso_step_up_state import SsoStepUpState
from accounts.models.webauthn_credential import WebAuthnCredential

logger = structlog.get_logger(__name__)

STEP_UP_INVALID = "step_up_invalid"
STEP_UP_UNAVAILABLE = "step_up_unavailable"
STEP_UP_RATE_LIMITED = "step_up_rate_limited"

MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 600

DEFAULT_WINDOW_SECONDS = 600

# The closed set of reasons a step-up may name (written to its audit entry).
# Anything else is refused by the request contract.
REASONS = ("commands.run",)

# The social sign-in a session came from, by its origin.
_PROVIDER_OF_ORIGIN = {
    OAUTH_GOOGLE_ORIGIN: "google",
    OAUTH_GITHUB_ORIGIN: "github",
    OAUTH_MICROSOFT_ORIGIN: "microsoft",
}
SIGN_IN_PROVIDERS = tuple(_PROVIDER_OF_ORIGIN.values())

# Only Google's OIDC flow returns a signed ``auth_time`` the callback can check
# against the start of the step-up, so it is the one SSO method offered.
SSO_PROVIDER = "google"
SSO_STATE_TTL_SECONDS = 600
SSO_BINDING_COOKIE = "fi_step_up_bind"
# An IdP clock may run slightly ahead of ours; no more than this.
AUTH_TIME_SKEW_SECONDS = 60
_AMR_METHOD = re.compile(r"[A-Za-z0-9_.-]{1,32}\Z", re.ASCII)


class StepUpError(Exception):
    """A refused step-up. ``code`` is one of the three typed codes above."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def window_seconds():
    value = getattr(settings, "STEP_UP_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS)
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_SECONDS
    return value if value > 0 else DEFAULT_WINDOW_SECONDS


# --------------------------------------------------------------------------- #
# The session the request carries
# --------------------------------------------------------------------------- #


def session_token_id(request):
    """The id of the user's own active browser ACCESS token this request
    carries, or None (an API key, a refresh token, another person's token)."""
    from accounts.authentication import decrypt_message, is_browser_session

    if not is_browser_session(request):
        return None
    try:
        token_id = decrypt_message(request.auth).get("id")
    except (AuthenticationFailed, TypeError, AttributeError, ValueError):
        return None
    if not token_id:
        return None
    exists = AuthToken.no_workspace_objects.filter(
        pk=token_id,
        user_id=request.user.pk,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
    ).exists()
    return str(token_id) if exists else None


def stepped_up_until(token_id, user_id):
    """When the session's step-up window ends, or None if it was never
    stepped up here."""
    at = (
        AuthToken.no_workspace_objects.filter(pk=token_id, user_id=user_id)
        .values_list("interactive_auth_at", flat=True)
        .first()
    )
    if at is None:
        return None
    return at + timedelta(seconds=window_seconds())


def is_stepped_up(token_id, user_id, *, now=None):
    until = stepped_up_until(token_id, user_id)
    return until is not None and until > (now or timezone.now())


# --------------------------------------------------------------------------- #
# Failure counting
# --------------------------------------------------------------------------- #


def _failures_key(user_id):
    return f"step_up_failures:{user_id}"


def check_not_rate_limited(user_id):
    if (cache.get(_failures_key(user_id)) or 0) >= MAX_FAILURES:
        raise StepUpError(
            STEP_UP_RATE_LIMITED, "Too many failed attempts. Try again later."
        )


def reserve_attempt(user_id):
    """Count one credential attempt BEFORE it is checked, atomically, and
    refuse once the window already holds ``MAX_FAILURES``. Concurrent
    attempts each take their own slot, so parallel guesses cannot pass the
    limit together. A success clears the count; an attempt refused without a
    credential check gives its slot back (``release_attempt``)."""
    key = _failures_key(user_id)
    # The window starts at the first attempt and is not extended by later ones.
    if cache.add(key, 1, FAILURE_WINDOW_SECONDS):
        return
    try:
        count = cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.add(key, 1, FAILURE_WINDOW_SECONDS)
        return
    if count > MAX_FAILURES:
        raise StepUpError(
            STEP_UP_RATE_LIMITED, "Too many failed attempts. Try again later."
        )


def release_attempt(user_id):
    try:
        cache.decr(_failures_key(user_id))
    except ValueError:
        pass


def record_failure(user_id):
    """Count a failure that did not reserve a slot first (the SSO callback)."""
    key = _failures_key(user_id)
    if cache.add(key, 1, FAILURE_WINDOW_SECONDS):
        return
    try:
        cache.incr(key)
    except ValueError:
        cache.add(key, 1, FAILURE_WINDOW_SECONDS)


def clear_failures(user_id):
    cache.delete(_failures_key(user_id))


def invalid():
    return StepUpError(STEP_UP_INVALID, "The credential could not be verified.")


def unavailable(message):
    return StepUpError(STEP_UP_UNAVAILABLE, message)


# --------------------------------------------------------------------------- #
# Methods
# --------------------------------------------------------------------------- #


def has_password(user):
    return bool(user.password) and user.has_usable_password()


def has_passkey(user):
    return WebAuthnCredential.objects.filter(user=user).exists()


def sso_configured():
    return bool(
        getattr(settings, "AUTH0_CLIENT_ID", None)
        and getattr(settings, "AUTH0_CLIENT_SECRET", None)
        and getattr(settings, "AUTH0_DOMAIN", None)
    )


def available_methods(user):
    return {
        "password": has_password(user),
        "passkey": has_passkey(user),
        "sso": sso_configured(),
    }


def sign_in_provider(token_id, user_id):
    """The social provider this session was signed in with, or None.

    Read from the session's own row, not from the account: an account can have
    a password its owner never chose, so ``methods`` does not tell how the
    person signs in. Signing in with the same provider again starts a session
    the Omega exchange accepts; it never opens the step-up window.
    """
    origin = (
        AuthToken.no_workspace_objects.filter(
            pk=token_id, user_id=user_id, scoped_organization__isnull=True
        )
        .values_list("auth_origin", flat=True)
        .first()
    )
    return _PROVIDER_OF_ORIGIN.get(origin) if origin else None


def check_password(user, password):
    """Raise unless ``password`` is the user's. A person with no usable
    password (SSO-only) is told the method is unavailable, never passed."""
    if not has_password(user):
        raise unavailable("This account has no password. Use another method.")
    if not isinstance(password, str) or not password:
        raise invalid()
    if not user.check_password(password):
        raise invalid()


# --------------------------------------------------------------------------- #
# Stamping
# --------------------------------------------------------------------------- #


def stamp(token_id, user, method, *, at=None, amr=None, reason=None):
    """Record a successful interactive check on the user's own ACCESS token
    ``token_id``. ``amr`` replaces any earlier authentication methods (None
    clears them). Returns the end of the step-up window, or None when that
    session is gone (logged out, or not this user's)."""
    at = at or timezone.now()
    updated = AuthToken.no_workspace_objects.filter(
        pk=token_id,
        user_id=user.pk,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
    ).update(interactive_auth_at=at, interactive_amr=amr)
    if not updated:
        return None
    clear_failures(user.pk)
    if user.organization_id is not None:
        AuditLog.objects.create(
            organization_id=user.organization_id,
            actor=user,
            action=AuditAction.STEP_UP_VERIFIED,
            scope=AuditScope.ORGANIZATION,
            target_id=user.pk,
            metadata={"method": method, "reason": reason, "sid": str(token_id)},
        )
    logger.info("step_up_verified", user_id=str(user.pk), method=method)
    return at + timedelta(seconds=window_seconds())


# --------------------------------------------------------------------------- #
# SSO
# --------------------------------------------------------------------------- #


def binding_hash(binding):
    return hashlib.sha256(binding.encode()).hexdigest()


def begin_sso(token_id, user, binding, *, reason=None):
    """Store a pending SSO step-up for ``token_id`` and return its one-time
    ``state`` nonce. Only the hash of ``binding`` (the value the starting
    browser holds in a cookie) is kept."""
    started = timezone.now()
    SsoStepUpState.objects.filter(expires_at__lt=started).delete()
    nonce = secrets.token_urlsafe(32)
    SsoStepUpState.objects.create(
        nonce=nonce,
        sid=token_id,
        user=user,
        provider=SSO_PROVIDER,
        reason=reason,
        started_at=started,
        expires_at=started + timedelta(seconds=SSO_STATE_TTL_SECONDS),
        binding_hash=binding_hash(binding),
    )
    return nonce


def _amr_of(claims):
    amr = claims.get("amr")
    if (
        isinstance(amr, list)
        and 0 < len(amr) <= 8
        and all(isinstance(m, str) and _AMR_METHOD.fullmatch(m) for m in amr)
    ):
        return list(amr)
    return None


def consume_sso_state(nonce, binding):
    """Take the pending row named by ``nonce``, once.

    The row is locked and deleted in one transaction, so of any number of
    repeated or concurrent callbacks exactly one gets it. It is handed back
    only when it has not expired and ``binding`` matches (constant-time); a
    wrong binding still spends it, so a state carried to another browser can
    be neither used nor retried."""
    if not isinstance(nonce, str) or not nonce or len(nonce) > 64:
        return None
    with transaction.atomic():
        row = SsoStepUpState.objects.select_for_update().filter(pk=nonce).first()
        if row is None:
            return None
        row.delete()
    if row.expires_at <= timezone.now():
        return None
    if not isinstance(binding, str) or not binding:
        return None
    if not hmac.compare_digest(row.binding_hash, binding_hash(binding)):
        return None
    return row


def complete_sso(row, claims):
    """Finish an SSO step-up from the IdP's VERIFIED ID-token claims.

    Stamps the session that started it when the identity is the person who
    started it and the IdP's ``auth_time`` is an integer at or after the
    start (a silent sign-in that reused an older IdP session fails closed) and
    not in the future. Returns the end of the window, or None."""
    from accounts.models.user import User

    user = User.objects.filter(pk=row.user_id, is_active=True).first()
    email = claims.get("email")
    if (
        user is None
        or not isinstance(email, str)
        or email.strip().lower() != (user.email or "").strip().lower()
    ):
        return None
    auth_time = claims.get("auth_time")
    now = timezone.now()
    if (
        type(auth_time) is not int
        or auth_time < int(row.started_at.timestamp())
        or auth_time > int(now.timestamp()) + AUTH_TIME_SKEW_SECONDS
    ):
        return None
    at = min(datetime.fromtimestamp(auth_time, tz=UTC), now)
    return stamp(
        row.sid,
        user,
        "sso",
        at=at,
        amr=_amr_of(claims),
        reason=row.reason,
    )
