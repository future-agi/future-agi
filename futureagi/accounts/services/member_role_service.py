"""Service layer for ``MemberRoleUpdateAPIView``."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, NamedTuple, Optional
from uuid import UUID

from django.db import OperationalError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from psycopg import errors as psycopg_errors

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.member_rank import actor_level_from_locked_row, outranks_level
from tfc.constants.levels import Level
from tfc.permissions.utils import can_invite_at_level, get_org_membership

# The ``error_codes`` key of a role update that lost a deadlock, or found
# after its locks a seat it may revoke that it had not picked and locked, and
# was rolled back whole: nothing was written, and the same request may be
# sent again.
ROLE_UPDATE_CONFLICT_RETRY = "ROLE_UPDATE_CONFLICT_RETRY"
# Seconds a caller is told to wait before it sends the request again.
ROLE_UPDATE_RETRY_AFTER_S = 1
# PostgreSQL's SQLSTATE for deadlock_detected.
_DEADLOCK_SQLSTATE = "40P01"


class MemberRoleUpdateError(Exception):
    """Domain error raised by ``update_member_role``.

    ``code`` is the ``error_codes`` key the caller maps to its transport.
    ``status_code`` is the HTTP status to use (400 for input/state errors,
    403 for authz, 409 for a deadlock the update lost or a seat it may
    revoke that it had not picked and locked). ``retryable``
    is set only on that 409: the transaction was rolled back whole, so the
    caller may send the same request again after
    ``ROLE_UPDATE_RETRY_AFTER_S`` seconds.
    """

    def __init__(self, code: str, status_code: int = 400, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.retryable = retryable


def _is_deadlock(exc: OperationalError) -> bool:
    """Whether ``exc`` is PostgreSQL's deadlock_detected (SQLSTATE 40P01).

    Django raises its own ``OperationalError`` from the driver's error, so
    the driver's error is ``__cause__``. psycopg 3, which the repo uses,
    raises ``errors.DeadlockDetected`` and exposes the code as
    ``sqlstate``; psycopg2 exposes it as ``pgcode``. Both are read."""
    cause = exc.__cause__
    if cause is None:
        return False
    if isinstance(cause, psycopg_errors.DeadlockDetected):
        return True
    return _DEADLOCK_SQLSTATE in (
        getattr(cause, "sqlstate", None),
        getattr(cause, "pgcode", None),
    )


@contextmanager
def _deadlock_refused_as_retryable() -> Iterator[None]:
    """Turn a deadlock raised in the block into a retryable refusal.

    Entered just outside the ``transaction.atomic`` that takes the row
    locks and makes the writes, so by the time the error reaches it that
    block has already rolled back: nothing the update wrote is kept. It is
    never caught inside the block, at a savepoint that would keep the
    writes made before it. That covers a deadlock on any statement of the
    block and one raised at its commit (by a deferred foreign key check).

    Only when that ``atomic`` is the outermost transaction on the
    connection. Neither caller opens one around the update (the REST view
    and the assistant's tool), and ``ATOMIC_REQUESTS`` is not set, so in
    both the block is the whole transaction and is rolled back on the
    server. Inside a caller's transaction the block is a savepoint: the
    caller's transaction still holds the locks taken before it, so a
    retry there is not clean, and the error is raised unchanged for the
    caller's own transaction boundary to roll back. Every other
    ``OperationalError`` is raised unchanged too."""
    outermost = not transaction.get_connection().in_atomic_block
    try:
        yield
    except OperationalError as exc:
        if outermost and _is_deadlock(exc):
            raise MemberRoleUpdateError(
                ROLE_UPDATE_CONFLICT_RETRY, status_code=409, retryable=True
            ) from exc
        raise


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

    Under the row locks the actor must still outrank the target (an Owner
    outranks anyone, anyone else needs a strictly higher level), and below
    org Admin the workspace rules are applied again to the target's locked
    workspace rows (only those in the workspaces the request names and those
    it may revoke) and the actor's workspace rows as read after the locks
    (read, not locked; see ``_lock_and_reread_target``). The actor's level
    is read from the actor's own membership row, locked with the target's,
    and by decision has no fallback to the account's legacy
    ``organization_role``: an actor with no active row in the organization
    acts at level 0 (``actor_level_from_locked_row``), as the route's
    permission check reads it. Member removal is different: it falls back
    to the legacy role for the actor.

    A deadlock the update loses (SQLSTATE 40P01) rolls the whole
    transaction back and is raised as a retryable ``MemberRoleUpdateError``
    with ``ROLE_UPDATE_CONFLICT_RETRY`` and status 409 (see
    ``_deadlock_refused_as_retryable``). Below org Admin, a revoke that
    finds under its locks a seat it may take that it did not pick and lock
    is refused with the same retryable error before any write (see
    ``_lock_and_reread_target``). Known limits, both handled by that
    retryable error until every writer of these rows saves them in one
    order (the single seat-writer order follow-up):

    1. Multi-seat writes. Below org Admin, an edit that locks more than one
       of the target's workspace rows (a ``workspace_access`` list that
       names several workspaces, or one that revokes) locks them in pk
       order, while a multi-workspace invite writer saves the same target's
       rows one by one in workspace order. Each can hold one of the
       target's rows and wait for another. A single workspace edit
       (``ws_level`` + ``workspace_id``, with no ``workspace_access``)
       locks at most one of the target's rows, so it is not in this shape.
       At org Admin and above the update writes several of the target's
       workspace rows without an up-front lock (as at base), each locked
       by its own write, so it can meet the same writers in another order.
    2. A batch invite holds a target's workspace row, then saves the org
       membership row of an invitee it turns back on, while a role edit of
       that invitee holds that org membership row and then waits on a row
       the invite holds.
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

    # The deadlock conversion sits outside the atomic block, so a deadlock
    # is turned into the retryable refusal only once the block (the whole
    # transaction) has rolled back.
    with _deadlock_refused_as_retryable(), transaction.atomic():
        # Lock order, as on every member-changing path: the account rows, then
        # the target's pending invites (pk order), then the membership rows,
        # then, below org Admin, the target's workspace membership rows this
        # update writes or may revoke (those in the named workspaces, and on
        # a revoke the ones it may take). The actor's workspace rows are not
        # locked: they are read again after these locks. The target's and the
        # actor's accounts are locked with the organization's legacy Owner
        # accounts in one statement in id order, as every last-owner path
        # takes them.
        lock_owner_accounts(organization, target_user_id, actor.pk)
        locked = _lock_and_reread_target(
            organization=organization,
            actor=actor,
            target_user_id=target_user_id,
            target_membership=target_membership,
            lock_invites=org_level is not None,
            named_ws_ids=_named_workspace_ids(
                workspace_access=workspace_access,
                ws_level=ws_level,
                workspace_id=workspace_id,
            ),
            # Only an org level change with ``workspace_access`` sent revokes
            # (``_apply_workspace_access``).
            revokes=org_level is not None and workspace_access_provided,
        )
        if locked.scope is not None:
            _recheck_workspace_scope(
                locked,
                workspace_access=workspace_access,
                ws_level=ws_level,
                workspace_id=workspace_id,
            )

        if org_level is not None:
            _apply_org_level_change(
                organization=organization,
                actor=actor,
                actor_level=locked.actor_level,
                revoke_scope=locked.scope,
                revocable_seat_pks=locked.revocable_seat_pks,
                target_seats_now=locked.target_seats_now,
                target_user_id=target_user_id,
                target_membership=target_membership,
                checked_invite_levels=locked.checked_invite_levels,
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
    named_ws_ids = _refuse_workspace_access_outside_scope(scope, workspace_access)
    _refuse_peer_workspace_admin_rows(target_user_id, named_ws_ids)


def _refuse_workspace_access_outside_scope(
    scope: set[UUID], workspace_access: list[dict]
) -> list:
    """Refuse a ``workspace_access`` entry for a workspace outside ``scope``
    (the workspaces the actor administers), or at Workspace Admin or above.
    Returns the workspace ids the entries name."""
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
    return named_ws_ids


def _refuse_ws_level_outside_scope(
    scope: set[UUID], ws_level: int, workspace_id: UUID
) -> None:
    """Refuse a single workspace level (``ws_level`` + ``workspace_id``) for
    a workspace outside ``scope`` (the workspaces the actor administers), or
    at Workspace Admin or above."""
    if str(workspace_id) not in {str(ws_id) for ws_id in scope}:
        raise MemberRoleUpdateError("WS_ADMIN_REQUIRED", status_code=403)
    if ws_level >= Level.WORKSPACE_ADMIN:
        raise MemberRoleUpdateError("WS_ROLE_ASSIGN_FORBIDDEN", status_code=403)


def _refuse_peer_workspace_admin_rows(target_user_id: UUID, ws_ids: list) -> None:
    """Refuse when the target's stored row in any of ``ws_ids`` is at
    Workspace Admin, active or not: a peer Workspace Admin removed from a
    workspace is still one, and only an org Admin or Owner changes them.

    Read on ``default``: the revoke calls it inside its transaction on rows
    it locked, and a plain read could otherwise go to the read replica."""
    rows = (
        WorkspaceMembership._base_manager.using("default")
        .filter(workspace_id__in=ws_ids, user_id=target_user_id, deleted=False)
        .only("level", "role")
    )
    if any(row.level_or_legacy >= Level.WORKSPACE_ADMIN for row in rows):
        raise MemberRoleUpdateError("WS_ROLE_MODIFY_FORBIDDEN", status_code=403)


def _refuse_locked_peer_workspace_admin(target_ws_rows: list, ws_ids: list) -> None:
    """``_refuse_peer_workspace_admin_rows`` on the target's workspace rows
    already read under their lock: refuse when the row in any of ``ws_ids``
    is at Workspace Admin and not removed, active or not."""
    named = {str(ws_id) for ws_id in ws_ids}
    if any(
        str(row.workspace_id) in named
        and not row.deleted
        and row.level_or_legacy >= Level.WORKSPACE_ADMIN
        for row in target_ws_rows
    ):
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
    _refuse_ws_level_outside_scope(scope, ws_level, workspace_id)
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


def _workspace_ids_in(entries: Any) -> set[UUID]:
    """The workspace ids that ``workspace_access`` entries name. An entry
    with no id, or one that is not a UUID, is skipped."""
    ids: set[UUID] = set()
    for entry in entries or []:
        raw = entry.get("workspace_id") if isinstance(entry, dict) else None
        if not raw:
            continue
        try:
            ids.add(UUID(str(raw)))
        except ValueError:
            continue
    return ids


def _named_workspace_ids(
    *,
    workspace_access: list[dict] | None,
    ws_level: int | None,
    workspace_id: UUID | None,
) -> set[UUID]:
    """The workspaces the request names: every ``workspace_access`` entry's
    workspace and, on the ``ws_level`` path, ``workspace_id``."""
    named = _workspace_ids_in(workspace_access)
    if ws_level is not None and workspace_id is not None:
        named.add(UUID(str(workspace_id)))
    return named


class _LockedTarget(NamedTuple):
    """What ``_lock_and_reread_target`` read under the row locks, and the
    target's rows and the actor's scope it read after them."""

    # Invite id -> level for the target's pending invites it locked.
    checked_invite_levels: dict[UUID, int]
    # The actor's org level, from the actor's locked membership row.
    actor_level: int
    # ``None`` at org Admin and above. Below it, the workspaces the actor
    # administers among those the request can touch, from the actor's
    # workspace rows there as read after the locks (read, not locked).
    scope: set[UUID] | None
    # Below org Admin, the target's workspace rows it locked: those in the
    # workspaces the request names and, on a revoke, those the revoke may
    # take. Empty at org Admin and above.
    target_ws_rows: list
    # ``None`` at org Admin and above, where the revoke is not limited.
    # Below it, the pks of the rows in ``target_ws_rows`` locked as ones the
    # revoke may take: the revoke takes no other row. Empty when the
    # request does not revoke.
    revocable_seat_pks: set[UUID] | None
    # On a revoke below org Admin, ``(pk, workspace_id)`` of the target's
    # active workspace rows outside the named workspaces, read right after
    # the seat lock: the only rows the revoke's last-workspace check may
    # count as kept (those still on and not removed).
    # Empty otherwise.
    target_seats_now: list[tuple[UUID, UUID]]


def _lock_and_reread_target(
    *,
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    target_membership: OrganizationMembership,
    lock_invites: bool,
    named_ws_ids: set[UUID],
    revokes: bool,
) -> _LockedTarget:
    """Lock the target's rows and the actor's membership row after the
    account rows and read them again, then read the actor's workspace rows
    again.

    Order, as on every member-changing path: the account rows (already held),
    then the target's pending invites in pk order (for an organization level
    change, which rewrites them), then the membership rows: the target's and
    the actor's with the organization's active Owner rows, in one pk-ordered
    statement. Refuses a membership removed, moved to another user or
    organization, or deactivated with no pending invite, after the checks
    made before the transaction, then a target the actor no longer outranks.

    Below org Admin it then locks, in one pk-ordered statement, only the
    target's workspace rows this update writes or checks, and none of the
    actor's:

    - the target's rows in ``named_ws_ids`` (the workspaces the request
      names, which it writes and checks for a peer Workspace Admin). A single
      workspace edit (``ws_level`` + ``workspace_id``) locks one row, or none
      when the target has no row there yet;
    - with ``revokes`` (an org level change with ``workspace_access`` sent),
      also the rows the revoke may take: the target's active rows outside
      ``named_ws_ids`` in workspaces the actor administers, picked by a plain
      read just before the lock (``_revocable_seat_pks``).

    The target's other workspace rows are not locked. After that lock, in
    this order: with ``revokes``, the seat read, which reads the target's
    active rows outside ``named_ws_ids`` again, with a new plain query on
    ``default``; then the scope read, which reads the actor's workspace rows
    again, with a new plain query (no row lock), in the workspaces the
    request can touch: ``named_ws_ids``, those of the rows it locked, those
    the locked invites list and, with ``revokes``, those of the target's
    rows the seat read found; then the check below, which, with ``revokes``,
    makes the seat read and the scope read once more after its pick and
    refuses the update if either changed. The actor's scope comes
    from the scope read, and the revoke takes only the rows locked as ones
    it may take that are in that scope. The actor's rows are read rather
    than locked so that the update adds no lock edge with a writer of the
    actor's workspace rows (an invite or re-invite of the actor, say) that
    holds one of them while it waits on a row this update holds.

    The rows the revoke may take are picked before they are locked, so the
    check makes the pick again from the seat read and the scope read: the
    target's active rows outside ``named_ws_ids`` in workspaces in the
    actor's scope. If that finds a row the first pick did not (a row of the
    target turned on or added, or a workspace the actor was made Workspace
    Admin of, after the first pick and before those reads), the update is
    refused with the retryable ``ROLE_UPDATE_CONFLICT_RETRY`` (409) before
    any write: the transaction rolls back whole, and the same request sent
    again picks and locks that row too. The revoke never writes a row it
    did not lock first. A picked row changed before the lock is read again
    under it: one at Workspace Admin by then is refused by the peer check
    in ``_recheck_workspace_scope``, before any write; one turned off by
    then is not revoked.

    The seat read is returned too (``target_seats_now``), and the revoke's
    last-workspace check (``_apply_workspace_access``) counts as kept only
    the rows of that read it does not revoke that are still on and not
    removed, and any named row it writes on. A row of the target turned on
    or added after the seat read is neither revoked nor counted as kept, as
    if this update had run first; a row of that read turned off or removed
    since is not counted, as if that change had run first.

    Known limit: a change to one of the actor's workspace rows that commits
    after the scope read and before this update commits is not seen. That
    window is left to the follow-up that gives every workspace row writer a
    single lock order.
    """
    checked_invite_levels: dict[UUID, int] = {}
    invite_ws_ids: set[UUID] = set()
    if lock_invites:
        for invite_id, level, access in (
            _pending_invites(organization, target_user_id)
            .select_for_update()
            .order_by("pk")
            .values_list("id", "level", "workspace_access")
        ):
            checked_invite_levels[invite_id] = level
            # The invite rewrite drops an entry by the actor's scope, so the
            # workspaces the locked invites list are ones it can touch.
            invite_ws_ids |= _workspace_ids_in(access)
    # The target's membership row is locked together with the organization's
    # active Owner rows in one pk-ordered statement, as the removal and
    # last-owner paths take them, so a role change and a removal of two
    # different Owners cannot each hold one row and wait for the other. The
    # actor's membership row is in the same statement, so the level the actor
    # acts at cannot change until the update commits. Only an active actor row
    # is locked: an inactive or removed one acts at level 0 and is refused
    # either way, and leaving it out keeps it clear of writers that turn such
    # rows back on.
    #
    # FOR NO KEY UPDATE, not FOR UPDATE: a writer that inserts a workspace
    # row pointing at one of these rows takes FOR KEY SHARE on it for its
    # foreign key check when it commits (the constraints are deferred), and
    # that does not wait on this lock. The lock still conflicts with FOR
    # UPDATE, FOR NO KEY UPDATE and FOR SHARE and with every UPDATE or DELETE
    # of the row, so the actor's and the target's levels stay as read here
    # until the update commits.
    owner_rows = Q(level__gte=Level.OWNER) | Q(level__isnull=True, role="Owner")
    target_match = Q(
        pk=target_membership.pk, user_id=target_user_id, organization=organization
    )
    locked_rows = list(
        OrganizationMembership.all_objects.select_for_update(no_key=True)
        .filter(
            target_match
            | (owner_rows & Q(organization=organization, is_active=True, deleted=False))
            | Q(
                user_id=actor.pk,
                organization=organization,
                is_active=True,
                deleted=False,
            )
        )
        .order_by("pk")
        .only("id", "user", "organization", "deleted", "is_active", "level", "role")
    )
    target_row = next(
        (row for row in locked_rows if row.pk == target_membership.pk), None
    )
    # The row can also come back as the actor's or an Owner's, so its user
    # and organization are checked here too.
    if (
        target_row is None
        or target_row.deleted
        or str(target_row.user_id) != str(target_user_id)
        or str(target_row.organization_id) != str(organization.pk)
    ):
        raise MemberRoleUpdateError("MEMBER_NOT_IN_ORG")
    # The level, role and state the update goes on from (the rank check
    # below, the old level the org level change reads) are the locked row's,
    # read on ``default`` under the lock. A refresh of ``target_membership``
    # would read on the alias it was loaded from, which may be a replica.
    target_membership.level = target_row.level
    target_membership.role = target_row.role
    target_membership.is_active = target_row.is_active
    if not target_membership.is_active and not _has_pending_invite(
        organization, target_user_id
    ):
        raise MemberRoleUpdateError("MEMBER_DEACTIVATED_ROLE_UPDATE")

    # At most one row per user and organization is not removed.
    actor_row = next(
        (
            row
            for row in locked_rows
            if str(row.user_id) == str(actor.pk) and not row.deleted
        ),
        None,
    )
    actor_level = actor_level_from_locked_row(actor_row)
    # Before the last-owner check, so a target raised to the organization's
    # only Owner is refused as one the actor does not outrank.
    if not outranks_level(actor_level, target_row.level_or_legacy):
        raise MemberRoleUpdateError("ROLE_ASSIGN_FORBIDDEN", status_code=403)
    if actor_level >= Level.ADMIN:
        return _LockedTarget(checked_invite_levels, actor_level, None, [], None, [])

    # Below org Admin, the actor's scope and the target's workspace rows
    # decide what may be written. Only the target's rows this update writes
    # or may revoke are locked, last, in one pk-ordered statement. None of
    # the actor's workspace rows is locked.
    revocable = (
        _revocable_seat_pks(organization, actor, target_user_id, named_ws_ids)
        if revokes
        else set()
    )
    target_ws_rows = _lock_target_seats(
        organization, target_user_id, named_ws_ids, revocable
    )
    # On a revoke, the rows it may take are read again after the lock, so
    # the pick can be made again below from reads made after the lock. The
    # same read is what the revoke's last-workspace check counts as kept.
    seats_now = (
        _target_seats_outside(organization, target_user_id, named_ws_ids)
        if revokes
        else []
    )
    # The workspaces this request can touch: every target row it writes or
    # revokes is in one of them, as is every invite entry it may drop, and,
    # on a revoke, every row it would pick now.
    reach = (
        named_ws_ids
        | invite_ws_ids
        | {row.workspace_id for row in target_ws_rows}
        | {ws_id for _, ws_id in seats_now}
    )
    scope = _reread_actor_scope(organization, actor, reach)
    # The seat read and the scope read are two statements. Read both once
    # more, seats then scope: if either changed in between (a row granted,
    # restored, removed or turned off, on either side), the reads may not
    # describe one moment, so answer with the retryable conflict before any
    # write.
    if revokes and (
        set(_target_seats_outside(organization, target_user_id, named_ws_ids))
        != set(seats_now)
        or _reread_actor_scope(organization, actor, reach) != scope
    ):
        raise MemberRoleUpdateError(
            ROLE_UPDATE_CONFLICT_RETRY, status_code=409, retryable=True
        )
    revocable_seat_pks = {row.pk for row in target_ws_rows if row.pk in revocable}
    # A row the pick would take now that is not among the rows locked as
    # ones the revoke may take: refuse before any write rather than leave it
    # on and count it as kept. The rollback is whole, and a retry picks and
    # locks it.
    if any(pk not in revocable_seat_pks for pk, ws_id in seats_now if ws_id in scope):
        raise MemberRoleUpdateError(
            ROLE_UPDATE_CONFLICT_RETRY, status_code=409, retryable=True
        )
    return _LockedTarget(
        checked_invite_levels,
        actor_level,
        scope,
        target_ws_rows,
        revocable_seat_pks,
        seats_now,
    )


def _revocable_seat_pks(
    organization: Organization,
    actor: User,
    target_user_id: UUID,
    named_ws_ids: set[UUID],
) -> set[UUID]:
    """The pks of the target's workspace rows a revoke may take, picked by
    plain reads (no row lock) just before ``_lock_target_seats`` locks them:
    the target's active rows in the organization outside ``named_ws_ids``
    (the rows ``_apply_workspace_access`` revokes, before its scope filter)
    in workspaces the actor administers. Pinned to ``default``, as in
    ``_reread_actor_scope``.

    Only which rows to lock is decided here. What the revoke takes is
    decided after the lock, from the actor's scope read again then, and
    only among the rows locked here. ``_lock_and_reread_target`` makes the
    pick again after the lock and refuses, retryably, a row it adds."""
    seats = _target_seats_outside(organization, target_user_id, named_ws_ids)
    if not seats:
        return set()
    administered = _actor_admin_workspaces(
        organization, actor, {ws_id for _, ws_id in seats}
    )
    return {pk for pk, ws_id in seats if ws_id in administered}


def _target_seats_outside(
    organization: Organization, target_user_id: UUID, named_ws_ids: set[UUID]
) -> list[tuple[UUID, UUID]]:
    """``(pk, workspace_id)`` of the target's usable (on and not removed)
    workspace rows in the organization outside ``named_ws_ids``: the rows a
    revoke may take before its scope filter. A new plain query on
    ``default`` (no row lock), made by ``_revocable_seat_pks`` before the
    lock and by ``_lock_and_reread_target`` twice after it, around the
    actor's scope read."""
    return list(
        WorkspaceMembership._base_manager.using("default")
        .filter(
            user_id=target_user_id,
            workspace__organization=organization,
            is_active=True,
            deleted=False,
        )
        .exclude(workspace_id__in=named_ws_ids)
        .values_list("pk", "workspace_id")
    )


def _lock_target_seats(
    organization: Organization,
    target_user_id: UUID,
    named_ws_ids: set[UUID],
    revocable: set[UUID],
) -> list:
    """Lock, in one pk-ordered statement, the target's workspace rows in the
    organization that are in ``named_ws_ids`` or whose pk is in
    ``revocable``, and return them as read under the lock. ``of`` leaves the
    joined workspace rows unlocked.

    The named workspaces are matched by workspace, not by pks read earlier,
    so a row inserted there before the lock is locked and checked too. With
    nothing to lock, no statement is run."""
    wanted = Q()
    if named_ws_ids:
        wanted |= Q(workspace_id__in=named_ws_ids)
    if revocable:
        wanted |= Q(pk__in=revocable)
    if not wanted:
        return []
    return list(
        WorkspaceMembership._base_manager.select_for_update(of=("self",))
        .filter(wanted, user_id=target_user_id, workspace__organization=organization)
        .order_by("pk")
        .only("id", "user", "workspace", "deleted", "is_active", "level", "role")
    )


def _reread_actor_scope(
    organization: Organization, actor: User, reach: set[UUID]
) -> set[UUID]:
    """The workspaces in ``reach`` that the actor administers (an active row
    in the organization, not removed, at Workspace Admin), as
    ``_revocable_workspace_ids`` reads them.

    Called inside the transaction, after the row locks. It runs a new
    query each time, a plain read with no row lock, so under read committed
    (the connections' default isolation level) it sees every change to the
    actor's rows committed before it runs, including one committed after the
    checks made before the transaction or while this update waited on its
    locks. No earlier queryset result is reused.

    The read is pinned to ``default``, the connection the transaction runs
    on. A plain read carries no lock hint, so the read-replica router could
    otherwise send it to the replica, outside the transaction and behind
    it."""
    return _actor_admin_workspaces(organization, actor, reach)


def _actor_admin_workspaces(
    organization: Organization, actor: User, reach: set[UUID]
) -> set[UUID]:
    """The read ``_reread_actor_scope`` makes: the workspaces in ``reach``
    where the actor has an active row in the organization, not removed, at
    Workspace Admin, read on ``default`` with a new plain query. Also used by
    ``_revocable_seat_pks``, before the lock, to pick which rows to lock."""
    if not reach:
        return set()
    rows = (
        WorkspaceMembership._base_manager.using("default")
        .filter(
            user_id=actor.pk,
            workspace__organization=organization,
            workspace_id__in=reach,
            is_active=True,
            deleted=False,
        )
        .only("id", "workspace", "level", "role")
    )
    return {
        row.workspace_id for row in rows if row.level_or_legacy >= Level.WORKSPACE_ADMIN
    }


def _recheck_workspace_scope(
    locked: _LockedTarget,
    *,
    workspace_access: list[dict] | None,
    ws_level: int | None,
    workspace_id: UUID | None,
) -> None:
    """Below org Admin, the workspace rules checked before the transaction
    (``_check_workspace_access_in_actor_scope`` and the workspace part of
    ``_check_sub_admin_level_change``), applied again to what
    ``_lock_and_reread_target`` read: the actor's scope, from the actor's
    workspace rows read after the locks, the cap below Workspace Admin, and
    no change to a peer Workspace Admin, from the target's locked workspace
    rows. Runs before any write.

    The peer rule also covers the rows the revoke takes: a row locked as one
    it may take that is active and in the actor's scope, at Workspace Admin
    as read under its lock (raised after the pick, say), refuses the update
    here, before any write, rather than after the writes that come before
    the revoke."""
    scope = locked.scope
    assert scope is not None, "only called below org Admin"
    if workspace_access:
        named_ws_ids = _refuse_workspace_access_outside_scope(scope, workspace_access)
        _refuse_locked_peer_workspace_admin(locked.target_ws_rows, named_ws_ids)
    if ws_level is not None and workspace_id is not None:
        _refuse_ws_level_outside_scope(scope, ws_level, workspace_id)
        _refuse_locked_peer_workspace_admin(locked.target_ws_rows, [workspace_id])
    if locked.revocable_seat_pks:
        revoked_ws_ids = [
            row.workspace_id
            for row in locked.target_ws_rows
            if row.pk in locked.revocable_seat_pks
            and row.is_active
            and row.workspace_id in scope
        ]
        _refuse_locked_peer_workspace_admin(locked.target_ws_rows, revoked_ws_ids)


def _apply_org_level_change(
    *,
    organization: Organization,
    actor: User,
    actor_level: int,
    revoke_scope: set[UUID] | None,
    revocable_seat_pks: set[UUID] | None,
    target_seats_now: list[tuple[UUID, UUID]],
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
    # ``actor_level`` was read under the row locks by
    # ``_lock_and_reread_target``, ``revoke_scope`` from the actor's
    # workspace rows it read after them, ``revocable_seat_pks`` are the
    # target's rows it locked as ones the revoke may take, and
    # ``target_seats_now`` its read of the target's active rows outside the
    # named workspaces right after that lock.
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

    if old_level >= Level.OWNER and new_level < Level.OWNER:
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
            target_user_id=target_user_id,
            target_membership=target_membership,
            new_level=new_level,
            workspace_access=workspace_access,
            workspace_access_provided=workspace_access_provided,
            also_keep_ws_id=workspace_id if ws_level is not None else None,
            revoke_scope=revoke_scope,
            revocable_seat_pks=revocable_seat_pks,
            target_seats_now=target_seats_now,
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
        # On ``default``, the transaction's connection: the invites are read,
        # changed and saved back below, and a plain read could otherwise go
        # to the read replica, outside the transaction and behind the rows
        # locked above.
        pending_invites = OrganizationInvite.objects.using("default").filter(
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
            for invite in pending_invites:
                invite.level = new_level
                invite.workspace_access = _merge_invite_workspace_access(
                    existing=invite.workspace_access,
                    desired=desired,
                    revoke_scope=revoke_scope,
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


def lock_owner_accounts(organization: Organization, *also_user_ids) -> list:
    """Lock the legacy Owner accounts of ``organization`` together with the
    accounts in ``also_user_ids``, in one statement in id order, and return
    the legacy Owners' ids. Account rows are always locked before membership
    rows, so a caller takes this before ``_enforce_not_last_owner`` counts
    the membership rows."""
    locked_ids = list(
        User.objects.select_for_update(no_key=True)
        .filter(legacy_owner_accounts_q(organization) | Q(pk__in=also_user_ids))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    # Read again under the locks which of them are legacy Owners.
    return list(
        User.objects.filter(
            legacy_owner_accounts_q(organization), pk__in=locked_ids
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
    the rows are fetched under the lock instead.) The rows are taken FOR NO
    KEY UPDATE, the mode the role update already holds them in, so a seat
    insert's commit-time foreign key check does not wait on them; every
    write to an Owner row still conflicts, so the count holds until commit.
    Must run inside a transaction."""
    legacy_owner_ids = lock_owner_accounts(organization)
    owner_ids = list(
        OrganizationMembership.objects.select_for_update(no_key=True)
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
    revoke_scope: set[UUID] | None,
    target_seats_now: list[tuple[UUID, UUID]],
    changes: dict[str, Any],
    revocable_seat_pks: set[UUID] | None = None,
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

    # On ``default``, the transaction's connection, so the read of the rows
    # it revokes below is not sent to the read replica.
    revoke_qs = (
        WorkspaceMembership._base_manager.using("default")
        .filter(
            user_id=target_user_id,
            workspace__organization=organization,
            is_active=True,
        )
        .exclude(workspace_id__in=desired_ws_ids)
    )

    # The revoke is org-wide for org admins/owners, but an org member who is
    # only a workspace admin may revoke access *only within the workspaces they
    # administer* — never strip a user out of workspaces they don't manage.
    # ``revoke_scope`` is that scope, read after the row locks within the
    # workspaces the request can touch. ``revocable_seat_pks`` are the target
    # rows ``_lock_and_reread_target`` locked as ones the revoke may take: it
    # takes no other row, so every row it revokes, and peer-checks below, is
    # locked. ``target_seats_now`` is its read of the target's active rows
    # outside the named workspaces right after that lock (empty at org Admin
    # and above, where it is not used).
    if revoke_scope is not None:
        revoke_qs = revoke_qs.filter(workspace_id__in=revoke_scope)
        if revocable_seat_pks is not None:
            revoke_qs = revoke_qs.filter(pk__in=revocable_seat_pks)
        revoking = set(revoke_qs.values_list("workspace_id", flat=True))
        # Below org Admin, the revoke may not take a workspace where the
        # target is a Workspace Admin, nor the target's last active workspace
        # (as in the scoped members/remove). ``_recheck_workspace_scope``
        # already refused a peer among the locked rows the revoke takes,
        # before any write; the check below reads the same locked rows again
        # and is kept as a second guard.
        _refuse_peer_workspace_admin_rows(target_user_id, list(revoking))
        # What is kept is decided from this transaction's own writes and from
        # ``target_seats_now``, the target's active rows outside the named
        # workspaces as ``_lock_and_reread_target`` read them right after its
        # seat lock (seat read, then the actor's scope read, then the pick
        # check that refuses an unpicked row in scope with the retryable
        # 409). Only those rows are read again here, and only while they are
        # still on and not removed: a row turned on or added after that seat
        # read is not counted (as if this update had run first), and a row
        # turned off or removed since is not counted either (as if that
        # change had run first). The ws_level workspace is turned on after
        # this, so it counts as kept, and so does a named row, written on
        # above.
        writes_named = any(entry.get("workspace_id") for entry in workspace_access)
        kept = (
            writes_named
            or WorkspaceMembership._base_manager.using("default")
            .filter(
                pk__in=[pk for pk, _ in target_seats_now],
                is_active=True,
                deleted=False,
            )
            .exclude(workspace_id__in=revoking)
            .exists()
        )
        if revoking and also_keep_ws_id is None and not kept:
            raise MemberRoleUpdateError("CANNOT_REMOVE_LAST_WS")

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

    Read with ``no_workspace_objects``: the default manager narrows to the
    request's workspace, which would drop the other workspaces the actor
    administers. The actor's org membership is read in ``organization``, not
    in the request's organization.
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
