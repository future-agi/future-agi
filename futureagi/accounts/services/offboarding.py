"""Remove one tenant's access, never the shared person or their other tenants.

There is deliberately no zero-membership check here. Membership creation and
reactivation have multiple writers that do not share an identity lock; observing
zero rows is not proof that it is safe to deactivate the person. Retain the
identity even at zero (login then offers org setup), rather than racing another
organization's grant. Global identity erasure belongs to a separate platform flow.
"""

from functools import partial

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import (
    WorkspaceMembership,
    effective_seat_level,
    seat_admits_workspace_admin,
)
from accounts.services.personal_key_lifecycle import revoke_personal_keys
from tfc.routers import primary_required
from tfc.utils.audit import log_audit


def organization_level(user, organization):
    """Rank ``user`` in ``organization``: the live membership, else any stored one."""
    from accounts.utils import resolve_org_role
    from tfc.constants.levels import Level

    memberships = OrganizationMembership._base_manager.filter(
        user=user, organization=organization
    )
    live = memberships.filter(is_active=True, deleted=False).first()
    if live is not None:
        return live.level_or_legacy
    stored = [membership.level_or_legacy for membership in memberships]
    if stored:
        return max(stored)
    return Level.STRING_TO_LEVEL.get(resolve_org_role(user, organization), 0)


def actor_outranks(actor_role, target_user, organization):
    """MemberRemoveAPIView's rule (CanManageTargetUser): an Owner may act on
    anyone, the last-owner guard aside; everyone else only strictly below."""
    from tfc.constants.levels import Level

    actor_level = Level.STRING_TO_LEVEL.get(actor_role, 0)
    if actor_level >= Level.OWNER:
        return True
    return actor_level > organization_level(target_user, organization)


def _seat_level(user, workspace):
    """The rank of ``user``'s live seat in ``workspace`` (see
    ``effective_seat_level``), or 0 without one."""
    seat = WorkspaceMembership._base_manager.filter(
        workspace=workspace, user=user, is_active=True, deleted=False
    ).first()
    return effective_seat_level(seat)


def holds_workspace_admin_seat(user, workspace):
    """``user``'s live seat in ``workspace`` makes it a Workspace Admin (see
    ``seat_admits_workspace_admin``)."""
    seat = WorkspaceMembership._base_manager.filter(
        workspace=workspace, user=user, is_active=True, deleted=False
    ).first()
    return seat_admits_workspace_admin(seat)


def may_grant_seat(actor, organization, workspace, level):
    """``actor`` may give someone a seat at ``level`` in ``workspace``. An
    organization Admin or Owner may, up to Workspace Admin. Anyone else only
    from a Workspace Admin seat there, and only below its own rank."""
    from tfc.constants.levels import Level

    if organization_level(actor, organization) >= Level.ADMIN:
        return level <= Level.WORKSPACE_ADMIN
    if not holds_workspace_admin_seat(actor, workspace):
        return False
    return level < _seat_level(actor, workspace)


def workspace_rank(actor_role, actor, workspace):
    """The actor's standing in ``workspace``: an organization Admin or Owner
    ranks by that role; anyone else only by their own live seat there."""
    from tfc.constants.levels import Level

    org_rank = Level.STRING_TO_LEVEL.get(actor_role, 0)
    if org_rank >= Level.ADMIN:
        return org_rank
    return _seat_level(actor, workspace)


def actor_outranks_in_workspace(actor_role, actor, target_user, workspace):
    """``actor_outranks`` for a seat in one workspace. Organization Admins and
    Owners, and targets ranked Admin or above, follow it. Otherwise the actor
    must administer the workspace and its seat there must be strictly above
    the target's, as WorkspaceMemberRoleUpdateAPIView requires; nobody below
    Admin acts on their own seat."""
    from tfc.constants.levels import Level

    organization = workspace.organization
    if (
        Level.STRING_TO_LEVEL.get(actor_role, 0) >= Level.ADMIN
        or organization_level(target_user, organization) >= Level.ADMIN
    ):
        return actor_outranks(actor_role, target_user, organization)
    actor_seat = workspace_rank(actor_role, actor, workspace)
    return holds_workspace_admin_seat(actor, workspace) and actor_seat > _seat_level(
        target_user, workspace
    )


@primary_required
@transaction.atomic
def offboard_organization_member(user, organization, *, actor=None, mark_removed=False):
    """Atomically revoke membership, workspace grants and tenant credentials.

    Keep inactive membership rows: auth must not revive a legacy organization FK
    when the last live membership disappears. Query via the base manager so a
    selected workspace cannot hide other grants in the *same* organization.

    Only explicit member removal opts into retained-list visibility.
    Invitation cancellation and provisional access cleanup stay unmarked.
    """
    from accounts.services.team_members import active_owner_count
    from accounts.utils import resolve_org_role
    from tfc.constants.roles import OrganizationRoles

    # All lifecycle routes serialize the owner census with the same real org row.
    type(organization).objects.select_for_update().get(pk=organization.pk)
    if (
        resolve_org_role(user, organization) == OrganizationRoles.OWNER
        and active_owner_count(organization) <= 1
    ):
        raise ValueError("Cannot remove the last owner")
    memberships = OrganizationMembership._base_manager.filter(
        user_id=user.pk, organization_id=organization.pk
    )
    # Snapshot the departing grants before bulk updates bypass their signals.
    # Lock the rows, not the shared identity: foreign memberships stay writable.
    prior_membership = memberships.select_for_update().filter(deleted=False).first()
    workspaces = WorkspaceMembership._base_manager.filter(
        user_id=user.pk, workspace__organization_id=organization.pk
    )
    prior_workspaces = list(
        workspaces.select_for_update()
        .filter(is_active=True, deleted=False)
        .values("workspace_id", "role", "level")
    )
    removed_at = timezone.now()
    updates = {
        "is_active": False,
        "deleted": True,
        "deleted_at": removed_at,
    }
    if mark_removed and hasattr(OrganizationMembership, "removed_at"):
        updates["removed_at"] = removed_at
    if not memberships.update(**updates):
        # Truly legacy accounts can have no membership row at all. A tombstone
        # disables the legacy fallback without mutating the shared User row.
        membership, _ = OrganizationMembership._base_manager.get_or_create(
            user_id=user.pk,
            organization_id=organization.pk,
            defaults={"is_active": False},
        )
        OrganizationMembership._base_manager.filter(pk=membership.pk).update(**updates)

    workspaces.update(is_active=False)
    OrganizationInvite._base_manager.filter(
        target_email__iexact=user.email,
        organization_id=organization.pk,
        status=InviteStatus.PENDING,
    ).update(status=InviteStatus.CANCELLED)

    # log_audit respects mute_audit_signals and falls back to the ambient actor.
    # HTTP callers pass their DRF-authenticated actor explicitly (middleware may
    # have run before token authentication). No foreign grants are logged.
    log_audit(
        organization=organization,
        action="member.removed",
        scope="organization",
        target_id=user.pk,
        changes={
            "role": prior_membership.role
            if prior_membership
            else user.organization_role,
            "level": prior_membership.level if prior_membership else None,
        },
        actor=actor,
    )
    for grant in prior_workspaces:
        log_audit(
            organization=organization,
            action="member.removed",
            scope="workspace",
            target_id=user.pk,
            changes={
                "workspace_id": str(grant["workspace_id"]),
                "role": grant["role"],
                "level": grant["level"],
            },
            actor=actor,
        )

    revoke_organization_credentials(user.pk, organization.pk, actor=actor)
    # Once the removal commits, this member's open sockets for this
    # organization close; a channel-layer failure never fails the removal.
    transaction.on_commit(
        lambda: _close_member_sockets(organization.pk, user.pk), robust=True
    )
    # And no event of the accounts they connected starts an agent here any more.
    transaction.on_commit(
        lambda: _end_member_webhooks(organization.pk, user.pk), robust=True
    )


def _end_member_webhooks(organization_id, user_id):
    from agentcc.services.connector_webhooks import end_member_webhooks

    end_member_webhooks(organization_id, user_id)


def _close_member_sockets(organization_id, user_id):
    try:
        from sockets.member_sockets import close_member_sockets
    except ImportError:
        return
    close_member_sockets(organization_id, user_id)


@primary_required
@transaction.atomic
def revoke_organization_credentials(
    user_id, organization_id, *, using="default", actor=None
):
    """Revoke this tenant's personal and service keys, the AI Gateway keys
    created by the person in this organization (including agent and deployment
    grant keys), and scoped sessions."""
    if organization_id is None:
        raise ValueError("Tenant revocation requires an organization")
    revoke_personal_keys(user_id, organization_id, using=using, actor=actor)
    tokens = AuthToken._base_manager.using(using).filter(
        user_id=user_id,
        scoped_organization_id=organization_id,
        auth_type__in=(AuthTokenType.ACCESS, AuthTokenType.REFRESH),
        is_active=True,
    )
    keys = [f"{kind}_token_{pk}" for pk, kind in tokens.values_list("pk", "auth_type")]
    tokens.update(is_active=False)
    if keys:
        # Do not evict any other tenant's tokens, or unscoped interactive tokens
        # used to switch between tenants. Auth checks live memberships on each
        # request, so those tokens cannot regain access to the departed org.
        # DB token liveness also denies a stale/repopulated cache after commit.
        transaction.on_commit(lambda: cache.delete_many(keys), using=using, robust=True)


@primary_required
@transaction.atomic
def reactivate_organization_member(user, organization, *, actor=None):
    """Restore tenant grants, not a platform-disabled identity or old credentials."""
    from accounts.models.workspace import Workspace
    from tfc.constants.levels import Level

    type(organization).objects.select_for_update().get(pk=organization.pk)
    membership = (
        OrganizationMembership._base_manager.select_for_update()
        .filter(user=user, organization=organization)
        .order_by("deleted", "-created_at", "-pk")
        .first()
    )
    if membership is None:
        raise ValueError("No membership to reactivate")
    membership.is_active = True
    membership.deleted = False
    membership.deleted_at = None
    update_fields = ["is_active", "deleted", "deleted_at"]
    if hasattr(membership, "removed_at"):
        membership.removed_at = None
        update_fields.append("removed_at")
    membership.save(update_fields=update_fields)
    # Restore each seat only when the actor may grant its level in that
    # workspace; the rest stay inactive. Without an actor (a system call)
    # every seat is restored.
    inactive = list(
        WorkspaceMembership._base_manager.filter(
            user=user,
            workspace__organization=organization,
            is_active=False,
            deleted=False,
        ).select_related("workspace")
    )
    grantable = [
        seat.pk
        for seat in inactive
        if actor is None
        or may_grant_seat(actor, organization, seat.workspace, seat.level_or_legacy)
    ]
    if grantable:
        WorkspaceMembership._base_manager.filter(pk__in=grantable).update(
            is_active=True, organization_membership=membership
        )
    if not inactive:
        workspace = Workspace.objects.filter(
            organization=organization, is_default=True, is_active=True
        ).first()
        level = Level.get_default_ws_level(membership.level_or_legacy)
        if workspace and (
            actor is None or may_grant_seat(actor, organization, workspace, level)
        ):
            WorkspaceMembership._base_manager.update_or_create(
                workspace=workspace,
                user=user,
                defaults={
                    "role": Level.to_ws_role(level),
                    "level": level,
                    "organization_membership": membership,
                    "is_active": True,
                    "deleted": False,
                    "deleted_at": None,
                },
            )
    revoke_organization_credentials(user.pk, organization.pk, actor=actor)
    log_audit(
        organization=organization,
        action="member.reactivated",
        scope="organization",
        target_id=user.pk,
        changes={"role": membership.role, "level": membership.level},
        actor=actor,
    )
    return membership


@primary_required
@transaction.atomic
def reinvite_removed_member(
    user, organization, *, role, workspace, workspace_role, actor
):
    """Reissue a pending invitation without overwriting a shared person's password."""
    from accounts.utils import persist_pending_org_invite
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    type(organization).objects.select_for_update().get(pk=organization.pk)
    membership = (
        OrganizationMembership._base_manager.select_for_update()
        .filter(user=user, organization=organization, deleted=True)
        .order_by("-created_at", "-pk")
        .first()
    )
    if membership is None or user.is_active:
        raise ValueError("Re-invitation requires a removed pending identity")
    # An invitation is not an active grant. Its requested privilege lives on
    # OrganizationInvite until the person accepts it.
    membership.role = OrganizationRoles.MEMBER_VIEW_ONLY
    membership.level = Level.VIEWER
    membership.is_active = False
    membership.deleted = False
    membership.deleted_at = None
    membership.invited_by = actor
    update_fields = [
        "role",
        "level",
        "is_active",
        "deleted",
        "deleted_at",
        "invited_by",
    ]
    if hasattr(membership, "removed_at"):
        membership.removed_at = None
        update_fields.append("removed_at")
    membership.save(update_fields=update_fields)
    persist_pending_org_invite(
        organization=organization,
        target_email=user.email,
        org_role=role,
        workspace_role=workspace_role,
        workspaces=[workspace],
        invited_by=actor,
    )
    return user


@primary_required
@transaction.atomic
def readmit_retained_member(
    user, organization, *, role, workspace, workspace_role, actor
):
    """Restore only the explicitly granted org/workspace, never reset a password.

    Called only for an already-active retained identity with a departed membership.
    The old credential rows remain revoked; membership restoration never revives
    old API keys, sessions, or unrelated workspace grants.
    """
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    type(organization).objects.select_for_update().get(pk=organization.pk)
    rows = OrganizationMembership._base_manager.select_for_update().filter(
        user=user, organization=organization
    )
    membership = rows.order_by("deleted", "-created_at", "-pk").first()
    if not user.is_active or membership is None:
        raise ValueError("Re-admission requires a retained active identity")
    if membership.is_active and not membership.deleted:
        raise ValueError("User is already a member of this organization")
    org_role = role or OrganizationRoles.MEMBER_VIEW_ONLY
    membership.role = org_role
    membership.level = Level.STRING_TO_LEVEL[org_role]
    membership.invited_by = actor
    membership.is_active = True
    membership.deleted = False
    membership.deleted_at = None
    update_fields = [
        "role",
        "level",
        "invited_by",
        "is_active",
        "deleted",
        "deleted_at",
    ]
    if hasattr(membership, "removed_at"):
        membership.removed_at = None
        update_fields.append("removed_at")
    membership.save(update_fields=update_fields)
    WorkspaceMembership._base_manager.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "organization_membership": membership,
            "role": workspace_role,
            "level": Level.STRING_TO_LEVEL[workspace_role],
            "invited_by": actor,
            "is_active": True,
            "deleted": False,
            "deleted_at": None,
        },
    )
    log_audit(
        organization=organization,
        action="member.reactivated",
        scope="organization",
        target_id=user.pk,
        changes={"role": membership.role, "level": membership.level},
        actor=actor,
    )
    return user


@primary_required
def hard_erase_member(
    user,
    *,
    organization_ids=None,
    using: str = "default",
    allow_last_owner: bool = False,
):
    """Fail-closed hard erasure of a member's account, memberships, and credentials.

    - Refuses unless called on the default database alias under hard-erase preflight.
    - Refuses if the member is the last active Owner of any organization (unless
      ``allow_last_owner=True`` is explicitly passed by an org-erasure caller).
    - Revokes all AuthTokens, personal/minted OrgApiKeys, gateway keys, MCP OAuth
      grants, and ServiceGrants before deleting the User row inside ``locked_preflight``.
    """
    from django.db import DEFAULT_DB_ALIAS

    from accounts.models.organization import Organization
    from accounts.services.hard_erase import (
        HardEraseRefused,
        _delete_without_recheck,
        authorized_scope,
        locked_preflight,
    )
    from accounts.services.team_members import active_owner_count
    from accounts.utils import resolve_org_role
    from tfc.constants.roles import OrganizationRoles

    if using != DEFAULT_DB_ALIAS:
        raise HardEraseRefused(
            "Hard erase refused: this database alias has not qualified its deletion receivers"
        )
    if (
        user is None
        or getattr(user, "pk", None) is None
        or getattr(user._state, "adding", False)
    ):
        raise HardEraseRefused("Hard erase refused: target user must be persisted")

    memberships = list(
        OrganizationMembership._base_manager.using(using)
        .select_related("organization")
        .filter(user_id=user.pk)
    )
    member_org_ids = {m.organization_id for m in memberships if m.organization_id}
    if user.organization_id:
        member_org_ids.add(user.organization_id)

    if not allow_last_owner:
        for org_id in sorted(member_org_ids):
            org = Organization._base_manager.using(using).filter(pk=org_id).first()
            if (
                org is not None
                and resolve_org_role(user, org) == OrganizationRoles.OWNER
                and active_owner_count(org) <= 1
            ):
                raise HardEraseRefused(
                    "Hard erase refused: cannot erase the last active owner of an organization"
                )

    scope_ids = (
        frozenset(organization_ids)
        if organization_ids is not None
        else frozenset(member_org_ids)
    )

    member_pk = user.pk
    with transaction.atomic(using=using):
        # Revoke all tenant credentials and active sessions before row erasure.
        revoke_personal_keys(member_pk, organization_id=None, using=using)
        for org_id in sorted(member_org_ids):
            revoke_personal_keys(
                member_pk,
                organization_id=org_id,
                using=using,
                revoke_ordinary_gateway_keys=True,
            )

        auth_tokens = AuthToken._base_manager.using(using).filter(user_id=member_pk)
        token_cache_keys = [
            f"{kind}_token_{pk}"
            for pk, kind in auth_tokens.filter(
                auth_type__in=(AuthTokenType.ACCESS, AuthTokenType.REFRESH),
            ).values_list("pk", "auth_type")
        ]
        auth_tokens.update(is_active=False)
        OrganizationInvite._base_manager.using(using).filter(
            target_email__iexact=user.email,
            status=InviteStatus.PENDING,
        ).update(status=InviteStatus.CANCELLED)

        with authorized_scope(scope_ids, using=using):
            with locked_preflight([user], using=using, origin=user) as collector:
                deleted_count, deleted_map = _delete_without_recheck(collector)
                user.pk = None

        transaction.on_commit(
            partial(cache.delete, f"user_auth_cache:{member_pk}"),
            using=using,
            robust=True,
        )
        if token_cache_keys:
            transaction.on_commit(
                partial(cache.delete_many, token_cache_keys),
                using=using,
                robust=True,
            )
    return deleted_count, deleted_map


@primary_required
def hard_erase_organization(
    organization,
    *,
    using: str = "default",
    cancel_stripe_subscriptions: bool = False,
    skip_stripe_check: bool = False,
):
    """Fail-closed hard erasure of an organization and its scoped credentials.

    Before deleting any rows, verifies that no non-ended Stripe subscriptions
    exist for the organization's live or test Stripe customer IDs. Refuses
    fail-closed if Stripe cannot be queried unless ``skip_stripe_check=True``.

    With ``cancel_stripe_subscriptions=True`` they are cancelled as the last step
    before the commit, when the preflight, the deletes and the deferred
    constraints have all passed. A refused erase cancels nothing. A caller with
    its own outer transaction and further steps does the check and the cancel
    itself (see the ``hard_erase_organization`` command).
    """
    from django.db import DEFAULT_DB_ALIAS

    from accounts.models.service_grant import ServiceGrant
    from accounts.services.gateway_content import require_commit_possible
    from accounts.services.hard_erase import (
        HardEraseRefused,
        _delete_without_recheck,
        authorized_scope,
        locked_preflight,
    )
    from accounts.services.hard_erase_stripe import (
        cancel_checked_subscriptions,
        check_stripe_before_erase,
        is_stripe_checked,
        stripe_check_completed,
    )
    from accounts.services.service_grants import revoke_grants

    if using != DEFAULT_DB_ALIAS:
        raise HardEraseRefused(
            "Hard erase refused: this database alias has not qualified its deletion receivers"
        )
    if (
        organization is None
        or getattr(organization, "pk", None) is None
        or getattr(organization._state, "adding", False)
    ):
        raise HardEraseRefused(
            "Hard erase refused: target organization must be persisted"
        )

    stripe_check = None
    if not is_stripe_checked(organization.pk):
        stripe_check = check_stripe_before_erase(
            [organization.pk],
            using=using,
            will_cancel=cancel_stripe_subscriptions,
            skip_stripe_check=skip_stripe_check,
        )

    with stripe_check_completed([organization.pk]):
        with transaction.atomic(using=using):
            revoke_grants(
                ServiceGrant.objects.filter(org=organization.pk),
                reason="organization_erased",
                using=using,
            )
            with authorized_scope([organization.pk], using=using):
                with locked_preflight(
                    [organization], using=using, origin=organization
                ) as collector:
                    deleted_count, deleted_map = _delete_without_recheck(collector)
            if stripe_check is not None and cancel_stripe_subscriptions:
                require_commit_possible()
                cancel_checked_subscriptions(stripe_check)
    organization.pk = None
    return deleted_count, deleted_map
