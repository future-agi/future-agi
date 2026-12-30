"""Service layer for ``MemberRoleUpdateAPIView``."""

from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from accounts.key_cache import revoke_keys_on_commit
from accounts.models.organization import Organization
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import (
    Workspace,
    WorkspaceMembership,
    seat_admits_workspace_admin,
)
from tfc.constants.levels import Level
from tfc.permissions.utils import can_invite_at_level, get_org_membership


@dataclass(frozen=True)
class LockedMemberState:
    """Rows locked in canonical order (accounts -> invites -> org memberships -> seats)."""

    active_by_id: dict[UUID, bool]
    checked_invite_levels: dict[UUID, int]
    org_memberships: list[OrganizationMembership]
    workspace_seats: list[WorkspaceMembership]


def lock_member_role_rows(
    *,
    organization: Organization,
    actor_id: UUID,
    target_user_id: UUID,
    lock_invites: bool = False,
    lock_seats: bool = False,
    include_owner_rows: bool = True,
) -> LockedMemberState:
    """Lock accounts, optional pending invites, organization memberships, and
    optional workspace seats in canonical pk order inside a transaction.

    Shared by ``update_member_role``, the legacy role route, and the assistant
    member-management writers so concurrent operations serialize in one order:
    account rows -> pending invites -> organization memberships -> workspace seats.
    """
    active_by_id = _lock_accounts(organization, actor_id, target_user_id)

    checked_invite_levels: dict[UUID, int] = {}
    if lock_invites:
        checked_invite_levels = dict(
            _pending_invites(organization, target_user_id)
            .select_for_update()
            .order_by("pk")
            .values_list("id", "level")
        )

    user_ids = [uid for uid in {actor_id, target_user_id} if uid is not None]
    membership_q = Q(organization=organization, user_id__in=user_ids)
    if include_owner_rows:
        owner_rows = Q(level__gte=Level.OWNER) | Q(level__isnull=True, role="Owner")
        membership_q |= owner_rows & Q(
            organization=organization, is_active=True, deleted=False
        )
    org_memberships = list(
        OrganizationMembership.all_objects.select_for_update()
        .filter(membership_q)
        .order_by("pk")
    )

    workspace_seats: list[WorkspaceMembership] = []
    if lock_seats:
        workspace_seats = list(
            WorkspaceMembership._base_manager.select_for_update(of=("self",))
            .filter(workspace__organization=organization, user_id__in=user_ids)
            .order_by("pk")
        )

    return LockedMemberState(
        active_by_id=active_by_id,
        checked_invite_levels=checked_invite_levels,
        org_memberships=org_memberships,
        workspace_seats=workspace_seats,
    )


def locked_org_level(
    user: User,
    organization: Organization,
    org_memberships: list[OrganizationMembership],
    *,
    include_inactive: bool = False,
) -> int:
    """Read a user's organization level from already-locked membership rows,
    falling back to legacy ``User.organization_role`` only when the user has
    no membership rows (not even deleted) in ``organization``."""
    user_rows = [
        row
        for row in org_memberships
        if row.user_id == user.pk and row.organization_id == organization.pk
    ]
    live_rows = [row for row in user_rows if not row.deleted]
    for row in live_rows:
        if row.is_active:
            return int(row.level_or_legacy)
    if include_inactive and live_rows:
        return int(live_rows[0].level_or_legacy)
    if user_rows:
        return 0
    if user.organization_id == organization.pk:
        return int(Level.ORG_STRING_TO_LEVEL.get(user.organization_role or "", 0))
    return 0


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
    org_level: Optional[int] = None,
    ws_level: Optional[int] = None,
    workspace_id: Optional[UUID] = None,
    workspace_access: Optional[list[dict]] = None,
    workspace_access_provided: bool = False,
    require_active_membership: bool = False,
    min_actor_level: int | None = None,
) -> dict[str, Any]:
    """Apply an org-level and/or workspace-level role update for a target user.

    ``workspace_access_provided`` distinguishes "key omitted" from "key sent
    empty"; the DRF serializer defaults to ``[]`` so the caller has to tell us.

    ``min_actor_level`` is for a caller that admits only actors at that
    organization level and, below Owner, only targets below the actor (the
    assistant's workspace grant). Both are read again under the locks, so a
    demotion or promotion committed meanwhile refuses the update.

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

    workspace_access = _strip_stale_invite_workspace_ids(
        workspace_access, organization, target_user_id
    )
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

    with transaction.atomic():
        # Lock order, as on every member-changing path: the account rows, then
        # the target's pending invites (pk order), then the membership rows
        # (and workspace seats via join when modifying seats).
        # Read the actor's status while holding the account locks for the edit.
        locked_state = lock_member_role_rows(
            organization=organization,
            actor_id=actor.pk,
            target_user_id=target_user_id,
            lock_invites=org_level is not None
            or (ws_level is not None and workspace_id is not None),
            lock_seats=bool(workspace_access)
            or workspace_access_provided
            or (org_level is not None and org_level < Level.ADMIN)
            or (ws_level is not None and workspace_id is not None),
        )
        if not locked_state.active_by_id.get(actor.pk):
            raise MemberRoleUpdateError("UNAUTHORIZED_ACCESS", status_code=403)
        # The account can stay on for another organization: the actor must
        # still be an active member of this one.
        if not any(
            row.user_id == actor.pk and row.is_active and not row.deleted
            for row in locked_state.org_memberships
        ):
            raise MemberRoleUpdateError("UNAUTHORIZED_ACCESS", status_code=403)
        checked_invite_levels = locked_state.checked_invite_levels
        target_row = next(
            (
                row
                for row in locked_state.org_memberships
                if row.pk == target_membership.pk
            ),
            None,
        )
        if target_row is None or target_row.deleted:
            raise MemberRoleUpdateError("MEMBER_NOT_IN_ORG")
        target_membership.refresh_from_db(fields=["level", "role", "is_active"])
        # The Members page can edit a pending invitation. A workspace grant
        # to an existing member needs an active row even if an invite exists.
        if require_active_membership and not target_membership.is_active:
            raise MemberRoleUpdateError("MEMBER_DEACTIVATED_ROLE_UPDATE")
        if not target_membership.is_active and not _has_pending_invite(
            organization, target_user_id
        ):
            raise MemberRoleUpdateError("MEMBER_DEACTIVATED_ROLE_UPDATE")

        actor_membership = get_org_membership(actor, organization=organization)
        actor_level = actor_membership.level_or_legacy if actor_membership else 0
        if min_actor_level is not None:
            locked_actor_level = locked_org_level(
                actor, organization, locked_state.org_memberships
            )
            if locked_actor_level < min_actor_level:
                raise MemberRoleUpdateError("UNAUTHORIZED_ACCESS", status_code=403)
            if (
                locked_actor_level < Level.OWNER
                and target_membership.level_or_legacy >= locked_actor_level
            ):
                raise MemberRoleUpdateError("UNAUTHORIZED_ACCESS", status_code=403)
        from accounts.services.builder_plan_limit import (
            active_builder_user_ids,
            enforce_builders_plan_limit,
            is_builder_level,
            workspace_access_grants_builder,
        )

        if (
            is_builder_level(org_level)
            or is_builder_level(ws_level)
            or workspace_access_grants_builder(workspace_access)
        ) and target_user_id not in active_builder_user_ids(
            organization, [target_user_id]
        ):
            enforce_builders_plan_limit(organization, increment=1)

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
            old_level = _apply_ws_level_change(
                actor=actor,
                actor_level=actor_level,
                target_membership=target_membership,
                workspace_id=workspace_id,
                ws_level=ws_level,
                # A standalone workspace edit of someone who has not accepted
                # yet changes their locked invite, never an active seat. With
                # an organization level change the invite was rewritten above.
                pending_invite_ids=(
                    list(checked_invite_levels) if org_level is None else None
                ),
            )
            changes["ws_level"] = {"old": old_level, "new": ws_level}

    return changes


def _has_pending_invite(organization: Organization, target_user_id: UUID) -> bool:
    return bool(_pending_invites(organization, target_user_id).exists())


def _strip_stale_invite_workspace_ids(
    workspace_access: list[dict] | None,
    organization: Organization,
    target_user_id: UUID,
) -> list[dict] | None:
    """Drop stale workspace ids that are still stored on the target's pending
    invite in ``organization`` after that workspace left ``organization``.

    Foreign-org workspace ids and unknown ids not already recorded on the
    target's pending invite are kept intact so ``_validate_workspace_access_in_org``
    still rejects them with ``WS_NOT_IN_ORG``.
    """
    if not workspace_access:
        return workspace_access
    ws_ids = [
        str(entry["workspace_id"])
        for entry in workspace_access
        if entry.get("workspace_id")
    ]
    if not ws_ids:
        return workspace_access
    active_org_ids = {
        str(ws_id)
        for ws_id in Workspace.objects.filter(
            id__in=ws_ids, organization=organization
        ).values_list("id", flat=True)
    }
    missing_ids = [ws_id for ws_id in set(ws_ids) if ws_id not in active_org_ids]
    if not missing_ids:
        return workspace_access

    invite_ws_ids: set[str] = set()
    for stored_access in _pending_invites(organization, target_user_id).values_list(
        "workspace_access", flat=True
    ):
        for entry in stored_access or []:
            if isinstance(entry, dict) and entry.get("workspace_id"):
                invite_ws_ids.add(str(entry["workspace_id"]))

    candidates = [ws_id for ws_id in missing_ids if ws_id in invite_ws_ids]
    if not candidates:
        return workspace_access

    foreign_ids = {
        str(ws_id)
        for ws_id in Workspace.no_workspace_objects.filter(id__in=candidates)
        .exclude(organization=organization)
        .values_list("id", flat=True)
    }
    stale_ids = {ws_id for ws_id in candidates if ws_id not in foreign_ids}
    if not stale_ids:
        return workspace_access

    return [
        entry
        for entry in workspace_access
        if not entry.get("workspace_id") or str(entry["workspace_id"]) not in stale_ids
    ]


def _validate_workspace_access_in_org(
    workspace_access: Optional[list[dict]], organization: Organization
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
    return OrganizationInvite.pending_for(target_user).filter(organization=organization)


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
    """Enforce the pending-invite and sub-admin outrank rule before any write.

    Pending-invite outrank rules:
    - Owners (``Level.OWNER``) may edit any pending invite in the organization.
    - Organization Admins (``Level.ADMIN``) may edit only targets strictly below
      Admin and may never promote to Owner.
    - Below Organization Admin (Workspace Admins / Members / Viewers), nobody's
      organization level may change: ``org_level`` may only repeat both the
      target's current membership level and every pending invite's stored level.
      Workspace edits are restricted to workspaces the actor administers, at a
      level strictly below Workspace Admin, and never on a peer Workspace Admin.
    """
    scope = _revocable_workspace_ids(organization, actor)
    if scope is None:
        return

    if org_level is not None:
        invite_levels = _pending_invites(organization, target_user_id).values_list(
            "level", flat=True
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
) -> Optional[list[dict]]:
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
    default_ws_level = Level.get_default_ws_level(new_level)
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
    existing: Optional[list[dict]],
    desired: list[dict],
    revoke_scope: Optional[set[UUID]],
    valid_org_ws_ids: set[str] | None = None,
) -> list[dict]:
    """The ``workspace_access`` to write onto a pending invite, honoring the
    actor's revoke scope (the same rule the active-membership revoke uses).

    - ``revoke_scope is None`` → org-wide authority: ``desired`` is authoritative.
    - otherwise the actor may only drop workspaces they administer, so existing
      invite entries for workspaces **outside** that scope (and not re-granted by
      ``desired``) are preserved rather than revoked on the invite path.
    - When ``valid_org_ws_ids`` is supplied, stale workspace ids that are no
      longer active in the organization are dropped from ``preserved``.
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
        and (valid_org_ws_ids is None or str(entry["workspace_id"]) in valid_org_ws_ids)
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
    ws_level: Optional[int],
    workspace_id: Optional[UUID],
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
    if (
        actor_level < Level.OWNER
        and old_level >= actor_level
        and (not below_admin or new_level != old_level)
    ):
        raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)
    if not can_invite_at_level(actor_level, new_level):
        raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)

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
            old_level=old_level,
            new_level=new_level,
            workspace_access=workspace_access,
            workspace_access_provided=workspace_access_provided,
            also_keep_ws_id=workspace_id if ws_level is not None else None,
            changes=changes,
        )

    # User.organization_role is one value per account and describes the
    # account's own organization (User.organization). A change in any other
    # organization lives on that organization's membership row only.
    User.objects.filter(id=target_user_id, organization_id=organization.id).update(
        organization_role=Level.to_org_string(new_level)
    )

    target_user = User.objects.filter(id=target_user_id).first()
    if target_user:
        pending_invites = OrganizationInvite.pending_for(target_user).filter(
            organization=organization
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
            valid_org_ws_ids = (
                {
                    str(ws_id)
                    for ws_id in Workspace.objects.filter(
                        organization=organization
                    ).values_list("id", flat=True)
                }
                if revoke_scope is not None
                else None
            )
            for invite in pending_invites:
                invite.level = new_level
                invite.workspace_access = _merge_invite_workspace_access(
                    existing=invite.workspace_access,
                    desired=desired,
                    revoke_scope=revoke_scope,
                    valid_org_ws_ids=valid_org_ws_ids,
                )
                invite.save(update_fields=["level", "workspace_access"])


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
        WorkspaceMembership._base_manager.update_or_create(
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
    old_level: int,
    new_level: int,
    workspace_access: list[dict],
    workspace_access_provided: bool,
    also_keep_ws_id: Optional[UUID],
    changes: dict[str, Any],
) -> None:
    default_ws_level = Level.get_default_ws_level(new_level)
    explicit_ws_ids: set = set()
    for ws_entry in workspace_access:
        ws_id = ws_entry.get("workspace_id")
        ws_level = ws_entry.get("level", default_ws_level)
        if ws_id:
            explicit_ws_ids.add(ws_id)
            _apply_ws_level_change(
                actor=actor,
                actor_level=actor_level,
                target_membership=target_membership,
                workspace_id=ws_id,
                ws_level=ws_level,
            )

    if not workspace_access_provided:
        if old_level >= Level.ADMIN and new_level < Level.ADMIN:
            exclude_ids = set(explicit_ws_ids)
            if also_keep_ws_id is not None:
                exclude_ids.add(also_keep_ws_id)
            candidate_seats = WorkspaceMembership._base_manager.filter(
                user_id=target_user_id,
                workspace__organization=organization,
                is_active=True,
                deleted=False,
            )
            if exclude_ids:
                candidate_seats = candidate_seats.exclude(workspace_id__in=exclude_ids)
            seat_pks_to_lower = [
                seat.pk
                for seat in candidate_seats.only("pk", "level", "role")
                if seat.level_or_legacy > default_ws_level
            ]
            if seat_pks_to_lower:
                lowered = WorkspaceMembership._base_manager.filter(
                    pk__in=seat_pks_to_lower
                ).update(
                    level=default_ws_level,
                    role=Level.to_ws_role(default_ws_level),
                    updated_at=timezone.now(),
                )
                if lowered:
                    changes["lowered_workspaces"] = lowered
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
    revoke_scope = _revocable_workspace_ids(organization, actor)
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

    revoked_ws_ids = list(revoke_qs.values_list("workspace_id", flat=True))
    revoked = revoke_qs.update(is_active=False, deleted=True, deleted_at=timezone.now())
    if revoked:
        changes["revoked_workspaces"] = revoked
        if revoked_ws_ids:
            from accounts.signals.membership_signals import (
                schedule_virtual_bundle_group_resync,
            )

            schedule_virtual_bundle_group_resync(
                organization.id, workspace_ids=revoked_ws_ids
            )
            revoke_keys_on_commit(
                OrgApiKey.no_workspace_objects.filter(
                    user_id=target_user_id, workspace_id__in=revoked_ws_ids
                ),
                disable=False,
            )


def _revocable_workspace_ids(
    organization: Organization, actor: User
) -> Optional[set[UUID]]:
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
    pending_invite_ids: list[UUID] | None = None,
) -> int | None:
    """Set one seat's level in the role edit transaction and return its old level.

    For a target who has not accepted yet, with ``pending_invite_ids`` given
    (their invites, locked by the caller), see ``_apply_pending_invite_ws_level``.
    """
    if actor_level < Level.ADMIN:
        if ws_level >= Level.WORKSPACE_ADMIN:
            raise MemberRoleUpdateError("WS_ROLE_ASSIGN_FORBIDDEN", status_code=403)
        locked_seats = list(
            WorkspaceMembership._base_manager.select_for_update(of=("self",))
            .filter(
                workspace_id=workspace_id,
                user_id__in=[actor.pk, target_membership.user_id],
            )
            .order_by("pk")
        )
        actor_seat = next(
            (
                row
                for row in locked_seats
                if row.user_id == actor.pk and row.is_active and not row.deleted
            ),
            None,
        )
        if actor_seat is None or not seat_admits_workspace_admin(actor_seat):
            raise MemberRoleUpdateError("WS_ADMIN_REQUIRED", status_code=403)

    if not target_membership.is_active and pending_invite_ids is not None:
        return _apply_pending_invite_ws_level(
            actor=actor,
            actor_level=actor_level,
            target_membership=target_membership,
            workspace_id=workspace_id,
            ws_level=ws_level,
            pending_invite_ids=pending_invite_ids,
        )

    defaults = _active_ws_membership_defaults(ws_level, target_membership, actor)
    # Include deleted seats and seats outside the request's current workspace.
    # get_or_create retries on the same locking queryset if another insert wins.
    seats = WorkspaceMembership._base_manager.select_for_update()
    seat, created = seats.get_or_create(
        workspace_id=workspace_id,
        user_id=target_membership.user_id,
        defaults=defaults,
    )
    if created:
        return None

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


def _apply_pending_invite_ws_level(
    *,
    actor: User,
    actor_level: int,
    target_membership: OrganizationMembership,
    workspace_id: UUID,
    ws_level: int,
    pending_invite_ids: list[UUID],
) -> int:
    """Change one workspace's level for someone who has not accepted yet.

    Only a workspace still granted on one of their locked pending invites can
    be changed. A workspace taken off the invite is refused rather than given
    back, and no seat is turned on before they accept: the invite's
    ``workspace_access`` is updated, and a waiting (not deleted) seat in that
    workspace keeps its inactive state and only takes the new level.
    """
    ws_id = str(workspace_id)
    matched: list[tuple[OrganizationInvite, list[dict]]] = []
    old_level: int | None = None
    for invite in OrganizationInvite.objects.filter(id__in=pending_invite_ids).order_by(
        "pk"
    ):
        entries = [
            entry
            for entry in (invite.workspace_access or [])
            if isinstance(entry, dict)
        ]
        granted = next(
            (entry for entry in entries if str(entry.get("workspace_id")) == ws_id),
            None,
        )
        if granted is None:
            continue
        level = int(granted.get("level") or Level.WORKSPACE_VIEWER)
        old_level = level if old_level is None else max(old_level, level)
        matched.append((invite, list(invite.workspace_access or [])))
    if not matched or old_level is None:
        raise MemberRoleUpdateError("WS_MEMBER_NOT_FOUND")
    if actor_level < Level.ADMIN and old_level >= Level.WORKSPACE_ADMIN:
        raise MemberRoleUpdateError("WS_ROLE_MODIFY_FORBIDDEN", status_code=403)

    for invite, access in matched:
        invite.workspace_access = [
            (
                {**entry, "level": ws_level}
                if isinstance(entry, dict) and str(entry.get("workspace_id")) == ws_id
                else entry
            )
            for entry in access
        ]
        invite.save(update_fields=["workspace_access"])

    waiting_seat = (
        WorkspaceMembership._base_manager.select_for_update(of=("self",))
        .filter(
            workspace_id=workspace_id,
            user_id=target_membership.user_id,
            deleted=False,
        )
        .first()
    )
    if waiting_seat is not None:
        waiting_seat.level = ws_level
        waiting_seat.role = Level.to_ws_role(ws_level)
        waiting_seat.granted_by = actor
        waiting_seat.save(update_fields=["level", "role", "granted_by", "updated_at"])
    return old_level
