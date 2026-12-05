"""SOS (support impersonation) session minting.

The Django admin view, where the operator is the signed-in staff user, routes
through here so that every mint leaves a record: an AuditLog row written in the
same transaction as the tokens, so no pair exists without one.

`issue_sos_tokens` remains callable directly; the ruff banned-api rule on that
import keeps callers routed through here.

The tokens never travel in a URL. The hand-off URL carries a random one-time
code in its fragment; the frontend's /sos page exchanges it for the tokens
(`redeem_handoff_code`) once, within a few minutes.
"""

import secrets
from typing import TypedDict
from urllib.parse import urlencode

import structlog
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.token_service import issue_sos_tokens

logger = structlog.get_logger(__name__)

# Members of this Django group (and superusers) may start support sessions.
SOS_OPERATORS_GROUP = "SOS operators"
# How long a hand-off code can be exchanged for its tokens.
HANDOFF_CODE_TTL_SECONDS = 300
_HANDOFF_KEY = "sos_handoff:{}"


class SosTargetRefused(ValueError):
    """The account may not be entered through a support session."""


def target_organization(target: User) -> Organization | None:
    """The organization a session for ``target`` acts in, or None.

    Same order as request authentication: the first active membership, then
    the ``User.organization`` link, but only for an account with no membership
    rows at all. A user who joined another organization and left the first
    one still has the first in that link.
    """
    membership = (
        OrganizationMembership.no_workspace_objects.filter(user=target, is_active=True)
        .select_related("organization")
        .first()
    )
    if membership is not None:
        return membership.organization
    if not OrganizationMembership.no_workspace_objects.filter(user=target).exists():
        return target.organization
    return None


def refused_target_reason(
    target: User, organization: Organization | None
) -> str | None:
    """Why ``target`` may not be entered, or None.

    Staff and superuser accounts are never entered: a support session must not
    reach the accounts that run support. An account with no organization
    (``organization``, from ``target_organization``) has nowhere to record the
    hand-off.
    """
    if target.is_staff or target.is_superuser:
        return "Support login is not available for staff accounts."
    if organization is None:
        return "Support login needs the user to belong to an organization."
    return None


class SosTokens(TypedDict):
    access: str
    refresh: str


def start_sos_session(
    target: User, *, source: str, operator: User | None = None
) -> SosTokens:
    """Mint an SOS token pair for ``target`` and emit the audit line.

    ``operator`` is the staff user starting the session, or None when the
    caller authenticated with the shared API key — recorded as such rather
    than omitted, so an unattributable mint is visible in the log.

    Returns: {'access': encrypted_token, 'refresh': encrypted_token}
    """
    organization = target_organization(target)
    reason = refused_target_reason(target, organization)
    if reason or organization is None:
        raise SosTargetRefused(reason or "Support login is not available.")
    with transaction.atomic():
        AuditLog.objects.create(
            organization=organization,
            actor=operator,
            action=AuditAction.SOS_LOGIN_STARTED,
            scope=AuditScope.ORGANIZATION,
            target_id=target.id,
            metadata={"source": source},
        )
        tokens = issue_sos_tokens(target)

    logger.warning(
        "sos_login_started",
        operator_id=str(operator.id) if operator is not None else None,
        operator_email=getattr(operator, "email", None),
        target_user_id=str(target.id),
        target_email=target.email,
        target_organization=organization.name,
        source=source,
    )

    return tokens


def build_sos_handoff_url(
    user_id: str, *, source: str, operator: User | None = None
) -> tuple[str, None] | tuple[None, str]:
    """Resolve ``user_id``, mint a session, and return (url, error_message).

    Exactly one of the two is non-None. Callers decide how to surface the
    error — a redirect with a message for the browser flow, JSON for the
    copy-link flow.
    """
    try:
        target = User.objects.select_related("organization").get(
            id=user_id, is_active=True
        )
    except (User.DoesNotExist, ValidationError, ValueError):
        return None, "Active user not found."

    if not settings.APP_BASE_URL:
        return None, "APP_URL is not configured — cannot build the SOS handoff URL."

    try:
        tokens = start_sos_session(target, source=source, operator=operator)
    except SosTargetRefused as refused:
        return None, str(refused)
    code = secrets.token_urlsafe(32)
    cache.set(_HANDOFF_KEY.format(code), dict(tokens), timeout=HANDOFF_CODE_TTL_SECONDS)

    # A fragment never reaches a server, so the code stays out of access logs.
    return f"{settings.APP_BASE_URL}/sos#{urlencode({'code': code})}", None


def redeem_handoff_code(code: str) -> SosTokens | None:
    """The tokens a hand-off code stands for, once; None if unknown or used."""
    key = _HANDOFF_KEY.format(code)
    tokens = cache.get(key)
    # Only the caller whose delete removed the entry gets the tokens, so two
    # concurrent exchanges of one code cannot both succeed.
    if not tokens or not cache.delete(key):
        return None
    return SosTokens(access=tokens["access"], refresh=tokens["refresh"])
