"""SOS (support impersonation) session minting.

The Django admin view, where the operator is the signed-in staff user, routes
through here so that every mint leaves a record.

This is a convention, not an invariant. `issue_sos_tokens` remains callable
directly, so a future caller could mint a pair with no audit line; the ruff
banned-api rule on that import is what keeps the convention honest in CI.
Both rows of a pair carry `SOS_ORIGIN`, so the session never adds a sign-in
factor, mints a key or approves a connected app. The rows do not record who
minted them: making the audit unforgeable needs an `issued_by` column on
AuthToken, which is tracked as follow-up work.
"""

from typing import TypedDict
from urllib.parse import urlencode

import structlog
from django.conf import settings
from django.core.exceptions import ValidationError

from accounts.models.user import User
from accounts.services.handoff_exchange import (
    KIND_SOS,
    new_binder,
)
from accounts.services.handoff_exchange import issue as issue_handoff_code
from accounts.services.token_service import CredentialStateChanged, issue_sos_tokens

logger = structlog.get_logger(__name__)


class SosTokens(TypedDict):
    access: str
    refresh: str | None


def start_sos_session(
    target: User,
    *,
    source: str,
    operator: User | None = None,
    include_refresh: bool = True,
) -> SosTokens:
    """Mint an SOS token pair for ``target`` and emit the audit line.

    ``operator`` is the staff user starting the session, or None when the
    caller authenticated with the shared API key — recorded as such rather
    than omitted, so an unattributable mint is visible in the log.

    Returns: {'access': encrypted_token, 'refresh': encrypted_token}
    """
    tokens = issue_sos_tokens(target, include_refresh=include_refresh)

    logger.warning(
        "sos_login_started",
        operator_id=str(operator.id) if operator is not None else None,
        operator_email=getattr(operator, "email", None),
        target_user_id=str(target.id),
        target_email=target.email,
        target_organization=getattr(target.organization, "name", None),
        source=source,
    )

    return tokens


def build_bound_sos_handoff(
    user_id: str, *, source: str, operator: User | None = None
) -> tuple[str, str, str, None] | tuple[None, None, None, str]:
    """Resolve ``user_id``, mint an access-only SOS session, and return a browser-bound handoff.

    Returns ``(url, code, binder, None)`` on success or ``(None, None, None, error)``
    on refusal. Raw tokens are never placed in the URL; callers must attach ``binder``
    to the issuing browser's response via ``set_binder_cookie``.
    """
    try:
        target = User.objects.select_related("organization").get(
            id=user_id, is_active=True
        )
    except (User.DoesNotExist, ValidationError, ValueError):
        return None, None, None, "Active user not found."

    if (
        operator is not None
        and not operator.is_superuser
        and (target.is_superuser or target.is_staff)
    ):
        return (
            None,
            None,
            None,
            "Only superusers may impersonate staff or superuser accounts.",
        )

    if not settings.APP_BASE_URL:
        return (
            None,
            None,
            None,
            "APP_URL is not configured — cannot build the SOS handoff URL.",
        )

    try:
        tokens = start_sos_session(
            target, source=source, operator=operator, include_refresh=False
        )
    except CredentialStateChanged:
        return (
            None,
            None,
            None,
            "This user's sign-in state just changed. Search again and retry.",
        )

    binder = new_binder()
    code = issue_handoff_code(
        KIND_SOS,
        {"access": tokens["access"], "refresh": None},
        binder=binder,
    )
    params = urlencode({"code": code})
    return f"{settings.APP_BASE_URL}/sos?{params}", code, binder, None


def build_sos_handoff_url(
    user_id: str, *, source: str, operator: User | None = None
) -> tuple[str, None] | tuple[None, str]:
    """Return a browser-bound SOS handoff URL (or an error message)."""
    url, _code, _binder, error = build_bound_sos_handoff(
        user_id, source=source, operator=operator
    )
    if error is not None:
        return None, error
    return url, None
