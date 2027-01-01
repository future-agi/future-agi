"""SOS (support impersonation) links and session minting.

The Django admin, where the operator is the signed-in staff user, issues an
SOS link: the app's ``/sos`` page with a one-time code. The code carries no
credential. It names the target user, the operator who issued it and the
admin action, and it lives for ``SOS_CODE_TTL_SECONDS``. The ``/sos`` page
redeems it at ``POST /accounts/sos/redeem/`` (``accounts/views/sos.py``),
which accepts it only from the operator who issued it, once. Only then is a
session minted.

A support session is a single access token with ``SOS_ORIGIN`` and no refresh
token, which ``decode_token`` refuses ``SOS_SESSION_LIFETIME_MINUTES`` after it
was minted. Being ``SOS_ORIGIN``, it never adds a sign-in factor, mints a key
or approves a connected app.

Every mint goes through ``start_sos_session`` so that it leaves a record. This
is a convention, not an invariant: ``issue_sos_access_token`` remains callable
directly, and the ruff banned-api rule on that import is what keeps the
convention honest in CI. The rows do not record who minted them: making the
audit unforgeable needs an ``issued_by`` column on AuthToken, which is tracked
as follow-up work.
"""

import hashlib
import secrets
from typing import TypedDict
from urllib.parse import urlencode

import structlog
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError

from accounts.models.user import User
from accounts.services.token_service import (
    CredentialStateChanged,
    issue_sos_access_token,
)

logger = structlog.get_logger(__name__)


SOS_PRIVILEGED_TARGET_ERROR = (
    "Support sessions cannot be started for staff, superuser, rollout operator, "
    "or Hub maintainer accounts."
)
SOS_RESTRICTED_PERMISSIONS = (
    "omega_rollout.operate_rollout",
    "omega_hub.hub_maintainer",
)

# How long an SOS link can be redeemed after it was issued.
SOS_CODE_TTL_SECONDS = 60

# Cache keys hold the code's sha256, never the code itself.
_CODE_KEY = "sos_link_code:{}"
_CLAIM_KEY = "sos_link_code_claimed:{}"

# secrets.token_urlsafe(32) gives 43 characters; anything far off is not a code.
_CODE_MIN_LENGTH = 32
_CODE_MAX_LENGTH = 128


class SosTargetForbidden(ValueError):
    """Raised when a support session targets a privileged account."""


class SosSession(TypedDict):
    access: str


class SosLink(TypedDict):
    target_user_id: str
    operator_id: str
    source: str


def _target_is_privileged(target: User) -> bool:
    return (
        target.is_staff
        or target.is_superuser
        or any(target.has_perm(permission) for permission in SOS_RESTRICTED_PERMISSIONS)
    )


def start_sos_session(
    target: User, *, source: str, operator: User | None = None
) -> SosSession:
    """Mint a support session for ``target`` and emit the audit line.

    ``operator`` is the staff user starting the session, or None when no
    operator is known, which is recorded as such rather than omitted, so an
    unattributable mint is visible in the log.

    Returns: {'access': encrypted_token}. There is no refresh token.
    """
    if _target_is_privileged(target):
        raise SosTargetForbidden(SOS_PRIVILEGED_TARGET_ERROR)

    access = issue_sos_access_token(target)

    logger.warning(
        "sos_login_started",
        operator_id=str(operator.id) if operator is not None else None,
        operator_email=getattr(operator, "email", None),
        target_user_id=str(target.id),
        target_email=target.email,
        target_organization=getattr(target.organization, "name", None),
        source=source,
    )

    return {"access": access}


def _code_digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _is_code_shaped(code) -> bool:
    return (
        isinstance(code, str)
        and _CODE_MIN_LENGTH <= len(code) <= _CODE_MAX_LENGTH
        and code.isascii()
    )


def build_sos_handoff_url(
    user_id: str, *, source: str, operator: User
) -> tuple[str, None] | tuple[None, str]:
    """Resolve ``user_id`` and issue an SOS link; return (url, error_message).

    Exactly one of the two is non-None. No session is minted here: the link
    holds a one-time code that only ``operator`` can redeem, within
    ``SOS_CODE_TTL_SECONDS``. Callers decide how to surface the error — a
    redirect with a message for the browser flow, JSON for the copy-link flow.
    """
    if operator is None or not getattr(operator, "pk", None):
        return None, "SOS links need a signed-in operator."

    try:
        target = User.objects.select_related("organization").get(
            id=user_id, is_active=True
        )
    except (User.DoesNotExist, ValidationError, ValueError):
        return None, "Active user not found."

    if _target_is_privileged(target):
        return None, SOS_PRIVILEGED_TARGET_ERROR

    if not settings.APP_BASE_URL:
        return None, "APP_URL is not configured — cannot build the SOS handoff URL."

    code = secrets.token_urlsafe(32)
    link: SosLink = {
        "target_user_id": str(target.id),
        "operator_id": str(operator.pk),
        "source": source,
    }
    cache.set(_CODE_KEY.format(_code_digest(code)), link, timeout=SOS_CODE_TTL_SECONDS)

    logger.warning(
        "sos_link_issued",
        operator_id=str(operator.pk),
        operator_email=getattr(operator, "email", None),
        target_user_id=str(target.id),
        target_email=target.email,
        source=source,
        expires_in_seconds=SOS_CODE_TTL_SECONDS,
    )

    return f"{settings.APP_BASE_URL}/sos?{urlencode({'code': code})}", None


def peek_sos_link(code) -> SosLink | None:
    """The link ``code`` names while it can still be redeemed, else None.

    Reading does not use the code up: a caller that is not its operator
    leaves it for the operator.
    """
    if not _is_code_shaped(code):
        return None
    stored = cache.get(_CODE_KEY.format(_code_digest(code)))
    if not isinstance(stored, dict) or "operator_id" not in stored:
        return None
    return {
        "target_user_id": str(stored["target_user_id"]),
        "operator_id": str(stored["operator_id"]),
        "source": str(stored["source"]),
    }


def claim_sos_link(code: str) -> bool:
    """Use ``code`` up. True for exactly one caller, also under concurrency."""
    digest = _code_digest(code)
    if not cache.add(_CLAIM_KEY.format(digest), True, timeout=SOS_CODE_TTL_SECONDS):
        return False
    cache.delete(_CODE_KEY.format(digest))
    return True


def start_sos_session_from_link(
    link: SosLink, *, operator: User
) -> tuple[SosSession, None] | tuple[None, str]:
    """Mint the session a claimed link names; return (session, refusal reason).

    The target is read again: a user deactivated or made staff since the link
    was issued gets no session.
    """
    try:
        target = User.objects.select_related("organization").get(
            id=link["target_user_id"], is_active=True
        )
    except (User.DoesNotExist, ValidationError, ValueError):
        return None, "target_unavailable"

    try:
        session = start_sos_session(target, source=link["source"], operator=operator)
    except SosTargetForbidden:
        return None, "target_privileged"
    except CredentialStateChanged:
        return None, "target_credentials_changed"
    return session, None
