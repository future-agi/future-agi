"""Service layer for ``MemberRoleUpdateAPIView``."""

from typing import Any, Optional
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Lower
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.invite_tokens import invalidate_pending_invite_links
from accounts.services.workspace_membership import create_workspace_membership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.permissions.utils import (
    can_assign_workspace_level,
    can_invite_at_level,
    can_manage_level,
    get_effective_workspace_level,
    get_org_membership,
)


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

    changes: dict[str, Any] = {}

    with transaction.atomic():
        # Lock order: the account row, then its membership rows, as in
        # DeactivateUserAPIView and MemberReactivateAPIView.
        User.objects.select_for_update(no_key=True).filter(id=target_user_id).first()

        # Checked before anything below is written.
        _check_workspace_scope(
            organization=organization,
            actor=actor,
            target_user_id=target_user_id,
            org_level=org_level,
            ws_level=ws_level,
            workspace_id=workspace_id,
            workspace_access=workspace_access or [],
        )
        invitee = User.objects.filter(id=target_user_id).first()
        grants_before = (
            pending_invite_grants(organization, invitee)
            if invitee is not None
            else None
        )

        if org_level is not None:
            _apply_org_level_change(
                organization=organization,
                actor=actor,
                target_user_id=target_user_id,
                target_membership=target_membership,
                new_level=org_level,
                workspace_access=workspace_access or [],
                workspace_access_provided=workspace_access_provided,
                ws_level=ws_level,
                workspace_id=workspace_id,
                changes=changes,
            )

        if ws_level is not None and workspace_id is not None:
            _apply_ws_level_change(
                actor=actor,
                target_user_id=target_user_id,
                target_membership=target_membership,
                workspace_id=workspace_id,
                ws_level=ws_level,
                changes=changes,
            )
            # OrganizationInvite.accept() writes this workspace from the
            # pending invite, so the invite carries the new level too.
            target_user = User.objects.filter(id=target_user_id).first()
            if target_user is not None:
                _set_invite_workspace_level(
                    organization, target_user, workspace_id, ws_level
                )

        rewrote_invites = org_level is not None or (
            ws_level is not None and workspace_id is not None
        )
        if rewrote_invites:
            # A pending invite changed above now holds this actor's choices,
            # so it names them as the inviter, whatever their rank.
            target_user = User.objects.filter(id=target_user_id).first()
            if target_user is not None:
                record_invite_editor(
                    organization=organization, target_user=target_user, actor=actor
                )

        if invitee is not None:
            # A raise makes accept links sent before it unusable; the invitee
            # is sent a new one.
            invalidate_invite_links_after_raise(
                organization=organization,
                target_user=invitee,
                before=grants_before,
                resend_from=actor,
            )

    return changes


def pending_invite_grants(
    organization: Organization, target_user: User
) -> Optional[tuple[int, dict[str, int]]]:
    """What ``target_user``'s pending invites in ``organization`` grant on
    accept: the org level and the level in each workspace, keyed by workspace
    id. ``None`` without a pending invite."""
    invites = list(
        OrganizationInvite.objects.filter(
            organization=organization,
            target_email__iexact=target_user.email,
            status=InviteStatus.PENDING,
        )
    )
    if not invites:
        return None
    org_level = max(invite.level or 0 for invite in invites)
    ws_levels: dict[str, int] = {}
    for invite in invites:
        for entry in invite.workspace_access or []:
            if not entry.get("workspace_id"):
                continue
            key = str(entry["workspace_id"])
            level = entry.get("level", Level.WORKSPACE_VIEWER)
            ws_levels[key] = max(ws_levels.get(key, 0), level)
    return org_level, ws_levels


def _invite_grants_raised(
    before: Optional[tuple[int, dict[str, int]]],
    after: Optional[tuple[int, dict[str, int]]],
) -> bool:
    """Whether ``after`` grants a higher org level, or a higher level in any
    workspace (a new workspace included), than ``before``."""
    if before is None or after is None:
        return False
    before_org, before_ws = before
    after_org, after_ws = after
    if after_org > before_org:
        return True
    return any(level > before_ws.get(ws_id, 0) for ws_id, level in after_ws.items())


def invalidate_invite_links_after_raise(
    *,
    organization: Organization,
    target_user: User,
    before: Optional[tuple[int, dict[str, int]]],
    resend_from: Optional[User] = None,
) -> bool:
    """Make ``target_user``'s earlier accept links unusable when their pending
    invites in ``organization`` now grant more than ``before`` (read with
    ``pending_invite_grants`` ahead of the change). Call inside the
    transaction that made the change. Returns whether links were reset.

    With ``resend_from``, a reset also emails the invitee a new link, sent as
    from that inviter once the change commits. Routes that send the invite
    email themselves leave it out."""
    after = pending_invite_grants(organization, target_user)
    if not _invite_grants_raised(before, after):
        return False
    reset = invalidate_pending_invite_links(target_user, organization)
    if reset and resend_from is not None:
        _send_invite_email_on_commit(
            email=target_user.email,
            organization=organization,
            inviter=resend_from,
            user_id=target_user.pk,
        )
    return reset


def _send_invite_email_on_commit(
    *, email: str, organization: Organization, inviter: User, user_id: Any
) -> None:
    """Send the invite email, with a link minted from the committed account
    whose links were reset (found by id, not by address), after the current
    transaction commits. A rolled-back change sends nothing."""

    def send() -> None:
        from accounts import utils as account_utils

        account_utils.send_invite_email(
            email, organization, inviter, user_id=user_id
        )

    transaction.on_commit(send)


def record_invite_editor(
    *, organization: Organization, target_user: User, actor: User
) -> None:
    """Name ``actor`` as the inviter on ``target_user``'s pending invites in
    ``organization``, after a change that rewrote them. Call inside the
    transaction that made the change."""
    OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    ).update(invited_by=actor)


def actor_may_rewrite_pending_invites(
    *, organization: Organization, actor: User, target_user: User
) -> bool:
    """Whether ``actor`` may change ``target_user``'s pending invites in
    ``organization``. An org Admin or Owner may; below org Admin, each
    pending invite must pass ``_actor_may_replace_invite``. Without a pending
    invite there is nothing to refuse."""
    scope = _revocable_workspace_ids(organization, actor)
    if scope is None:
        return True
    pending_invites = OrganizationInvite.objects.select_for_update().filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    )
    managed = {str(ws_id) for ws_id in scope}
    actor_membership = get_org_membership(actor, organization=organization)
    actor_level = actor_membership.level_or_legacy if actor_membership else 0
    return all(
        _actor_may_replace_invite(
            organization=organization,
            actor=actor,
            actor_level=actor_level,
            managed=managed,
            invite=invite,
        )
        for invite in pending_invites
    )


def actor_outranks_pending_invites(
    *, organization: Organization, actor_level: int, target_user: User
) -> bool:
    """Whether an actor at org ``actor_level`` ranks above each of
    ``target_user``'s pending invites in ``organization``, as
    ``CanManageTargetUser`` requires on the members role endpoint: strictly
    above the invite's level, or an Owner. Without a pending invite there is
    nothing to refuse."""
    if actor_level >= Level.OWNER:
        return True
    pending_invites = OrganizationInvite.objects.select_for_update().filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    )
    return all(
        can_manage_level(actor_level, invite.level or 0) for invite in pending_invites
    )


def _check_workspace_scope(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    org_level: Optional[int],
    ws_level: Optional[int],
    workspace_id: Optional[UUID],
    workspace_access: list[dict],
) -> list[UUID]:
    """Refuse a change by an actor below org Admin that reaches past the
    workspaces they administer. Returns the ids of the target's pending
    invites the change rewrites, or an empty list for an org Admin or Owner,
    whose changes are not limited here.

    Below org Admin, each workspace in ``workspace_access`` and the direct
    ``workspace_id`` must be one the actor administers, the same set that
    limits revokes (``_revocable_workspace_ids``). There, as on the workspace
    members endpoint, the new level and the target's current level (an
    inactive seat and a pending invite entry included) must both be below the
    actor's level in that workspace. A target's pending invite is changed only
    when ``_actor_may_replace_invite`` allows it.

    A ``ws_level`` edit without ``org_level`` skips the rank check of the org
    level path, yet rewrites the target's pending invite and names the actor
    as its inviter. Any actor, an org Admin included, must then rank above
    each pending invite (an Owner may change any), as
    ``actor_outranks_pending_invites`` reads it.

    Raises ``MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN")`` (403).
    """
    if org_level is None and ws_level is not None and workspace_id is not None:
        ranked_target = User.objects.filter(id=target_user_id).first()
        if ranked_target is not None:
            # Lock order: the org rows and seats before the invite rows read
            # below, as OrganizationInvite.accept() takes them.
            list(
                OrganizationMembership.all_objects.select_for_update().filter(
                    user=ranked_target, organization=organization
                )
            )
            list(
                WorkspaceMembership._base_manager.select_for_update(of=("self",))
                .filter(user=ranked_target, workspace__organization=organization)
                .order_by("pk")
            )
            ranking_membership = get_org_membership(actor, organization=organization)
            ranking_level = (
                ranking_membership.level_or_legacy if ranking_membership else 0
            )
            if not actor_outranks_pending_invites(
                organization=organization,
                actor_level=ranking_level,
                target_user=ranked_target,
            ):
                raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)

    scope = _revocable_workspace_ids(organization, actor)
    if scope is None:
        return []
    managed = {str(ws_id) for ws_id in scope}
    actor_membership = get_org_membership(actor)
    actor_level = actor_membership.level_or_legacy if actor_membership else 0

    # The level _apply_workspace_access writes for an entry without one.
    default_ws_level = (
        Level.WORKSPACE_MEMBER
        if (org_level or 0) >= Level.MEMBER
        else Level.WORKSPACE_VIEWER
    )
    grants = [
        (str(entry["workspace_id"]), entry.get("level", default_ws_level))
        for entry in workspace_access
        if entry.get("workspace_id")
    ]
    if ws_level is not None and workspace_id is not None:
        grants.append((str(workspace_id), ws_level))

    target_user = User.objects.filter(id=target_user_id).first()
    pending_invites: list[OrganizationInvite] = []
    if target_user is not None:
        pending_invites = list(
            OrganizationInvite.objects.filter(
                organization=organization,
                target_email__iexact=target_user.email,
                status=InviteStatus.PENDING,
            )
        )
    current_levels = _target_workspace_levels(
        organization, target_user_id, pending_invites
    )

    for ws_id, level in grants:
        if ws_id not in managed:
            raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)
        actor_ws_level = get_effective_workspace_level(
            actor, ws_id, organization=organization
        )
        if actor_ws_level is None or not can_assign_workspace_level(
            actor_ws_level, level, current_levels.get(ws_id, 0)
        ):
            raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)

    for invite in pending_invites:
        if not _actor_may_replace_invite(
            organization=organization,
            actor=actor,
            actor_level=actor_level,
            managed=managed,
            invite=invite,
        ):
            raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)

    return [invite.pk for invite in pending_invites]


def _target_workspace_levels(
    organization: Organization,
    target_user_id: UUID,
    pending_invites: list[OrganizationInvite],
) -> dict[str, int]:
    """The target's level in each workspace of ``organization``, keyed by
    workspace id: the higher of their seat there (an inactive one included)
    and a pending invite's entry, which ``OrganizationInvite.accept()``
    grants."""
    levels: dict[str, int] = {}
    seats = WorkspaceMembership._base_manager.filter(
        user_id=target_user_id,
        workspace__organization=organization,
        deleted=False,
    )
    for seat in seats:
        key = str(seat.workspace_id)
        levels[key] = max(levels.get(key, 0), seat.level_or_legacy)
    for invite in pending_invites:
        for entry in invite.workspace_access or []:
            if not entry.get("workspace_id"):
                continue
            key = str(entry["workspace_id"])
            level = entry.get("level", Level.WORKSPACE_VIEWER)
            levels[key] = max(levels.get(key, 0), level)
    return levels


def _actor_may_replace_invite(
    *,
    organization: Organization,
    actor: User,
    actor_level: int,
    managed: set[str],
    invite: OrganizationInvite,
) -> bool:
    """Whether an actor below org Admin may change a pending ``invite``.

    The actor's org level must be above the invite's, and the actor must
    administer every workspace the invite lists (``managed``), each entry
    below the actor's level in that workspace. An invite that lists no
    workspace is left to org Admins and Owners.
    """
    if actor_level <= (invite.level or 0):
        return False
    entries = [
        entry for entry in invite.workspace_access or [] if entry.get("workspace_id")
    ]
    if not entries:
        return False
    for entry in entries:
        ws_id = str(entry["workspace_id"])
        if ws_id not in managed:
            return False
        actor_ws_level = get_effective_workspace_level(
            actor, ws_id, organization=organization
        )
        level = entry.get("level", Level.WORKSPACE_VIEWER)
        if actor_ws_level is None or level >= actor_ws_level:
            return False
    return True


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
    default_ws_level = (
        Level.WORKSPACE_MEMBER if new_level >= Level.MEMBER else Level.WORKSPACE_VIEWER
    )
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


def _apply_org_level_change(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    target_membership: OrganizationMembership,
    new_level: int,
    workspace_access: list[dict],
    workspace_access_provided: bool,
    ws_level: Optional[int],
    workspace_id: Optional[UUID],
    changes: dict[str, Any],
) -> None:
    # Re-read under the lock so the rank check sees the target's current role.
    target_membership = (
        OrganizationMembership.no_workspace_objects.select_for_update()
        .filter(pk=target_membership.pk)
        .get()
    )
    old_level = target_membership.level_or_legacy
    target_user = User.objects.filter(id=target_user_id).first()
    target_rank = _target_org_rank(organization, target_user, old_level)

    actor_membership = get_org_membership(actor)
    actor_level = actor_membership.level_or_legacy if actor_membership else 0
    if not can_invite_at_level(actor_level, new_level):
        raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)
    # Owners manage anyone; everyone else only users ranked below them.
    if not can_manage_level(actor_level, target_rank):
        raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)

    if old_level >= Level.OWNER and new_level < Level.OWNER:
        enforce_not_last_owner(organization)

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
        if (
            target_rank >= Level.ADMIN
            and not workspace_access_provided
            and target_user is not None
        ):
            # No desired workspace set was sent: bring the workspace access
            # that came with the Admin role down to the new role's default,
            # as change_org_role does. A ws_level edit below still applies.
            _lower_workspace_access(organization, target_user, new_level)
        _apply_workspace_access(
            organization=organization,
            actor=actor,
            target_user_id=target_user_id,
            target_membership=target_membership,
            new_level=new_level,
            workspace_access=workspace_access,
            workspace_access_provided=workspace_access_provided,
            also_keep_ws_id=workspace_id if ws_level is not None else None,
            changes=changes,
        )

    User.objects.filter(id=target_user_id).update(
        organization_role=Level.to_org_string(new_level)
    )

    if target_user:
        pending_invites = OrganizationInvite.objects.filter(
            organization=organization,
            target_email__iexact=target_user.email,
            status=InviteStatus.PENDING,
        )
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


def enforce_not_last_owner(organization: Organization) -> None:
    """``select_for_update`` so a concurrent demote can't push the org below
    one owner. Call inside a transaction."""
    owner_count = (
        OrganizationMembership.objects.select_for_update()
        .filter(organization=organization, is_active=True, level__gte=Level.OWNER)
        .count()
    )
    legacy_owner_count = (
        OrganizationMembership.objects.select_for_update()
        .filter(
            organization=organization,
            is_active=True,
            level__isnull=True,
            role="Owner",
        )
        .count()
    )
    if (owner_count + legacy_owner_count) <= 1:
        raise MemberRoleUpdateError("LAST_OWNER_DEMOTE")


def _enforce_not_last_owner_counting_legacy(organization: Organization) -> None:
    """The last-owner rule for the endpoints that take an organization role
    name. Counts the active owners with a membership row and the owners
    recorded only on the account, with no membership row in
    ``organization``. Call inside a transaction."""
    owner_count = (
        OrganizationMembership.objects.select_for_update()
        .filter(organization=organization, is_active=True)
        .filter(
            Q(level__gte=Level.OWNER)
            | Q(level__isnull=True, role=OrganizationRoles.OWNER)
        )
        .count()
    )
    owner_count += (
        User.objects.filter(
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
            is_active=True,
        )
        .exclude(organization_memberships__organization=organization)
        .count()
    )
    if owner_count <= 1:
        raise MemberRoleUpdateError("LAST_OWNER_DEMOTE")


def change_org_role(
    *,
    organization: Organization,
    actor_level: int,
    target_user: User,
    new_level: int,
) -> int:
    """Set ``target_user``'s organization role to ``new_level``; return the old level.

    For the endpoints that take an organization role name. The membership's
    ``level`` and ``role`` change together (as in ``_apply_org_level_change``),
    so checks that read either one see the new role; the legacy
    ``User.organization_role`` field and any pending invite follow. An account
    with no membership row in this organization keeps only the legacy field,
    which is what its checks read. A change from Admin or above to a lower role
    also lowers the workspace access that came with it.

    Raises ``MemberRoleUpdateError``:
    - ``ROLE_ASSIGN_FORBIDDEN`` (403) unless ``new_level`` is at or below the
      actor's own level and the actor outranks the target (Owners manage
      anyone, other Owners included);
    - ``MEMBER_DEACTIVATED_ROLE_UPDATE`` when the membership is deactivated and
      no invite is pending;
    - ``LAST_OWNER_DEMOTE`` when the change would leave no active owner.
    """
    if not can_invite_at_level(actor_level, new_level):
        raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)

    new_role = Level.to_org_string(new_level)
    with transaction.atomic():
        # Lock order: the account row, then its membership rows, as in
        # update_member_role.
        target_user.lock_row()
        membership = (
            OrganizationMembership.no_workspace_objects.select_for_update()
            .filter(user=target_user, organization=organization)
            .first()
        )
        if membership is not None:
            old_level = membership.level_or_legacy
        else:
            old_level = Level.STRING_TO_LEVEL.get(target_user.organization_role, 0)
        target_rank = _target_org_rank(organization, target_user, old_level)

        if not can_manage_level(actor_level, target_rank):
            raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)

        # A deactivated member is reactivated first, as in update_member_role;
        # a member still awaiting an invite accept can be changed.
        if (
            membership is not None
            and not membership.is_active
            and not _has_pending_invite(organization, target_user.id)
        ):
            raise MemberRoleUpdateError("MEMBER_DEACTIVATED_ROLE_UPDATE")

        # Only active owners are counted, so lowering a pending Owner invitee
        # leaves the count as is.
        if (
            old_level >= Level.OWNER
            and new_level < Level.OWNER
            and (membership is None or membership.is_active)
        ):
            _enforce_not_last_owner_counting_legacy(organization)

        if membership is not None:
            membership.level = new_level
            membership.role = new_role
            membership.save(update_fields=["level", "role"])

        User.objects.filter(id=target_user.id).update(organization_role=new_role)
        target_user.organization_role = new_role

        # OrganizationInvite.accept() grants the invite's level and workspace
        # access, so a pending invite has to carry the new level too. An
        # Admin or Owner gets every workspace as workspace admin, as on the
        # members endpoint.
        pending_invites = OrganizationInvite.objects.filter(
            organization=organization,
            target_email__iexact=target_user.email,
            status=InviteStatus.PENDING,
        )
        if new_level >= Level.ADMIN:
            pending_invites.update(
                level=new_level,
                workspace_access=_invite_workspace_access(
                    organization=organization,
                    new_level=new_level,
                    workspace_access=[],
                    workspace_access_provided=True,
                ),
            )
        else:
            pending_invites.update(level=new_level)

        if target_rank >= Level.ADMIN > new_level:
            _lower_workspace_access(organization, target_user, new_level)

    return old_level


def _target_org_rank(
    organization: Organization, target_user: Optional[User], row_level: int
) -> int:
    """The rank to check before changing ``target_user``'s role: the higher of
    ``row_level`` and the level of a pending invite in ``organization``, which
    ``OrganizationInvite.accept()`` grants."""
    if target_user is None:
        return row_level
    invite_levels = OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    ).values_list("level", flat=True)
    return max([row_level, *invite_levels])


def _lower_workspace_access(
    organization: Organization, target_user: User, new_level: int
) -> None:
    """Bring the workspace access granted with an Admin role down to the default
    for ``new_level``: the target's workspace memberships in this organization
    and the workspace access on a pending invite. Inactive and soft-deleted
    memberships are lowered too, so a later restore does not bring the old
    level back. Levels are lowered; no entry is removed and no membership is
    activated or restored."""
    cap = Level.get_default_ws_level(new_level)
    ws_memberships = WorkspaceMembership._base_manager.filter(
        user=target_user, workspace__organization=organization
    )
    for ws_membership in ws_memberships:
        if ws_membership.level_or_legacy > cap:
            ws_membership.level = cap
            ws_membership.role = Level.to_ws_role(cap)
            ws_membership.save(update_fields=["level", "role"])

    pending_invites = OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    )
    for invite in pending_invites:
        invite.workspace_access = [
            {**entry, "level": min(entry.get("level", Level.WORKSPACE_VIEWER), cap)}
            for entry in invite.workspace_access or []
        ]
        invite.save(update_fields=["workspace_access"])


def pending_workspace_invitees(organization, emails, user_ids=None):
    """The rows of :func:`pending_workspace_invitee_rows`, keyed by
    normalized address."""
    return {
        membership.email_lower: membership
        for membership in pending_workspace_invitee_rows(
            organization, emails, user_ids=user_ids
        )
    }


def pending_workspace_invitee_rows(organization, emails, user_ids=None):
    """Lock the org memberships of the pending invitees in a batch of
    normalized addresses, one row per account: accounts whose addresses
    differ only in case each keep their own row.

    A pending invitee has a pending invite in ``organization`` and has not
    accepted it: their org row is inactive, or their account is inactive and
    has never signed in. A re-sent invite, or one sent again after a
    cancel, can leave such an account's org row active, so the row's
    ``is_active`` alone does not decide it.

    With ``user_ids``, only those accounts are looked at: a caller that
    locked the named accounts first passes the ones it locked, so no org
    row is locked ahead of its account."""
    invites = OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=OuterRef("user__email"),
        status=InviteStatus.PENDING,
    )
    memberships = (
        OrganizationMembership.no_workspace_objects.select_for_update(of=("self",))
        .select_related("user")
        .annotate(email_lower=Lower("user__email"))
        .filter(
            Q(is_active=False)
            | Q(user__is_active=False, user__last_login__isnull=True),
            Exists(invites),
            organization=organization,
            email_lower__in=emails,
        )
        .order_by("pk")
    )
    if user_ids is not None:
        memberships = memberships.filter(user_id__in=user_ids)
    return list(memberships)


def assign_pending_workspace_seat(*, org_membership, workspace, seat, level, actor):
    """Record the requested seat now; invite acceptance activates it."""
    role = Level.to_ws_role(level)
    with transaction.atomic():
        if seat is None:
            seat = create_workspace_membership(
                workspace=workspace,
                user=org_membership.user,
                organization_membership=org_membership,
                role=role,
                level=level,
                invited_by=actor,
                is_active=False,
            )
            _set_invite_workspace_level(
                workspace.organization, org_membership.user, workspace.pk, level
            )
        else:
            seat.organization_membership = org_membership
            seat.is_active = False
            if seat.deleted:
                seat.deleted = False
                seat.deleted_at = None
                seat.invited_by = actor
            set_member_workspace_role(
                organization=workspace.organization,
                target_user=org_membership.user,
                membership=seat,
                role=role,
                level=level,
            )
    return seat


def set_member_workspace_role(
    *,
    organization: Organization,
    target_user: User,
    membership: WorkspaceMembership,
    role: str,
    level: int,
) -> None:
    """Set the role and level of ``target_user``'s workspace ``membership`` and
    save it, with any other field changes the caller made on it.

    ``OrganizationInvite.accept()`` writes workspace memberships from the
    invite's ``workspace_access``, so a pending invite's entry for this
    workspace takes the same level (and is added if it is missing). Without a
    pending invite only the membership changes.
    """
    with transaction.atomic():
        membership.role = role
        membership.level = level
        membership.save()
        _set_invite_workspace_level(
            organization, target_user, membership.workspace_id, level
        )


def _set_invite_workspace_level(
    organization: Organization, target_user: User, workspace_id: Any, level: int
) -> None:
    """Set the level of ``workspace_id`` in the target's pending invite's
    ``workspace_access`` (adding the entry if missing). Call inside a
    transaction."""
    workspace_id = str(workspace_id)
    pending_invites = OrganizationInvite.objects.select_for_update().filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    )
    for invite in pending_invites:
        entries = [dict(entry) for entry in invite.workspace_access or []]
        matched = False
        for entry in entries:
            if str(entry.get("workspace_id")) == workspace_id:
                entry["level"] = int(level)
                matched = True
        if not matched:
            entries.append({"workspace_id": workspace_id, "level": int(level)})
        invite.workspace_access = entries
        invite.save(update_fields=["workspace_access"])


def _active_ws_membership_defaults(
    level: int, target_membership: OrganizationMembership, actor: User
) -> dict[str, Any]:
    """``defaults`` for an ``update_or_create`` that grants/refreshes an active
    workspace membership at ``level`` (un-soft-deletes if it was revoked)."""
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
    target_user_id: UUID,
    target_membership: OrganizationMembership,
    new_level: int,
    workspace_access: list[dict],
    workspace_access_provided: bool,
    also_keep_ws_id: Optional[UUID],
    changes: dict[str, Any],
) -> None:
    default_ws_level = (
        Level.WORKSPACE_MEMBER if new_level >= Level.MEMBER else Level.WORKSPACE_VIEWER
    )
    for ws_entry in workspace_access:
        ws_id = ws_entry.get("workspace_id")
        ws_level = ws_entry.get("level", default_ws_level)
        if ws_id:
            WorkspaceMembership._base_manager.update_or_create(
                workspace_id=ws_id,
                user_id=target_user_id,
                defaults=_active_ws_membership_defaults(
                    ws_level, target_membership, actor
                ),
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
    revoke_scope = _revocable_workspace_ids(organization, actor)
    if revoke_scope is not None:
        revoke_qs = revoke_qs.filter(workspace_id__in=revoke_scope)

    revoked = revoke_qs.update(is_active=False, deleted=True, deleted_at=timezone.now())
    if revoked:
        changes["revoked_workspaces"] = revoked


def _revocable_workspace_ids(
    organization: Organization, actor: User
) -> Optional[set[UUID]]:
    """Workspace ids the ``actor`` is authorized to revoke access within.

    - Org admins/owners (``level >= ADMIN``) may revoke org-wide → ``None``
      (no scope restriction; owners can revoke anyone, admins are already
      limited to managing members/viewers by ``CanManageTargetUser``).
    - Everyone else (an org member/viewer who happens to be a workspace admin)
      may revoke only within the workspaces they themselves administer.
    """
    actor_membership = get_org_membership(actor)
    actor_level = actor_membership.level_or_legacy if actor_membership else 0
    if actor_level >= Level.ADMIN:
        return None

    memberships = WorkspaceMembership.objects.filter(
        user=actor,
        workspace__organization=organization,
        is_active=True,
    ).only("workspace_id", "level", "role")
    return {
        m.workspace_id
        for m in memberships
        if m.level_or_legacy >= Level.WORKSPACE_ADMIN
    }


def _apply_ws_level_change(
    *,
    actor: User,
    target_user_id: UUID,
    target_membership: OrganizationMembership,
    workspace_id: UUID,
    ws_level: int,
    changes: dict[str, Any],
) -> None:
    # `_base_manager` (not `all_objects`, which still applies the current-workspace
    # context filter): when the request context is workspace A but `workspace_id`
    # is B, the scoped manager hides B's existing membership, so update_or_create
    # would try to INSERT a duplicate (workspace, user) row and 500 on the unique
    # constraint instead of updating it. Matches `_apply_workspace_access`.
    existing_ws = WorkspaceMembership._base_manager.filter(
        workspace_id=workspace_id,
        user_id=target_user_id,
    ).first()
    old_ws = existing_ws.level_or_legacy if existing_ws else None

    WorkspaceMembership._base_manager.update_or_create(
        workspace_id=workspace_id,
        user_id=target_user_id,
        defaults=_active_ws_membership_defaults(ws_level, target_membership, actor),
    )
    changes["ws_level"] = {"old": old_ws, "new": ws_level}
