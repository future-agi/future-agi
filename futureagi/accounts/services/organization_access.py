from __future__ import annotations

from typing import TYPE_CHECKING

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.user import User
from tfc.constants.levels import Level

if TYPE_CHECKING:
    from accounts.models.organization_membership import OrganizationMembership


def membership_level(user: User | None, organization: Organization | None) -> int:
    if user is None or organization is None:
        return 0
    return user.get_membership_level(organization) or 0


def is_organization_admin(
    user: User | None, organization: Organization | None
) -> bool:
    return membership_level(user, organization) >= Level.ADMIN


def can_switch_key(user: User, api_key: OrgApiKey, is_admin: bool) -> bool:
    creator_id = {
        "user": api_key.user_id,
        "mcp": api_key.user_id,
        "coding_agent": api_key.minted_by_id,
        "rl_trainer": api_key.minted_by_id,
    }.get(api_key.type)
    return is_admin or (creator_id is not None and creator_id == user.id)


def select_login_membership(user: User) -> OrganizationMembership | None:
    """Pick the active organization membership to land in on password login.

    Precedence:
    1. The user's last selected organization (``selected_organization_id`` or
       ``currentOrganizationId`` in ``user.config``), if they still hold an
       active membership in it.
    2. Otherwise, the active membership with the highest organization role
       level (``level_or_legacy``: Owner > Admin > Member > Viewer), breaking
       ties by oldest ``created_at`` and ``pk``.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.waitlist.gate import org_is_gated, waitlist_env_enabled

    memberships = list(
        OrganizationMembership.no_workspace_objects.filter(user=user, is_active=True)
        .select_related("organization")
        .order_by("created_at", "pk")
    )
    if not memberships:
        return None

    if waitlist_env_enabled():
        # The gate is per org: prefer an org this user can work in.
        ungated = [m for m in memberships if not org_is_gated(m.organization)]
        if ungated:
            memberships = ungated

    config = user.config if isinstance(user.config, dict) else {}
    preferred_org_id = config.get("selected_organization_id") or config.get(
        "currentOrganizationId"
    )
    if preferred_org_id:
        preferred_str = str(preferred_org_id)
        for membership in memberships:
            if str(membership.organization_id) == preferred_str:
                return membership

    return max(memberships, key=lambda m: m.level_or_legacy)
