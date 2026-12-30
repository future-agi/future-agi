"""Resolve the browser's selected organization without widening its credential.

Without an explicit selection, a socket follows the user's current
OrganizationMembership rows, as HTTP authentication does. The legacy
``user.organization`` FK only identifies accounts that predate membership rows:
a removed member keeps that FK next to a deactivated membership and must not
regain the former organization's broadcast or targeted groups through it.
"""

from urllib.parse import parse_qs
from uuid import UUID

import structlog
from channels.db import database_sync_to_async

logger = structlog.get_logger(__name__)


async def resolve_socket_organization(scope, user):
    """Return the organization allowed by this socket's credential.

    A launch-waitlisted organization resolves to None, so every caller's
    existing "no organization" refusal applies.
    """
    from accounts.waitlist.gate import org_is_gated, waitlist_env_enabled

    org_id = await _socket_organization_id(scope, user)
    if (
        org_id is not None
        and waitlist_env_enabled()
        and await database_sync_to_async(org_is_gated)(org_id)
    ):
        return None
    return org_id


async def _socket_organization_id(scope, user):
    requested: UUID | None = None
    try:
        values = parse_qs(
            scope.get("query_string", b"").decode(), keep_blank_values=True
        ).get("organization_id")
        if values is not None:
            if len(values) != 1:
                return None
            requested = UUID(values[0])
    except (UnicodeError, ValueError):
        return None

    auth_scope = scope.get("auth_scope")
    if auth_scope is not None:
        if requested is not None and str(requested) != str(auth_scope.org_id):
            return None
        return auth_scope.org_id
    if requested is not None:
        return await _resolve_requested_socket_organization(user, requested)
    return await _resolve_legacy_socket_organization(user)


def membership_organization(user):
    """Return the user's current organization from the membership model.

    Mirrors ``APIKeyAuthentication._resolve_organization``: the first active
    membership wins, and the legacy FK is used only when the user has no
    membership rows at all. Synchronous; call it from a database thread.
    """

    if user is None:
        return None
    from accounts.models.organization_membership import OrganizationMembership

    memberships = OrganizationMembership._base_manager.filter(user=user)
    membership = (
        memberships.filter(is_active=True, deleted=False)
        .select_related("organization")
        .first()
    )
    if membership is not None:
        return membership.organization
    if getattr(user, "organization_id", None) is not None and not memberships.exists():
        return user.organization
    return None


def organization_membership_is_active(user_id, organization_id):
    """Return whether the user still belongs to the socket's organization.

    The rule connect applies: an active membership row for the organization,
    or the legacy FK for an account with no membership rows at all. An
    inactive user belongs to no organization. Synchronous; call it from a
    database thread.
    """

    if user_id is None or organization_id is None:
        return False
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User

    user = (
        User.objects.filter(pk=user_id, is_active=True)
        .values("organization_id")
        .first()
    )
    if user is None:
        return False
    memberships = OrganizationMembership._base_manager.filter(user_id=user_id)
    if memberships.filter(
        organization_id=organization_id, is_active=True, deleted=False
    ).exists():
        return True
    return (
        user["organization_id"] is not None
        and str(user["organization_id"]) == str(organization_id)
        and not memberships.exists()
    )


@database_sync_to_async
def _resolve_requested_socket_organization(user, organization_id):
    from accounts.models import Organization

    if user is None:
        return None
    organization = Organization.objects.filter(id=organization_id).first()
    if organization is not None and user.can_access_organization(organization):
        return organization.id
    return None


@database_sync_to_async
def _resolve_legacy_socket_organization(user):
    organization = membership_organization(user)
    return organization.id if organization is not None else None


def epoch_updates_group(organization_id) -> str:
    """Return the Channels group name carrying Epoch updates for ``organization_id``."""

    return f"epoch_updates_{organization_id}"


def environment_updates_group(organization_id, workspace_id=None) -> str:
    """Return the Channels group name carrying Environment status updates.

    Scoped to ``(organization_id, workspace_id)`` when ``workspace_id`` is set;
    unscoped rows (``workspace_id is None``) publish to the organization group.
    """

    if workspace_id is not None:
        return f"env_updates_{organization_id}_{workspace_id}"
    return f"env_updates_{organization_id}"


def epoch_updates_environment_group(organization_id, environment_id) -> str:
    """Return the Channels group name carrying Epoch updates for one environment."""

    return f"epoch_updates_{organization_id}_env_{environment_id}"


ORG_2FA_CLOSE_CODE = 4003
ORG_2FA_CLOSE_REASON = "2fa_required"


def organization_2fa_allowed(user, organization_id) -> bool:
    """Return whether a resolved WebSocket organization permits this user."""
    from django.core.exceptions import ValidationError

    from accounts.middleware.require_2fa import evaluate_org_2fa_policy
    from accounts.models.organization import Organization

    if user is None or organization_id is None:
        return False
    if not hasattr(user, "_meta"):
        return True
    try:
        organization = Organization.objects.filter(pk=organization_id).first()
    except (TypeError, ValueError, ValidationError):
        return True
    if organization is None:
        return True
    decision, _grace_end = evaluate_org_2fa_policy(user, organization)
    return decision in {"allow", "grace"}


@database_sync_to_async
def check_socket_org_2fa(user, organization_id) -> bool:
    return organization_2fa_allowed(user, organization_id)


async def refuse_org_2fa_socket(
    consumer, organization_id, *, close_code=ORG_2FA_CLOSE_CODE
) -> bool:
    """Close a socket refused by its organization's Require-2FA policy."""
    if organization_id is None:
        return False
    try:
        allowed = bool(
            await check_socket_org_2fa(consumer.scope.get("user"), organization_id)
        )
    except Exception as exc:  # noqa: BLE001 - membership guard retries on delivery
        logger.error(
            "socket_org_2fa_check_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        membership = getattr(consumer, "_membership", None)
        if membership is not None:
            membership.closed = True
        await consumer.accept()
        await consumer.close(code=1011)
        return True
    membership = getattr(consumer, "_membership", None)
    if membership is not None and hasattr(membership, "cache_org_2fa"):
        membership.cache_org_2fa(allowed)
    if allowed:
        return False
    logger.info(
        "websocket_connect_refused",
        reason=ORG_2FA_CLOSE_REASON,
        route=consumer.scope.get("path"),
        organization_id=str(organization_id),
    )
    if membership is not None:
        membership.closed = True
    await consumer.accept()
    await consumer.base_send(
        {
            "type": "websocket.close",
            "code": close_code,
            "reason": ORG_2FA_CLOSE_REASON,
        }
    )
    return True
