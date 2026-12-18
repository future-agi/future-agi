"""Individual principal checks for per-user MCP credential visibility.

Keeps person-owned user/MCP keys and bearer sessions separate from service or
organization-wide API keys so shared system keys cannot impersonate an
individual member.
"""

from rest_framework.permissions import BasePermission

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership

PERSON_KEY_TYPES = frozenset({"user", "mcp"})


def is_individual(user: object) -> bool:
    """Return whether ``user`` is a persisted, currently active person."""
    return (
        isinstance(user, User)
        and User.objects.filter(pk=user.pk, is_active=True).exists()
    )


def is_individual_member(
    user: object, org: object, *, allow_legacy: bool = True
) -> bool:
    """Return whether ``user`` is an active individual member of ``org``."""
    if org is None or not is_individual(user):
        return False
    assert isinstance(user, User)
    org_pk = getattr(org, "pk", None)
    if org_pk is None:
        return False
    # Include soft-deleted history: a removed member is not a legacy account.
    memberships = OrganizationMembership.all_objects.filter(
        user_id=user.pk, organization_id=org_pk
    )
    if memberships.filter(is_active=True, deleted=False).exists():
        return True
    return bool(
        allow_legacy
        and not memberships.exists()
        and User.objects.filter(pk=user.pk, organization_id=org_pk).exists()
    )


class IsIndividualPrincipal(BasePermission):
    """Require an active individual user, not an org/system API key."""

    message = "Sign in as an individual to manage an account."
    code = "individual_required"

    def has_permission(self, request, view) -> bool:
        key = getattr(request, "org_api_key", None)
        return is_individual(request.user) and (
            key is None
            or (key.type in PERSON_KEY_TYPES and key.user_id == request.user.pk)
        )
