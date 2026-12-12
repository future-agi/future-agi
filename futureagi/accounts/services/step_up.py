"""Interactive credential checks and the session's `auth_time`.

`AuthToken.interactive_auth_at` on a browser ACCESS token (its id is the assertion's `sid`) is
the last time FutureAGI itself checked this person's credential in that session. The server
clock is the only source: no client value reaches it.
"""

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta

import structlog
from django.db import transaction
from django.utils import timezone

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.sso_step_up_state import SsoStepUpState
from accounts.models.user import User

logger = structlog.get_logger(__name__)

# The closed set of reasons a step-up may name (written to its audit entry). Anything else is
# refused by the request contract.
REASONS = ("commands.run",)

# SSO step-up: only Google's OIDC flow carries a signed `auth_time` the callback can check.
SSO_PROVIDERS = ("google",)
SSO_STATE_PREFIX = "stepup."
SSO_PENDING_TTL_SECONDS = 600
# An IdP clock may run slightly ahead of ours; no more than this.
AUTH_TIME_SKEW_SECONDS = 60
_AMR_METHOD = re.compile(r"[A-Za-z0-9_.-]{1,32}\Z", re.ASCII)


def stamp_interactive(token_id, user_id, *, at=None, amr=None):
    """Record an interactive credential check on the user's own ACCESS token `token_id`.

    `at` is the time of the check: the server clock unless the caller holds a signed IdP
    `auth_time` it has already verified. `amr` replaces any earlier methods (None clears them).
    Returns True when exactly that session was stamped; a token of another user, a refresh
    or reset token, or an inactive one is never touched.
    """
    return bool(
        AuthToken.no_workspace_objects.filter(
            pk=token_id,
            user_id=user_id,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        ).update(
            interactive_auth_at=at or timezone.now(),
            interactive_amr=amr,
            step_up_started_at=None,
        )
    )


def record_step_up(user, token_id, method, reason=None):
    """The audit entry of a successful step-up: who, which session, how, and why."""
    if user.organization_id is None:
        return None
    return AuditLog.objects.create(
        organization_id=user.organization_id,
        actor=user,
        action=AuditAction.STEP_UP_VERIFIED,
        scope=AuditScope.ORGANIZATION,
        target_id=user.pk,
        metadata={"method": method, "reason": reason, "sid": str(token_id)},
    )


# The cookie that binds a step-up to the browser that started it, and how long it lives.
SSO_BINDING_COOKIE = "omega_step_up_bind"


def binding_hash(binding):
    """The stored form of a browser binding: its SHA-256, hex."""
    return hashlib.sha256(binding.encode()).hexdigest()


def begin_sso(token_id, user, provider, reason=None, *, binding=None):
    """Start an SSO step-up for the user's own ACCESS token: record the start time on the
    session, BEFORE the redirect, and remember the nonce the IdP will hand back as `state`.
    `binding` is the random value the initiating browser will present at the callback (the
    caller sets it in a cookie); only its hash is kept. Returns the state, or None when
    `token_id` is not the user's active browser session or there is no binding."""
    if provider not in SSO_PROVIDERS or not binding:
        return None
    started = timezone.now()
    marked = AuthToken.no_workspace_objects.filter(
        pk=token_id,
        user_id=user.pk,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
    ).update(step_up_started_at=started)
    if not marked:
        return None
    nonce = secrets.token_urlsafe(32)
    # Single use must hold across replicas: the nonce is a database row, never a cache entry.
    SsoStepUpState.objects.filter(expires_at__lt=started).delete()
    SsoStepUpState.objects.create(
        nonce=nonce,
        sid=token_id,
        user_id=user.pk,
        started_at=started,
        provider=provider,
        reason=reason,
        binding_hash=binding_hash(binding),
        expires_at=started + timedelta(seconds=SSO_PENDING_TTL_SECONDS),
    )
    return SSO_STATE_PREFIX + nonce


def is_sso_state(state):
    return isinstance(state, str) and state.startswith(SSO_STATE_PREFIX)


def _amr_of(claims):
    amr = claims.get("amr")
    if (
        isinstance(amr, list)
        and 0 < len(amr) <= 8
        and all(isinstance(m, str) and _AMR_METHOD.fullmatch(m) for m in amr)
    ):
        return amr
    return None


def _consume(nonce, binding):
    """Take the pending row for `nonce`, once: the row is locked and deleted in one transaction,
    so of any number of concurrent or repeated callbacks (on any replica) exactly one gets it.
    An expired row is consumed too, and refused.

    The row is handed back only to the browser that presents its binding (constant-time compare
    of hashes). A wrong or absent binding is refused AFTER the row is deleted: the state is
    spent by the first callback that names it, so a redirect taken to another browser cannot be
    retried or probed with guessed bindings. The cost is that the real browser must start again."""
    if not nonce or len(nonce) > 64:
        return None
    with transaction.atomic():
        row = SsoStepUpState.objects.select_for_update().filter(pk=nonce).first()
        if row is None:
            return None
        row.delete()
    if not row.binding_hash or not isinstance(binding, str) or not binding:
        return None
    if not hmac.compare_digest(row.binding_hash, binding_hash(binding)):
        return None
    return row if row.expires_at > timezone.now() else None


def complete_sso(state, claims, provider="google", *, binding=None):
    """Finish an SSO step-up from the callback's `state` and the IdP's VERIFIED ID-token claims.

    Stamps the session that started it, and only that one, when: the state is the pending
    one (single use) and `binding` is the one the initiating browser holds, the identity is the person who started it, the start is still the
    session's latest, and the IdP's `auth_time` is an integer at or after that start
    (whole seconds) and not in the future. An IdP that sends none, or an older one (a silent
    sign-in reused its session), fails closed. Returns True when stamped.
    """
    if not is_sso_state(state):
        return False
    pending = _consume(state[len(SSO_STATE_PREFIX) :], binding)
    if pending is None:
        return False
    started, sid, user_id = pending.started_at, str(pending.sid), pending.user_id
    if pending.provider != provider:
        return False
    user = User.objects.filter(pk=user_id, is_active=True).first()
    email = claims.get("email")
    if (
        user is None
        or not isinstance(email, str)
        or email.strip().lower() != (user.email or "").strip().lower()
    ):
        return False
    auth_time = claims.get("auth_time")
    if (
        type(auth_time) is not int
        or auth_time < int(started.timestamp())
        or auth_time > int(timezone.now().timestamp()) + AUTH_TIME_SKEW_SECONDS
    ):
        return False
    at = min(datetime.fromtimestamp(auth_time, tz=UTC), timezone.now())
    # Only for the start this state names: a newer start replaced the session's marker.
    stamped = AuthToken.no_workspace_objects.filter(
        pk=sid,
        user_id=user.pk,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        step_up_started_at=started,
    ).update(
        interactive_auth_at=at,
        interactive_amr=_amr_of(claims),
        step_up_started_at=None,
    )
    if not stamped:
        return False
    record_step_up(user, sid, "sso", pending.reason)
    logger.info("step_up_sso_verified", user_id=str(user.pk), sid=sid)
    return True


def auth_time_of(token):
    """Whole-second `auth_time` for a session token, or None when never checked here."""
    at = getattr(token, "interactive_auth_at", None)
    return None if at is None else int(at.timestamp())
