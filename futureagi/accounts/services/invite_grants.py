"""Which levels an actor may offer on an organization invite.

One check for every path that creates, overwrites, resends or cancels an
``OrganizationInvite``, run before the path writes anything.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from accounts.models.organization import Organization
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.user import User
from accounts.services.member_role_service import _revocable_workspace_ids
from tfc.constants.levels import Level
from tfc.permissions.utils import can_invite_at_level, get_org_membership

INVITE_CREATE = "create"
INVITE_RESEND = "resend"
INVITE_OVERWRITE = "overwrite"
INVITE_CANCEL = "cancel"
INVITE_OPERATIONS = frozenset(
    {INVITE_CREATE, INVITE_RESEND, INVITE_OVERWRITE, INVITE_CANCEL}
)
# These act on an invite that already exists.
_ON_EXISTING_INVITE = frozenset({INVITE_RESEND, INVITE_OVERWRITE, INVITE_CANCEL})

# Below org Admin, an invite offers org Viewer only: InviteCreate sets that
# level for these callers, and Resend and Cancel act only on Viewer invites.
SUB_ADMIN_MAX_ORG_LEVEL = Level.VIEWER


class InviteGrantRefused(Exception):
    """The actor may not offer this invite, keep offering it, or cancel it.

    The message is the same whatever the reason; callers answer with it as a
    403.
    """

    message = "You cannot offer this invite at the requested levels."

    def __init__(self) -> None:
        super().__init__(self.message)


def invite_workspace_levels(invite: OrganizationInvite) -> dict[str, int]:
    """The invite's workspaces and levels, as ``check_pending_invite_grant``
    takes them. A missing level is Workspace Viewer, as on accept."""
    return {
        str(entry["workspace_id"]): entry.get("level", Level.WORKSPACE_VIEWER)
        for entry in invite.workspace_access or []
        if entry.get("workspace_id")
    }


def _as_level(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def reinvite_operation(
    existing_invite: OrganizationInvite | None,
    org_level: int,
    workspace_levels: Mapping[Any, int],
) -> str:
    """The operation a new invite for an address performs on its live pending
    invite (``existing_invite``, or None when there is none).

    - No live invite: ``INVITE_CREATE``.
    - The same org level, and no requested workspace that is new or at a
      higher level than on the live invite: ``INVITE_RESEND``, which
      refreshes it. A caller who may not overwrite the invite
      (``may_overwrite_invite``) keeps its workspaces and levels on a
      resend, so one that drops or lowers them changes nothing there.
    - A change of org level, or more workspace access: ``INVITE_OVERWRITE``.
    """
    if existing_invite is None:
        return INVITE_CREATE
    if org_level != existing_invite.level:
        return INVITE_OVERWRITE
    held = {
        ws_id: _as_level(level)
        for ws_id, level in invite_workspace_levels(existing_invite).items()
    }
    for ws_id, level in workspace_levels.items():
        requested = _as_level(level)
        current = held.get(str(ws_id))
        if requested is None or current is None or requested > current:
            return INVITE_OVERWRITE
    return INVITE_RESEND


def check_pending_invite_grant(
    actor: User,
    organization: Organization | None,
    *,
    operation: str,
    org_level: int,
    workspace_levels: Mapping[Any, int],
    existing_invite: OrganizationInvite | None = None,
) -> None:
    """Raise ``InviteGrantRefused`` unless ``actor`` may perform ``operation``
    on an invite here offering ``org_level`` with ``workspace_levels``
    (workspace id to level).

    ``operation`` is one of ``INVITE_CREATE``, ``INVITE_RESEND``,
    ``INVITE_OVERWRITE`` or ``INVITE_CANCEL``; anything else, or resend,
    overwrite or cancel without ``existing_invite``, raises ``ValueError``.
    ``existing_invite`` is the invite acted on, or None for a new one. For
    cancel, pass the invite's own level and workspaces. The check only
    refuses; it never lowers a level for the caller.

    An org Admin or Owner:
    - on resend at the invite's level, may be at or above that level, and
      must be able to offer it (an org Admin may resend an Admin invite);
    - on any other operation, a resend that changes the level included, must
      outrank the existing invite (an Owner outranks every level, anyone
      else only a lower one) and be able to offer ``org_level`` (an Admin up
      to Admin, an Owner up to Owner).

    Below org Admin, on every operation, the actor:
    - offers org Viewer at most, and on an existing invite exactly the level
      it already offers;
    - names only workspaces they administer, each below Workspace Admin, and
      on create, resend and overwrite at least one;
    - administers every workspace on an existing invite, each held there
      below Workspace Admin, and an invite with no workspace is not theirs;
    - does not act on an expired invite.
    """
    if operation not in INVITE_OPERATIONS:
        raise ValueError(f"Unknown invite operation: {operation!r}")
    if operation in _ON_EXISTING_INVITE and existing_invite is None:
        raise ValueError(f"Invite operation {operation!r} needs existing_invite")

    if organization is None:
        raise InviteGrantRefused()
    if (
        existing_invite is not None
        and existing_invite.organization_id != organization.id
    ):
        raise InviteGrantRefused()

    membership = get_org_membership(actor, organization=organization)
    if membership is None:
        raise InviteGrantRefused()
    actor_level = membership.level_or_legacy

    if actor_level >= Level.ADMIN:
        _check_org_admin(actor_level, operation, org_level, existing_invite)
        return

    if org_level > SUB_ADMIN_MAX_ORG_LEVEL or not can_invite_at_level(
        actor_level, org_level
    ):
        raise InviteGrantRefused()
    if operation != INVITE_CANCEL and not workspace_levels:
        raise InviteGrantRefused()

    # None here would mean org-wide authority, which this branch has already
    # ruled out: it counts as no workspace at all.
    managed_ids = _revocable_workspace_ids(organization, actor) or set()
    managed = {str(ws_id) for ws_id in managed_ids}
    _check_workspace_levels(workspace_levels.items(), managed)

    if existing_invite is None:
        return
    if existing_invite.level != org_level:
        raise InviteGrantRefused()
    if existing_invite.is_expired:
        raise InviteGrantRefused()
    entries = existing_invite.workspace_access or []
    if not entries:
        raise InviteGrantRefused()
    _check_workspace_levels(
        (
            (entry.get("workspace_id"), entry.get("level", Level.WORKSPACE_VIEWER))
            for entry in entries
        ),
        managed,
    )


def may_overwrite_invite(
    actor: User,
    organization: Organization | None,
    invite: OrganizationInvite,
    org_level: int,
    workspace_levels: Mapping[Any, int],
) -> bool:
    """Whether ``actor`` may overwrite ``invite`` with an invite offering
    ``org_level`` and ``workspace_levels`` (``check_pending_invite_grant``
    with ``INVITE_OVERWRITE``).

    A caller who may only resend the invite keeps the workspaces and levels
    it offers: a resend can neither drop nor lower them.
    """
    try:
        check_pending_invite_grant(
            actor,
            organization,
            operation=INVITE_OVERWRITE,
            org_level=org_level,
            workspace_levels=workspace_levels,
            existing_invite=invite,
        )
    except InviteGrantRefused:
        return False
    return True


def _check_org_admin(
    actor_level: int,
    operation: str,
    org_level: int,
    existing_invite: OrganizationInvite | None,
) -> None:
    """The rules for an org Admin or Owner."""
    if not can_invite_at_level(actor_level, org_level):
        raise InviteGrantRefused()
    if existing_invite is None:
        return
    invite_level = existing_invite.level
    if operation == INVITE_RESEND and org_level == invite_level:
        if actor_level < invite_level or not can_invite_at_level(
            actor_level, invite_level
        ):
            raise InviteGrantRefused()
        return
    if not _outranks(actor_level, invite_level):
        raise InviteGrantRefused()


def _outranks(actor_level: int, level: int) -> bool:
    """The rule ``CanManageTargetUser`` applies: an Owner outranks every
    level, anyone else only a level strictly below their own."""
    return actor_level >= Level.OWNER or actor_level > level


def _check_workspace_levels(
    entries: Iterable[tuple[Any, Any]], managed: set[str]
) -> None:
    for ws_id, ws_level in entries:
        if not ws_id or str(ws_id) not in managed:
            raise InviteGrantRefused()
        if not isinstance(ws_level, int) or ws_level >= Level.WORKSPACE_ADMIN:
            raise InviteGrantRefused()
