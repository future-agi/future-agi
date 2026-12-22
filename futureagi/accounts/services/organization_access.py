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


def pending_invite_levels(
    user: User | None,
    organization: Organization | None,
    *,
    for_update: bool = False,
) -> list[int]:
    """Return pending invite levels targeting ``user`` in ``organization``.

    When ``for_update`` is True, acquires row locks in primary-key order so
    callers holding account locks preserve the canonical lock ordering
    (accounts -> pending invites -> organization memberships).
    """
    if user is None or organization is None:
        return []

    from django.db.models import Exists, Q
    from django.db.models.functions import Collate, Lower

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    pending = OrganizationInvite.objects.filter(
        organization=organization,
        status=InviteStatus.PENDING,
    )
    if for_update:
        pending = pending.select_for_update()
    email = user.email or ""
    if email and email.isascii():
        mailbox = email.lower()
        siblings = (
            User.objects.alias(mailbox=Lower(Collate("email", "C")))
            .filter(mailbox=mailbox)
            .exclude(pk=user.pk)
        )
        matched = pending.alias(mailbox=Lower(Collate("target_email", "C"))).filter(
            Q(accepted_by_id=user.pk)
            | (
                Q(accepted_by__isnull=True)
                & (Q(target_email=email) | (Q(mailbox=mailbox) & ~Exists(siblings)))
            )
        )
        return [
            int(lvl) for lvl in matched.order_by("pk").values_list("level", flat=True)
        ]
    fallback = pending.filter(
        Q(accepted_by_id=user.pk) | Q(accepted_by__isnull=True, target_email=email)
    )
    return [int(lvl) for lvl in fallback.order_by("pk").values_list("level", flat=True)]


def target_membership_level(
    user: User | None,
    organization: Organization | None,
    *,
    include_pending_invites: bool = False,
) -> int:
    """Return a target user's organization level across active, inactive, and
    optionally pending-invite state.

    Reads the live membership row in ``organization`` whether or not it is
    active, so members waiting on a pending invite or deactivated members retain
    the level stored on their membership row. Falls back to the legacy
    ``User.organization_role`` field only when no membership rows exist for the
    organization. When ``include_pending_invites`` is True, pending invite
    levels in ``organization`` are included via ``max``.
    """
    if user is None or organization is None:
        return 0

    from accounts.models.organization_membership import OrganizationMembership

    base_level = 0
    membership = (
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        )
        .order_by("-is_active", "-updated_at")
        .first()
    )
    if membership is not None:
        base_level = int(membership.level_or_legacy)
    elif not OrganizationMembership._base_manager.filter(
        user=user, organization=organization
    ).exists():
        if user.organization_id == organization.id:
            base_level = int(
                Level.ORG_STRING_TO_LEVEL.get(
                    user.organization_role or "", Level.VIEWER
                )
            )

    if include_pending_invites:
        invite_levels = pending_invite_levels(user, organization)
        if invite_levels:
            return max(base_level, max(invite_levels))
    return base_level


def can_manage_member(
    actor: User | None,
    target: User | None,
    organization: Organization | None,
    *,
    actor_level: int | None = None,
    target_level: int | None = None,
    include_pending_invites: bool = False,
) -> bool:
    """Return whether ``actor`` may manage ``target`` in ``organization``.

    Shared role check for member removal (single and bulk) and deactivation:
    an Owner may act on any member, while an Admin may act only on members
    strictly below their own organization level.
    """
    resolved_actor = (
        membership_level(actor, organization) if actor_level is None else actor_level
    )
    if resolved_actor < Level.ADMIN:
        return False
    if resolved_actor >= Level.OWNER:
        return True
    resolved_target = (
        target_membership_level(
            target,
            organization,
            include_pending_invites=include_pending_invites,
        )
        if target_level is None
        else target_level
    )
    return resolved_actor > resolved_target


def is_organization_admin(user: User | None, organization: Organization | None) -> bool:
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
