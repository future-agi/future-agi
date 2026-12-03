"""Resolve the user an organization API key acts as."""

from __future__ import annotations

from django.db.models import Exists, OuterRef

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User

# One answer for every refusal, so a caller cannot tell a wrong key pair from a
# key whose user can no longer act.
INVALID_API_KEY_MESSAGE = "Invalid API key or secret key"


def system_key_user(org_api_key: OrgApiKey) -> User | None:
    """The user a system key acts as, or ``None`` to refuse the key.

    The earliest created user (``created_at``, then ``pk``) whose account is
    active, whose own organization is the key's organization, and who holds an
    active membership in it. This is the user the key acted as before, less
    users that are deactivated or no longer members; the role is not checked.
    """
    organization_id = org_api_key.organization_id
    active_membership = OrganizationMembership.no_workspace_objects.filter(
        user_id=OuterRef("pk"),
        organization_id=organization_id,
        is_active=True,
        deleted=False,
    )
    user: User | None = (
        User.objects.select_related("organization")
        .filter(organization_id=organization_id, is_active=True)
        .filter(Exists(active_membership))
        .order_by("created_at", "pk")
        .first()
    )
    return user


def api_key_user(org_api_key: OrgApiKey, *, minter_acts: bool = False) -> User | None:
    """The active user ``org_api_key`` acts as, or ``None`` to refuse the key.

    A system key acts as the user ``system_key_user`` picks. With
    ``minter_acts``, a coding agent key acts as the user who made it. Any other
    key acts as its own user. A missing or deactivated user gives ``None``.
    """
    if org_api_key.type == "system":
        return system_key_user(org_api_key)
    user: User | None
    if minter_acts and org_api_key.type == "coding_agent":
        user = org_api_key.minted_by
    else:
        user = org_api_key.user
    if user is None or not user.is_active:
        return None
    return user
