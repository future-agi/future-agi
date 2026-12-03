"""Resolve the user an organization API key acts as."""

from __future__ import annotations

from typing import Any

from django.db.models import Case, Exists, OuterRef, Q, Value, When

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

# One answer for every refusal, so a caller cannot tell a wrong key pair from a
# key whose user can no longer act.
INVALID_API_KEY_MESSAGE = "Invalid API key or secret key"


def active_organization_owner(organization_id: Any) -> User | None:
    """An active owner of an organization, or ``None``.

    An owner holds an active membership at the owner level; the role string
    decides only when the membership has no level. Owners whose own
    organization is this one come first, then the earliest created, so code
    that reads ``user.organization`` sees the key's organization when it can. An
    account that predates memberships, and has no membership row for this
    organization at all, is an owner through its legacy organization link and
    role, as ``User.get_membership_level`` treats it.
    """
    owner_user_ids = (
        OrganizationMembership.no_workspace_objects.filter(
            organization_id=organization_id, is_active=True
        )
        .filter(
            Q(level=Level.OWNER) | Q(level__isnull=True, role=OrganizationRoles.OWNER)
        )
        .values("user_id")
    )
    home_first = Case(
        When(organization_id=organization_id, then=Value(0)), default=Value(1)
    )
    owner: User | None = (
        User.objects.select_related("organization")
        .filter(pk__in=owner_user_ids, is_active=True)
        .order_by(home_first, "created_at", "pk")
        .first()
    )
    if owner is not None:
        return owner
    any_membership = OrganizationMembership._base_manager.filter(
        organization_id=organization_id, user_id=OuterRef("pk")
    )
    legacy_owner: User | None = (
        User.objects.select_related("organization")
        .filter(
            organization_id=organization_id,
            organization_role=OrganizationRoles.OWNER,
            is_active=True,
        )
        .filter(~Exists(any_membership))
        .order_by("created_at", "pk")
        .first()
    )
    return legacy_owner


def api_key_user(org_api_key: OrgApiKey, *, minter_acts: bool = False) -> User | None:
    """The active user ``org_api_key`` acts as, or ``None`` to refuse the key.

    A system key acts as an active owner of its organization. With
    ``minter_acts``, a coding agent key acts as the user who made it. Any other
    key acts as its own user. A missing or deactivated user gives ``None``.
    """
    if org_api_key.type == "system":
        return active_organization_owner(org_api_key.organization_id)
    user: User | None
    if minter_acts and org_api_key.type == "coding_agent":
        user = org_api_key.minted_by
    else:
        user = org_api_key.user
    if user is None or not user.is_active:
        return None
    return user
