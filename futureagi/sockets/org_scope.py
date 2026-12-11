"""Resolve the browser's selected organization without widening its credential.

SAML credentials are bound to one organization. Other WebSocket sessions use
the account's first active membership; the legacy organization field counts
only for an account with no membership rows at all, as HTTP authentication
rules. An account whose memberships are all inactive has no organization.
"""

from urllib.parse import parse_qs
from uuid import UUID

from channels.db import database_sync_to_async


async def resolve_socket_organization(scope, user):
    """Return the organization allowed by this socket's credential."""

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
        return membership.organization_id
    from tfc.utils.tenant_scope import user_organization

    organization = user_organization(user)
    return organization.id if organization is not None else None


def organization_membership_is_active(user_id, organization_id) -> bool:
    """Return True when ``user_id`` holds an active membership in ``organization_id``."""

    if not user_id or not organization_id:
        return False
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User

    memberships = OrganizationMembership._base_manager.filter(user_id=user_id)
    if memberships.exists():
        return memberships.filter(
            organization_id=organization_id, is_active=True, deleted=False
        ).exists()
    return User._base_manager.filter(
        pk=user_id, organization_id=organization_id, is_active=True
    ).exists()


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
    org_or_id = membership_organization(user)
    if org_or_id is None:
        return None
    return getattr(org_or_id, "id", org_or_id)


def epoch_updates_group(organization_id) -> str:
    """Return the Channels group name carrying Epoch updates for ``organization_id``."""
    return f"epoch_updates_{organization_id}"
