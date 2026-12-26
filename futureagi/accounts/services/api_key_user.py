"""Resolve the user an organization API key acts as."""

from __future__ import annotations

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User

# One answer for every refusal, so a caller cannot tell a wrong key pair from a
# key whose user can no longer act.
INVALID_API_KEY_MESSAGE = "Invalid API key or secret key"
# Key types whose user is null: the user who minted the key acts for it.
MINTER_ACTS_KEY_TYPES = frozenset({"coding_agent", "rl_trainer"})
# Machine keys: an organization's Require-2FA policy never checks the acting user.
TWO_FACTOR_EXEMPT_KEY_TYPES = frozenset({"system", "coding_agent", "rl_trainer"})


def system_key_user(org_api_key: OrgApiKey) -> User | None:
    """The user a system key acts as, or ``None`` to refuse the key.

    The earliest created user (``created_at``, then ``pk``) whose own
    organization is the key's organization, whatever that user's state: the
    user the key acted as before. When no user links directly to the key's
    organization (for example, an all-invited organization or one whose
    creator keeps their primary link elsewhere), falls back to the earliest
    ``OrganizationMembership`` of the organization (``created_at``, then
    ``pk``), whatever its state. The key is refused unless that user's
    account is active and they hold an active, non-deleted membership of the
    organization. It never acts as a later user instead; the role is not
    checked.
    """
    organization_id = org_api_key.organization_id
    user: User | None = (
        User.objects.select_related("organization")
        .filter(organization_id=organization_id)
        .order_by("created_at", "pk")
        .first()
    )
    if user is None:
        membership = (
            OrganizationMembership._base_manager.select_related(
                "user", "user__organization"
            )
            .filter(organization_id=organization_id)
            .order_by("created_at", "pk")
            .first()
        )
        if (
            membership is None
            or not membership.is_active
            or membership.deleted
            or membership.user is None
            or not membership.user.is_active
        ):
            return None
        return membership.user
    if not user.is_active:
        return None
    is_member = OrganizationMembership.no_workspace_objects.filter(
        user_id=user.pk,
        organization_id=organization_id,
        is_active=True,
        deleted=False,
    ).exists()
    return user if is_member else None


def api_key_user(org_api_key: OrgApiKey, *, minter_acts: bool = False) -> User | None:
    """The active user ``org_api_key`` acts as, or ``None`` to refuse the key.

    A system key acts as the user ``system_key_user`` picks. With
    ``minter_acts``, a coding agent or RL trainer key acts as the user who made
    it. Any other key acts as its own user. A missing or deactivated user gives
    ``None``.
    """
    if org_api_key.type == "system":
        return system_key_user(org_api_key)
    user: User | None
    if minter_acts and org_api_key.type in MINTER_ACTS_KEY_TYPES:
        user = org_api_key.minted_by
    else:
        user = org_api_key.user
    if user is None or not user.is_active:
        return None
    return user
