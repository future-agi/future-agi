"""Service layer for ``MemberRoleUpdateAPIView``."""

from typing import Any
from uuid import UUID

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import (
    Workspace,
    WorkspaceMembership,
    effective_seat_level,
    seat_admits_workspace_admin,
)
from accounts.services.hard_erase_issuance_entry import issuance_entry
from accounts.services.identity_issuance import issue_membership
from tfc.constants.levels import Level
from tfc.permissions.utils import can_invite_at_level, get_org_membership


class MemberRoleUpdateError(Exception):
    """Domain error raised by ``update_member_role``.

    ``code`` is the ``error_codes`` key the caller maps to its transport.
    ``status_code`` is the HTTP status to use (400 for input/state errors,
    403 for authz).
    """

    def __init__(self, code: str, status_code: int = 400):
        super().__init__(code)
        self.code = code
        self.status_code = status_code


def update_member_role(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    org_level: int | None = None,
    ws_level: int | None = None,
    workspace_id: UUID | None = None,
    workspace_access: list[dict] | None = None,
    workspace_access_provided: bool = False,
) -> dict[str, Any]:
    """Apply an org-level and/or workspace-level role update for a target user.

    ``workspace_access_provided`` distinguishes "key omitted" from "key sent
    empty"; the DRF serializer defaults to ``[]`` so the caller has to tell us.

    Returns a ``changes`` dict for audit log + response.
    """
    try:
        target_membership = OrganizationMembership.objects.get(
            user_id=target_user_id,
            organization=organization,
        )
    except OrganizationMembership.DoesNotExist as exc:
        raise MemberRoleUpdateError("MEMBER_NOT_IN_ORG") from exc

    if not target_membership.is_active and not _has_pending_invite(
        organization, target_user_id
    ):
        raise MemberRoleUpdateError("MEMBER_DEACTIVATED_ROLE_UPDATE")

    _validate_workspace_access_in_org(workspace_access, organization)
    if ws_level is not None and workspace_id is not None:
        _validate_workspace_in_org(workspace_id, organization)
    _check_workspace_access_in_actor_scope(
        workspace_access, organization, actor, target_user_id
    )
    _check_sub_admin_level_change(
        organization=organization,
        actor=actor,
        target_user_id=target_user_id,
        target_membership=target_membership,
        org_level=org_level,
        ws_level=ws_level,
        workspace_id=workspace_id,
    )

    changes: dict[str, Any] = {}

    with issuance_entry(
        organizations=[organization.pk], people=[actor.pk, target_user_id]
    ):
        # Lock order, as on every member-changing path: the account rows, then
        # the target's pending invites (pk order), then the membership rows.
        # Read the actor's status while holding the account locks for the edit.
        active_by_id = _lock_accounts(organization, actor.pk, target_user_id)
        if not active_by_id.get(actor.pk):
            raise MemberRoleUpdateError("UNAUTHORIZED_ACCESS", status_code=403)
        # The account can stay on for another organization: the actor must
        # still be an active member of this one.
        if not OrganizationMembership._base_manager.filter(
            user_id=actor.pk, organization=organization, is_active=True, deleted=False
        ).exists():
            raise MemberRoleUpdateError("UNAUTHORIZED_ACCESS", status_code=403)
        checked_invite_levels = _lock_and_reread_target(
            organization=organization,
            target_user_id=target_user_id,
            target_membership=target_membership,
            lock_invites=org_level is not None,
        )

        actor_membership = get_org_membership(actor, organization=organization)
        actor_level = actor_membership.level_or_legacy if actor_membership else 0
        if org_level is not None:
            _apply_org_level_change(
                organization=organization,
                actor=actor,
                actor_level=actor_level,
                target_user_id=target_user_id,
                target_membership=target_membership,
                checked_invite_levels=checked_invite_levels,
                new_level=org_level,
                workspace_access=workspace_access or [],
                workspace_access_provided=workspace_access_provided,
                ws_level=ws_level,
                workspace_id=workspace_id,
                changes=changes,
            )

        if ws_level is not None and workspace_id is not None:
            if org_level is None:
                _enforce_seat_rank(
                    organization=organization,
                    actor=actor,
                    target_user_id=target_user_id,
                    seat_changes=[(workspace_id, ws_level)],
                )
            old_level = _apply_ws_level_change(
                actor=actor,
                actor_level=actor_level,
                target_membership=target_membership,
                workspace_id=workspace_id,
                ws_level=ws_level,
            )
            changes["ws_level"] = {"old": old_level, "new": ws_level}

    return changes


def _has_pending_invite(organization: Organization, target_user_id: UUID) -> bool:
    target_user = User.objects.filter(id=target_user_id).first()
    if not target_user:
        return False
    return OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    ).exists()


def _validate_workspace_access_in_org(
    workspace_access: list[dict] | None, organization: Organization
) -> None:
    """Reject cross-org workspace_ids; without this the writes below silently
    create a row pointing at a foreign workspace."""
    if not workspace_access:
        return
    ws_ids = [
        entry.get("workspace_id")
        for entry in workspace_access
        if entry.get("workspace_id")
    ]
    if not ws_ids:
        return
    valid_count = Workspace.objects.filter(
        id__in=ws_ids, organization=organization
    ).count()
    if valid_count != len(set(ws_ids)):
        raise MemberRoleUpdateError("WS_NOT_IN_ORG")


def _pending_invites(organization: Organization, target_user_id: UUID):
    """The target's pending invites here. For a user who has not accepted yet,
    the invite level is the one applied on accept."""
    target_user = User.objects.filter(id=target_user_id).first()
    if not target_user:
        return OrganizationInvite.objects.none()
    return OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    )


def _validate_workspace_in_org(workspace_id: UUID, organization: Organization) -> None:
    """Reject a direct ``workspace_id`` (the ``ws_level`` path) that is not in
    the actor's org. Without this the ``_apply_ws_level_change`` write below
    would silently create a membership in a foreign workspace — the same
    privilege-boundary gap ``_validate_workspace_access_in_org`` closes for the
    ``workspace_access`` list."""
    if not Workspace.objects.filter(
        id=workspace_id, organization=organization
    ).exists():
        raise MemberRoleUpdateError("WS_NOT_IN_ORG")


def _check_workspace_access_in_actor_scope(
    workspace_access: list[dict] | None,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
) -> None:
    """Below org Admin, ``workspace_access`` may only name workspaces the actor
    administers, at a level below Workspace Admin (the cap
    ``WorkspaceMemberRoleUpdateAPIView`` applies), and never a workspace where
    the target is a Workspace Admin. Anything else refuses the whole request
    before any write, active membership and pending invite alike.
    """
    if not workspace_access:
        return
    scope = _revocable_workspace_ids(organization, actor)
    if scope is None:
        return
    scope_strs = {str(ws_id) for ws_id in scope}
    named_ws_ids = []
    for entry in workspace_access:
        ws_id = entry.get("workspace_id")
        if not ws_id:
            continue
        if str(ws_id) not in scope_strs:
            raise MemberRoleUpdateError("WS_ADMIN_REQUIRED", status_code=403)
        if entry.get("level", Level.WORKSPACE_VIEWER) >= Level.WORKSPACE_ADMIN:
            raise MemberRoleUpdateError("WS_ROLE_ASSIGN_FORBIDDEN", status_code=403)
        named_ws_ids.append(ws_id)
    _refuse_peer_workspace_admin_rows(target_user_id, named_ws_ids)


def _refuse_peer_workspace_admin_rows(target_user_id: UUID, ws_ids: list) -> None:
    """Refuse when the target's stored row in any of ``ws_ids`` is at
    Workspace Admin, active or not: a peer Workspace Admin removed from a
    workspace is still one, and only an org Admin or Owner changes them."""
    rows = WorkspaceMembership._base_manager.filter(
        workspace_id__in=ws_ids, user_id=target_user_id, deleted=False
    ).only("level", "role")
    if any(row.level_or_legacy >= Level.WORKSPACE_ADMIN for row in rows):
        raise MemberRoleUpdateError("WS_ROLE_MODIFY_FORBIDDEN", status_code=403)


def _check_sub_admin_level_change(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    target_membership: OrganizationMembership,
    org_level: int | None,
    ws_level: int | None,
    workspace_id: UUID | None,
) -> None:
    """Below org Admin, nobody's organization level changes: ``org_level`` may
    only repeat the target's current level, and that of any invite pending for
    them. A single workspace level (``ws_level`` + ``workspace_id``) is set only
    in a workspace the actor administers, below Workspace Admin, and never on
    a member who is a Workspace Admin there. Anything else refuses the whole
    request before any write.
    """
    scope = _revocable_workspace_ids(organization, actor)
    if scope is None:
        return

    if org_level is not None:
        target_user = User.objects.filter(id=target_user_id).first()
        invite_levels = (
            OrganizationInvite.objects.filter(
                organization=organization,
                target_email__iexact=target_user.email,
                status=InviteStatus.PENDING,
            ).values_list("level", flat=True)
            if target_user
            else []
        )
        level_changes = target_membership.level_or_legacy != org_level or any(
            level != org_level for level in invite_levels
        )
        if level_changes:
            raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)

    if ws_level is None or workspace_id is None:
        return
    if str(workspace_id) not in {str(ws_id) for ws_id in scope}:
        raise MemberRoleUpdateError("WS_ADMIN_REQUIRED", status_code=403)
    if ws_level >= Level.WORKSPACE_ADMIN:
        raise MemberRoleUpdateError("WS_ROLE_ASSIGN_FORBIDDEN", status_code=403)
    _refuse_peer_workspace_admin_rows(target_user_id, [workspace_id])


def _invite_workspace_access(
    *,
    organization: Organization,
    new_level: int,
    workspace_access: list[dict],
    workspace_access_provided: bool,
) -> list[dict] | None:
    """The ``workspace_access`` to persist onto a pending invite, mirroring the
    access applied to an active membership for the same ``new_level``.

    Returns ``None`` when the invite's existing access must be left untouched —
    a single-workspace edit that omitted the ``workspace_access`` key (the
    "key omitted" semantics; we don't know the desired set).
    """
    if new_level >= Level.ADMIN:
        # Admin gets every workspace on accept, mirroring
        # _promote_to_workspace_admin_everywhere on the active path.
        return [
            {"workspace_id": str(ws_id), "level": Level.WORKSPACE_ADMIN}
            for ws_id in Workspace.objects.filter(
                organization=organization
            ).values_list("id", flat=True)
        ]
    if not workspace_access_provided:
        return None
    default_ws_level = _default_ws_level(new_level)
    return [
        {
            "workspace_id": str(entry["workspace_id"]),
            "level": entry.get("level", default_ws_level),
        }
        for entry in workspace_access
        if entry.get("workspace_id")
    ]


def _merge_invite_workspace_access(
    *,
    existing: list[dict] | None,
    desired: list[dict],
    revoke_scope: set[UUID] | None,
) -> list[dict]:
    """The ``workspace_access`` to write onto a pending invite, honoring the
    actor's revoke scope (the same rule the active-membership revoke uses).

    - ``revoke_scope is None`` → org-wide authority: ``desired`` is authoritative.
    - otherwise the actor may only drop workspaces they administer, so existing
      invite entries for workspaces **outside** that scope (and not re-granted by
      ``desired``) are preserved rather than revoked on the invite path.
    """
    if revoke_scope is None:
        return desired
    scope_strs = {str(w) for w in revoke_scope}
    desired_ids = {entry["workspace_id"] for entry in desired}
    preserved = [
        entry
        for entry in (existing or [])
        if entry.get("workspace_id")
        and str(entry["workspace_id"]) not in desired_ids
        and str(entry["workspace_id"]) not in scope_strs
    ]
    return desired + preserved


def _lock_and_reread_target(
    *,
    organization: Organization,
    target_user_id: UUID,
    target_membership: OrganizationMembership,
    lock_invites: bool,
) -> dict[UUID, int]:
    """Lock the target's rows after the account rows and read them again.

    Order, as on every member-changing path: the account rows (already held),
    then the target's pending invites in pk order (for an organization level
    change, which rewrites them), then the membership rows: the target's with
    the organization's active Owner rows, in one pk-ordered statement. Refuses
    a membership removed, or deactivated with no pending invite, after the
    checks made before the transaction. Returns invite id -> level for the
    locked invites.
    """
    checked_invite_levels: dict[UUID, int] = {}
    if lock_invites:
        checked_invite_levels = dict(
            _pending_invites(organization, target_user_id)
            .select_for_update()
            .order_by("pk")
            .values_list("id", "level")
        )
    # The target's membership row is locked together with the organization's
    # active Owner rows in one pk-ordered statement, as the removal and
    # last-owner paths take them, so a role change and a removal of two
    # different Owners cannot each hold one row and wait for the other.
    owner_rows = Q(level__gte=Level.OWNER) | Q(level__isnull=True, role="Owner")
    locked = dict(
        OrganizationMembership.all_objects.select_for_update()
        .filter(
            Q(pk=target_membership.pk)
            | (owner_rows & Q(organization=organization, is_active=True, deleted=False))
        )
        .order_by("pk")
        .values_list("pk", "deleted")
    )
    if locked.get(target_membership.pk, True):
        raise MemberRoleUpdateError("MEMBER_NOT_IN_ORG")
    target_membership.refresh_from_db(fields=["level", "role", "is_active"])
    if not target_membership.is_active and not _has_pending_invite(
        organization, target_user_id
    ):
        raise MemberRoleUpdateError("MEMBER_DEACTIVATED_ROLE_UPDATE")
    return checked_invite_levels


def _apply_org_level_change(
    *,
    organization: Organization,
    actor: User,
    actor_level: int,
    target_user_id: UUID,
    target_membership: OrganizationMembership,
    checked_invite_levels: dict[UUID, int],
    new_level: int,
    workspace_access: list[dict],
    workspace_access_provided: bool,
    ws_level: int | None,
    workspace_id: UUID | None,
    changes: dict[str, Any],
) -> None:
    below_admin = actor_level < Level.ADMIN

    # Below org Admin, _check_sub_admin_level_change already refused a level
    # change, but it read the levels before this transaction. The levels it
    # checked are the ones written back below; _lock_and_reread_target locked
    # and re-read them, so check again here: an Admin's role change or invite
    # that landed in between must not be overwritten.
    old_level = target_membership.level_or_legacy

    if below_admin and (
        new_level != old_level
        or any(level != new_level for level in checked_invite_levels.values())
    ):
        raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)
    if not can_invite_at_level(actor_level, new_level):
        raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)
    seat_changes: list[tuple[Any, int | None]] = []
    if new_level < Level.ADMIN:
        # Before any write, so the pending-invite rewrite below is covered too.
        _enforce_grant_scope(
            organization=organization,
            actor=actor,
            target_user_id=target_user_id,
            workspace_access=workspace_access,
            default_ws_level=_default_ws_level(new_level),
        )
        seat_changes = _workspace_access_seat_changes(
            organization=organization,
            actor=actor,
            target_user_id=target_user_id,
            new_level=new_level,
            workspace_access=workspace_access,
            workspace_access_provided=workspace_access_provided,
            also_keep_ws_id=workspace_id if ws_level is not None else None,
        )
    if ws_level is not None and workspace_id is not None:
        seat_changes.append((workspace_id, ws_level))
    _enforce_seat_rank(
        organization=organization,
        actor=actor,
        target_user_id=target_user_id,
        seat_changes=seat_changes,
    )

    if target_membership.is_active and new_level < Level.OWNER <= old_level:
        _enforce_not_last_owner(organization)

    target_membership.level = new_level
    target_membership.role = Level.to_org_string(new_level)
    target_membership.save(update_fields=["level", "role"])
    changes["org_level"] = {"old": old_level, "new": new_level}

    if new_level >= Level.ADMIN:
        _promote_to_workspace_admin_everywhere(
            organization=organization,
            actor=actor,
            target_user_id=target_user_id,
            target_membership=target_membership,
        )
    else:
        _apply_workspace_access(
            organization=organization,
            actor=actor,
            actor_level=actor_level,
            target_user_id=target_user_id,
            target_membership=target_membership,
            new_level=new_level,
            workspace_access=workspace_access,
            workspace_access_provided=workspace_access_provided,
            also_keep_ws_id=workspace_id if ws_level is not None else None,
            changes=changes,
        )
        if new_level < old_level and not workspace_access_provided:
            # A lower organization level lowers the workspace roles with it, so
            # sessions and API keys of the person agree. ``workspace_access``,
            # when sent, already set each workspace's role as the admin chose.
            capped = _cap_workspace_levels(
                organization=organization,
                target_user_id=target_user_id,
                new_level=new_level,
                # A ws_level sent for one workspace is applied right after;
                # leave that row alone so it is not lowered and raised again.
                skip_workspace_id=workspace_id if ws_level is not None else None,
            )
            if capped:
                changes["capped_workspaces"] = capped

    # User.organization_role is one value per account and describes the
    # account's own organization (User.organization). A change in any other
    # organization lives on that organization's membership row only.
    User.objects.filter(id=target_user_id, organization_id=organization.id).update(
        organization_role=Level.to_org_string(new_level)
    )

    target_user = User.objects.filter(id=target_user_id).first()
    if target_user:
        pending_invites = OrganizationInvite.objects.filter(
            organization=organization,
            target_email__iexact=target_user.email,
            status=InviteStatus.PENDING,
        )
        # Only the invites locked above; one created since keeps the level
        # and access its creator wrote.
        pending_invites = pending_invites.filter(id__in=list(checked_invite_levels))
        # Also persist the authoritative workspace_access: OrganizationInvite.accept()
        # grants memberships from invite.workspace_access, so a stale value would
        # re-grant the workspaces this update just revoked once the invite is
        # accepted (the revocation-not-sticking bug, on the invite path).
        desired = _invite_workspace_access(
            organization=organization,
            new_level=new_level,
            workspace_access=workspace_access,
            workspace_access_provided=workspace_access_provided,
        )
        if desired is None:
            # Single-workspace edit that omitted workspace_access — touch level only.
            pending_invites.update(level=new_level)
        else:
            # The invite rewrite carries the same revoke scope as the active path:
            # a workspace-admin org-member may only drop workspaces they administer,
            # so out-of-scope entries already on the invite are preserved rather
            # than silently revoked on the invite path. (≤1 pending invite per
            # org+email by unique constraint, so per-row save is cheap.)
            revoke_scope = _revocable_workspace_ids(organization, actor)
            for invite in pending_invites:
                invite.level = new_level
                invite.workspace_access = _merge_invite_workspace_access(
                    existing=invite.workspace_access,
                    desired=desired,
                    revoke_scope=revoke_scope,
                )
                invite.save(update_fields=["level", "workspace_access"])


def write_org_level(
    *,
    organization: Organization,
    target_user: User,
    new_level: int,
    skip_workspace_id: UUID | None = None,
) -> None:
    """Set an organization rank from a route outside ``update_member_role``.

    The live membership carries the rank every live check reads, the account's
    ``organization_role`` mirrors it, and a lower rank lowers the person's
    workspace levels with it, as ``_apply_org_level_change`` does.
    """
    membership = OrganizationMembership._base_manager.filter(
        user=target_user, organization=organization, is_active=True, deleted=False
    ).first()
    old_level = (
        membership.level_or_legacy
        if membership is not None
        else Level.STRING_TO_LEVEL.get(target_user.organization_role, 0)
    )
    if membership is not None:
        membership.level = new_level
        membership.role = Level.to_org_string(new_level)
        membership.save(update_fields=["level", "role"])
    target_user.organization_role = Level.to_org_string(new_level)
    target_user.save(update_fields=["organization_role"])
    if new_level < old_level:
        _cap_workspace_levels(
            organization=organization,
            target_user_id=target_user.pk,
            new_level=new_level,
            skip_workspace_id=skip_workspace_id,
        )


def _enforce_not_last_owner(organization: Organization) -> None:
    """``select_for_update`` so a concurrent demote can't push the org below
    one owner."""
    owner_count = (
        OrganizationMembership.objects.select_for_update()
        .filter(organization=organization, is_active=True, level__gte=Level.OWNER)
        .count()
    )


def legacy_owner_accounts_q(organization: Organization) -> Q:
    """Active accounts that are Owners of ``organization`` through the legacy
    ``organization_role`` field only: their own organization is this one and
    they have no membership row here at all (someone removed keeps their row,
    so a role they kept is never counted)."""
    return Q(
        ~Exists(
            OrganizationMembership._base_manager.filter(
                user=OuterRef("pk"), organization=organization
            )
        ),
        organization_id=organization.id,
        organization_role="Owner",
        is_active=True,
    )


def _lock_accounts(organization: Organization, *user_ids: UUID) -> dict[UUID, bool]:
    """Lock the named accounts and legacy Owners in pk order and read their status."""
    return dict(
        User.objects.select_for_update(no_key=True)
        .filter(legacy_owner_accounts_q(organization) | Q(pk__in=user_ids))
        .order_by("pk")
        .values_list("pk", "is_active")
    )


def lock_owner_accounts(organization: Organization, *also_user_ids: UUID) -> list[UUID]:
    """Lock the legacy Owner accounts of ``organization`` together with the
    accounts in ``also_user_ids``, in one statement in id order, and return
    the legacy Owners' ids. Account rows are always locked before membership
    rows, so a caller takes this before ``_enforce_not_last_owner`` counts
    the membership rows."""
    active_by_id = _lock_accounts(organization, *also_user_ids)
    # Read again under the locks which of them are legacy Owners.
    return list(
        User.objects.filter(
            legacy_owner_accounts_q(organization), pk__in=active_by_id
        ).values_list("pk", flat=True)
    )


def _enforce_not_last_owner(organization: Organization) -> None:
    """Refuse when the organization has at most one active Owner, counting
    active Owner membership rows and legacy Owner accounts with no row.

    The legacy Owner accounts are locked first (account rows before
    membership rows, the order every member-changing path takes), then the
    Owner membership rows, and only then counted, so a concurrent demotion or
    removal waits here and then counts what the first one left. (A
    ``count()`` on a ``select_for_update`` queryset drops ``FOR UPDATE``, so
    the rows are fetched under the lock instead.) Must run inside a
    transaction."""
    legacy_owner_ids = lock_owner_accounts(organization)
    owner_ids = list(
        OrganizationMembership.objects.select_for_update()
        .filter(
            Q(level__gte=Level.OWNER) | Q(level__isnull=True, role="Owner"),
            organization=organization,
            is_active=True,
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if len(owner_ids) + len(legacy_owner_ids) <= 1:
        raise MemberRoleUpdateError("LAST_OWNER_DEMOTE")


def _cap_workspace_levels(
    *,
    organization: Organization,
    target_user_id: UUID,
    new_level: int,
    skip_workspace_id: UUID | None = None,
) -> int:
    """Lower the person's workspace roles in ``organization`` to ``new_level``.

    Viewer caps at Workspace Viewer and Member at Workspace Member
    (``Level.get_default_ws_level``). Rows are lowered, never removed, so the
    person keeps read access; rows at or below the cap are left as they are.
    Runs in the role update's transaction (``issuance_entry`` holds it).
    Returns the number of rows lowered.
    """
    cap = Level.get_default_ws_level(new_level)
    rows = WorkspaceMembership._base_manager.filter(
        user_id=target_user_id, workspace__organization=organization
    ).only("id", "level", "role")
    if skip_workspace_id is not None:
        rows = rows.exclude(workspace_id=skip_workspace_id)
    above = [row.pk for row in rows if effective_seat_level(row) > cap]
    if not above:
        return 0
    return WorkspaceMembership._base_manager.filter(pk__in=above).update(
        level=cap, role=Level.to_ws_role(cap), updated_at=timezone.now()
    )


def _default_ws_level(new_level: int) -> int:
    return (
        Level.WORKSPACE_MEMBER if new_level >= Level.MEMBER else Level.WORKSPACE_VIEWER
    )


def _enforce_grant_scope(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    workspace_access: list[dict],
    default_ws_level: int,
) -> None:
    """Grants follow the revoke scope: an actor below org Admin may set access
    only in the workspaces they administer. An entry elsewhere passes only when
    it repeats the level the person already holds there, and it is left as is."""
    scope = _revocable_workspace_ids(organization, actor)
    if scope is None:
        return
    in_scope = {str(ws_id) for ws_id in scope}
    held = {
        str(row.workspace_id): row.effective_level
        for row in WorkspaceMembership._base_manager.filter(
            user_id=target_user_id,
            workspace__organization=organization,
            is_active=True,
            deleted=False,
        ).only("workspace_id", "level", "role")
    }
    for entry in workspace_access:
        ws_id = entry.get("workspace_id")
        if not ws_id or str(ws_id) in in_scope:
            continue
        if held.get(str(ws_id)) != entry.get("level", default_ws_level):
            raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)


def _workspace_access_seat_changes(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    new_level: int,
    workspace_access: list[dict],
    workspace_access_provided: bool,
    also_keep_ws_id: UUID | None,
) -> list[tuple[Any, int | None]]:
    """The seats ``_apply_workspace_access`` will write, as ``(workspace_id,
    level)``; ``None`` marks a revoke. The same scope and revoke set it uses."""
    default_ws_level = _default_ws_level(new_level)
    revoke_scope = _revocable_workspace_ids(organization, actor)
    grant_scope = (
        None if revoke_scope is None else {str(ws_id) for ws_id in revoke_scope}
    )
    changes: list[tuple[Any, int | None]] = [
        (entry["workspace_id"], entry.get("level", default_ws_level))
        for entry in workspace_access
        if entry.get("workspace_id")
        and (grant_scope is None or str(entry["workspace_id"]) in grant_scope)
    ]
    if not workspace_access_provided:
        return changes
    desired_ws_ids = {
        str(entry["workspace_id"])
        for entry in workspace_access
        if entry.get("workspace_id")
    }
    if also_keep_ws_id is not None:
        desired_ws_ids.add(str(also_keep_ws_id))
    revoked = WorkspaceMembership._base_manager.filter(
        user_id=target_user_id,
        workspace__organization=organization,
        is_active=True,
    )
    if revoke_scope is not None:
        revoked = revoked.filter(workspace_id__in=revoke_scope)
    changes.extend(
        (ws_id, None)
        for ws_id in revoked.values_list("workspace_id", flat=True)
        if str(ws_id) not in desired_ws_ids
    )
    return changes


def _enforce_seat_rank(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    seat_changes: list[tuple[Any, int | None]],
) -> None:
    """Each seat a request grants, restores, re-levels or revokes follows
    ``actor_outranks_in_workspace``, as WorkspaceMemberRoleUpdateAPIView
    requires. A seat already live at the requested level is left alone."""
    if not seat_changes:
        return
    from accounts.services.offboarding import actor_outranks_in_workspace
    from accounts.utils import resolve_org_role

    target_user = User.objects.filter(id=target_user_id).first()
    if target_user is None:
        return
    actor_role = resolve_org_role(actor, organization)
    for ws_id, level in seat_changes:
        workspace = Workspace.objects.filter(
            id=ws_id, organization=organization
        ).first()
        if workspace is None:
            continue
        seat = WorkspaceMembership._base_manager.filter(
            workspace=workspace, user_id=target_user_id
        ).first()
        unchanged = (
            level is not None
            and seat is not None
            and seat.is_active
            and not seat.deleted
            and seat.effective_level == level
        )
        if unchanged:
            continue
        if not actor_outranks_in_workspace(actor_role, actor, target_user, workspace):
            raise MemberRoleUpdateError("WS_ROLE_MODIFY_FORBIDDEN", status_code=403)


def _active_ws_membership_defaults(
    level: int, target_membership: OrganizationMembership, actor: User
) -> dict[str, Any]:
    """Fields for granting or restoring an active workspace membership at ``level``."""
    return {
        "level": level,
        "role": Level.to_ws_role(level),
        "organization_membership": target_membership,
        "granted_by": actor,
        "is_active": True,
        "deleted": False,
        "deleted_at": None,
    }


def _promote_to_workspace_admin_everywhere(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    target_membership: OrganizationMembership,
) -> None:
    for ws in Workspace.objects.filter(organization=organization):
        issue_membership(
            WorkspaceMembership._base_manager,
            "update_or_create",
            workspace=ws,
            user_id=target_user_id,
            defaults=_active_ws_membership_defaults(
                Level.WORKSPACE_ADMIN, target_membership, actor
            ),
        )


def _apply_workspace_access(
    *,
    organization: Organization,
    actor: User,
    actor_level: int,
    target_user_id: UUID,
    target_membership: OrganizationMembership,
    new_level: int,
    workspace_access: list[dict],
    workspace_access_provided: bool,
    also_keep_ws_id: UUID | None,
    changes: dict[str, Any],
) -> None:
    default_ws_level = _default_ws_level(new_level)
    # Grants share the revoke scope. Entries outside it passed
    # _enforce_grant_scope only as repeats of a held level; leave those rows.
    revoke_scope = _revocable_workspace_ids(organization, actor)
    grant_scope = (
        None if revoke_scope is None else {str(ws_id) for ws_id in revoke_scope}
    )
    for ws_entry in workspace_access:
        ws_id = ws_entry.get("workspace_id")
        ws_level = ws_entry.get("level", default_ws_level)
        if grant_scope is not None and str(ws_id) not in grant_scope:
            continue
        if ws_id:
            _apply_ws_level_change(
                actor=actor,
                actor_level=actor_level,
                target_membership=target_membership,
                workspace_id=ws_id,
                ws_level=ws_level,
            )

    if not workspace_access_provided:
        return

    desired_ws_ids: set = {
        entry.get("workspace_id")
        for entry in workspace_access
        if entry.get("workspace_id")
    }
    # Block 2's workspace_id would be re-activated by _apply_ws_level_change
    # below anyway; keep it in the desired set to avoid a revoke + resurrect
    # in the same transaction.
    if also_keep_ws_id is not None:
        desired_ws_ids.add(also_keep_ws_id)

    revoke_qs = WorkspaceMembership._base_manager.filter(
        user_id=target_user_id,
        workspace__organization=organization,
        is_active=True,
    ).exclude(workspace_id__in=desired_ws_ids)

    # The revoke is org-wide for org admins/owners, but an org member who is
    # only a workspace admin may revoke access *only within the workspaces they
    # administer* — never strip a user out of workspaces they don't manage.
    if revoke_scope is not None:
        seats = list(
            revoke_qs.filter(workspace_id__in=revoke_scope, deleted=False)
            .select_for_update(of=("self",))
            .order_by("pk")
            .only("workspace_id", "level", "role")
        )
        if any(seat.level_or_legacy >= Level.WORKSPACE_ADMIN for seat in seats):
            raise MemberRoleUpdateError("WS_ROLE_MODIFY_FORBIDDEN", status_code=403)
        revoke_qs = WorkspaceMembership._base_manager.filter(
            pk__in=[seat.pk for seat in seats]
        )
        # Keep at least one active workspace. The ws_level workspace is
        # activated later in the same transaction, so it counts as kept.
        revoking = {seat.workspace_id for seat in seats}
        kept = WorkspaceMembership._base_manager.filter(
            user_id=target_user_id,
            workspace__organization=organization,
            is_active=True,
            deleted=False,
        ).exclude(workspace_id__in=revoking)
        if revoking and also_keep_ws_id is None and not kept.exists():
            raise MemberRoleUpdateError("CANNOT_REMOVE_LAST_WS")

    revoked = revoke_qs.update(is_active=False, deleted=True, deleted_at=timezone.now())
    if revoked:
        changes["revoked_workspaces"] = revoked


def _revocable_workspace_ids(
    organization: Organization, actor: User
) -> set[UUID] | None:
    """Workspace ids the ``actor`` is authorized to revoke access within.

    - Org admins/owners (``level >= ADMIN``) may revoke org-wide → ``None``
      (no scope restriction; owners can revoke anyone, admins are already
      limited to managing members/viewers by ``CanManageTargetUser``).
    - Everyone else (an org member/viewer who happens to be a workspace admin)
      may revoke only within the workspaces they themselves administer.

    Read with ``no_workspace_objects``: the default manager narrows to the
    request's workspace, which would drop the other workspaces the actor
    administers.
    """
    actor_membership = get_org_membership(actor, organization=organization)
    actor_level = actor_membership.level_or_legacy if actor_membership else 0
    if actor_level >= Level.ADMIN:
        return None

    memberships = WorkspaceMembership.no_workspace_objects.filter(
        user=actor,
        workspace__organization=organization,
        is_active=True,
    ).only("workspace_id", "level", "role")
    return {m.workspace_id for m in memberships if seat_admits_workspace_admin(m)}


def _apply_ws_level_change(
    *,
    actor: User,
    actor_level: int,
    target_membership: OrganizationMembership,
    workspace_id: UUID,
    ws_level: int,
) -> int | None:
    """Set one seat's level in the role edit transaction and return its old level."""
    defaults = _active_ws_membership_defaults(ws_level, target_membership, actor)
    # Include deleted seats and seats outside the request's current workspace.
    # Lock an existing seat first; if absent, issue via issue_membership.
    seat = (
        WorkspaceMembership._base_manager.select_for_update()
        .filter(workspace_id=workspace_id, user_id=target_membership.user_id)
        .first()
    )
    if seat is None:
        seat, created = issue_membership(
            WorkspaceMembership._base_manager,
            "get_or_create",
            workspace_id=workspace_id,
            user_id=target_membership.user_id,
            defaults=defaults,
        )
        if created:
            return None
        seat = WorkspaceMembership._base_manager.select_for_update().get(pk=seat.pk)

    old_level: int = seat.level_or_legacy
    if (
        actor_level < Level.ADMIN
        and not seat.deleted
        and old_level >= Level.WORKSPACE_ADMIN
    ):
        raise MemberRoleUpdateError("WS_ROLE_MODIFY_FORBIDDEN", status_code=403)

    for field, value in defaults.items():
        setattr(seat, field, value)
    seat.save(update_fields=[*defaults, "updated_at"])
    return old_level
