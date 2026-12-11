import logging
import re
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import markdown_table, section
from ai_tools.registry import register_tool
from ai_tools.tools.users._pending_invites import may_replace_pending_invite

logger = logging.getLogger(__name__)


class InviteUsersInput(PydanticBaseModel):
    emails: list[str] = Field(description="List of email addresses to invite")
    role: str = Field(
        default="workspace_member",
        description=(
            "Role to assign. Organization-level: Owner, Admin, Member, Viewer. "
            "Workspace-level: workspace_admin, workspace_member, workspace_viewer."
        ),
    )
    workspace_ids: list[UUID] | None = Field(
        default=None,
        description=(
            "List of workspace UUIDs to add users to. "
            "If not provided, users are added to the current workspace."
        ),
    )


class _AddressRefused(Exception):
    """One address is refused. Raised inside its transaction, so nothing
    written for that address is kept."""


class _InviterRefused(Exception):
    """The acting inviter failed a locked authorization re-check.

    Raised inside an address transaction so all writes for that address roll
    back and the tool immediately returns the refusal ``ToolResult``.
    """

    def __init__(self, result: ToolResult) -> None:
        super().__init__(result.content)
        self.result = result


_INVITER_LOCK_STATE: ContextVar[dict[str, Any] | None] = ContextVar(
    "_INVITER_LOCK_STATE", default=None
)


def _locked_actor_level(
    locked_actor: Any,
    actor_membership_rows: list[Any],
    organization: Any,
) -> int:
    """Compute the acting user's organization level from already-locked rows.

    Reads the locked ``User`` and ``OrganizationMembership`` rows directly so
    authorization checks inside the transaction reflect concurrent role
    changes, removals, or account deactivations without falling back to stale
    in-memory state or legacy roles for removed members.
    """
    from tfc.constants.levels import Level

    if locked_actor is None or not locked_actor.is_active:
        return 0
    active_rows = [
        row for row in actor_membership_rows if row.is_active and not row.deleted
    ]
    if active_rows:
        return max(int(row.level_or_legacy) for row in active_rows)
    if actor_membership_rows:
        return 0
    if locked_actor.organization_id and locked_actor.organization_id == organization.id:
        return int(
            Level.ORG_STRING_TO_LEVEL.get(
                locked_actor.organization_role or "", Level.VIEWER
            )
        )
    return 0


def _sort_workspace_access_by_seat_pk(
    workspace_access: list[dict[str, Any]],
    seat_rows: list[Any],
) -> list[dict[str, Any]]:
    """Order workspace access entries by existing seat PK, then workspace UUID.

    Existing ``WorkspaceMembership`` rows are written in ascending primary-key
    order, matching the ``ORDER BY id`` lock order shared with
    ``member_role_service``. Workspaces without a seat row yet follow in
    ascending workspace UUID order.
    """
    seat_pk_by_ws: dict[str, UUID] = {
        str(seat.workspace_id): seat.pk for seat in seat_rows
    }
    zero_uuid = UUID(int=0)

    def _sort_key(entry: dict[str, Any]) -> tuple[int, UUID, UUID]:
        ws_id = str(entry["workspace_id"])
        seat_pk = seat_pk_by_ws.get(ws_id)
        if seat_pk is not None:
            return (0, seat_pk, UUID(ws_id))
        return (1, zero_uuid, UUID(ws_id))

    return sorted(workspace_access, key=_sort_key)


# Reported after a second unique-key failure or deadlock for the address.
_CONFLICT_MESSAGE = (
    "This address could not be invited because it conflicts with an existing "
    "account or invite."
)

# The SQLSTATE Postgres fails a transaction with when it breaks a deadlock.
_DEADLOCK_SQLSTATE = "40P01"

# The SQLSTATE of a write that breaks a unique key (unique_violation).
_UNIQUE_VIOLATION_SQLSTATE = "23505"
_FAILED_MESSAGE = "This address could not be invited because of a database error."
_ACCOUNT_CHANGED_ERROR = "Account changed during the request; retry."


def _is_deadlock(error):
    """Whether a database error is Postgres failing the transaction on a
    deadlock. Django wraps the driver's error as ``__cause__``; the SQLSTATE
    is read from it, or from the error itself, as ``sqlstate`` (psycopg 3)
    or ``pgcode`` (psycopg2). An error with neither is not a deadlock."""
    for source in (getattr(error, "__cause__", None), error):
        code = getattr(source, "sqlstate", None) or getattr(source, "pgcode", None)
        if code == _DEADLOCK_SQLSTATE:
            return True
    return False


def _is_unique_violation(error):
    """Whether a database error is a write breaking a unique key, its
    SQLSTATE read as ``_is_deadlock`` reads it. An error with no SQLSTATE,
    or another one (a foreign key or a NOT NULL column, say), is not."""
    for source in (getattr(error, "__cause__", None), error):
        code = getattr(source, "sqlstate", None) or getattr(source, "pgcode", None)
        if code == _UNIQUE_VIOLATION_SQLSTATE:
            return True
    return False


def _sqlstate(error):
    """The SQLSTATE of a database error, read as ``_is_deadlock`` reads it,
    or None when it carries none. Logged in place of the error's text,
    which can hold the address."""
    for source in (getattr(error, "__cause__", None), error):
        code = getattr(source, "sqlstate", None) or getattr(source, "pgcode", None)
        if code:
            return code
    return None


def _locked_account_for_address(address, organization):
    """Resolve only an unambiguous account in this organization, under lock."""
    from django.db.models import Q

    from accounts.models.user import User
    from ai_tools.tools.users._membership import org_member_user_ids
    from tfc.utils.error_codes import get_error_message

    inviter_state = _INVITER_LOCK_STATE.get()
    inviter_id = inviter_state["inviter_id"] if inviter_state is not None else None

    matches = User.objects.filter(email__iexact=address)
    if inviter_id is not None:
        locking = (
            User.objects.filter(Q(email__iexact=address) | Q(pk=inviter_id))
            .select_for_update(no_key=True)
            .order_by("pk")
        )
    else:
        locking = matches.select_for_update(no_key=True).order_by("pk")
    locked_users = list(locking)
    if inviter_state is not None:
        locked_inviter = next(
            (user for user in locked_users if user.pk == inviter_id),
            None,
        )
        inviter_state["locked_inviter"] = locked_inviter
        inviter_state["inviter_checked"] = True
        if locked_inviter is None or not locked_inviter.is_active:
            raise _InviterRefused(
                ToolResult.error(
                    "You do not have permission to invite users. "
                    "Only Owner or Admin roles can invite.",
                    error_code="PERMISSION_DENIED",
                )
            )
    folded_address = address.casefold()
    candidates = [
        user
        for user in locked_users
        if (user.email or "").casefold() == folded_address
    ]
    # Row locks do not cover a new spelling committed during the locking
    # query, so read the matches again from the database that took the locks.
    locked_ids = {user.pk for user in candidates}
    current_ids = set(matches.using(locking.db).values_list("pk", flat=True))
    if len(locked_ids | current_ids) > 1:
        logger.info(
            "invite_users: ambiguous address (user_ids=%s)", locked_ids | current_ids
        )
        raise _AddressRefused(get_error_message("CANNOT_INVITE_ADDRESS"))
    if current_ids != locked_ids:
        raise _AddressRefused(_ACCOUNT_CHANGED_ERROR)
    if not candidates:
        return None
    account = candidates[0]
    # An account homed elsewhere is still a member here when it holds an active
    # membership of this organization; one with none is refused.
    if account.organization_id != organization.pk and not (
        org_member_user_ids(organization).filter(id=account.pk).exists()
    ):
        logger.info("invite_users: account not homed here (user_id=%s)", account.pk)
        raise _AddressRefused(get_error_message("CANNOT_INVITE_ADDRESS"))
    return account


def _entries_in_live_workspaces(entries, organization):
    """The workspace entries of a pending invite that name an active, not
    deleted workspace of this organization, the filter a requested workspace
    passes. Others (a workspace deleted, turned off or of another
    organization since, or an id that is not one) are left out."""
    from accounts.models.workspace import Workspace

    parsed = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        try:
            ws_id = str(UUID(str(entry.get("workspace_id"))))
        except ValueError:
            continue
        parsed.append({**entry, "workspace_id": ws_id})
    if not parsed:
        return []
    live = {
        str(ws_id)
        for ws_id in Workspace.objects.filter(
            id__in=[entry["workspace_id"] for entry in parsed],
            organization=organization,
            is_active=True,
            deleted=False,
        ).values_list("id", flat=True)
    }
    return [entry for entry in parsed if entry["workspace_id"] in live]


def _merged_workspace_access(pending_access, requested_access):
    """The pending invite's workspace seats plus the requested ones, at the
    higher of the two levels where both name a workspace."""
    from tfc.constants.levels import Level

    merged: dict[str, int] = {}
    for entry in list(pending_access or []) + list(requested_access):
        ws_id = str(entry.get("workspace_id"))
        level = entry.get("level", Level.WORKSPACE_VIEWER)
        merged[ws_id] = max(merged.get(ws_id, level), level)
    return [{"workspace_id": ws_id, "level": level} for ws_id, level in merged.items()]


def _seat_level(level):
    """The level a workspace seat is written at for ``level``: that of the
    workspace role the level reads as (``Level.to_ws_role``), from
    ``workspace_role_and_level``. accept() writes the seat's role from its
    level the same way, so the two match, and a seat never holds an
    organization level, such as the Owner level an older seat with an Owner
    role and no level reads as."""
    from accounts.services.workspace_membership import workspace_role_and_level
    from tfc.constants.levels import Level

    return workspace_role_and_level(Level.to_ws_role(level))[1]


@register_tool
class InviteUsersTool(BaseTool):
    name = "invite_users"
    description = (
        "Invites users to the organization and adds them to specified workspaces. "
        "Creates new user accounts for emails that don't exist yet, or adds existing "
        "users to the specified workspaces. Requires admin permissions."
    )
    category = "users"
    input_model = InviteUsersInput

    def execute(self, params: InviteUsersInput, context: ToolContext) -> ToolResult:
        from django.db import IntegrityError, OperationalError, transaction

        from accounts.models.organization_invite import (
            InviteStatus,
            OrganizationInvite,
        )
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import (
            OrganizationRoles,
            Workspace,
            WorkspaceMembership,
        )
        from accounts.services.organization_access import (
            is_organization_admin,
            membership_level,
        )
        from accounts.services.workspace_membership import (
            UnknownWorkspaceRole,
            workspace_role_and_level,
        )
        from accounts.utils import (
            generate_password,
            persist_pending_org_invite,
            send_invite_email,
        )
        from ai_tools.tools.users._membership import refuse_support_session
        from tfc.constants.levels import Level
        from tfc.permissions.utils import can_invite_at_level
        from tfc.utils.error_codes import get_error_message

        refused = refuse_support_session(context)
        if refused is not None:
            return refused

        org = context.organization
        inviter = context.user

        if not is_organization_admin(inviter, org):
            return ToolResult.error(
                "You do not have permission to invite users. "
                "Only Owner or Admin roles can invite.",
                error_code="PERMISSION_DENIED",
            )

        # Validate emails
        email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
        invalid_emails = [e for e in params.emails if not re.match(email_pattern, e)]
        if invalid_emails:
            return ToolResult.error(
                f"Invalid email format: {', '.join(invalid_emails)}",
                error_code="VALIDATION_ERROR",
            )

        # Determine target workspaces
        if params.workspace_ids:
            workspaces = Workspace.objects.filter(
                id__in=params.workspace_ids,
                organization=org,
                is_active=True,
                deleted=False,
            ).order_by("id")
            if workspaces.count() != len(params.workspace_ids):
                return ToolResult.error(
                    "Some workspace IDs were not found or don't belong to this organization.",
                    error_code="NOT_FOUND",
                )
        else:
            workspaces = Workspace.objects.filter(
                id=context.workspace.id, organization=org, is_active=True, deleted=False
            ).order_by("id")

        if not workspaces.exists():
            return ToolResult.error(
                "No valid workspaces found for invitation.",
                error_code="VALIDATION_ERROR",
            )

        # Determine workspace role
        organization_level_roles = [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
            OrganizationRoles.MEMBER,
            OrganizationRoles.MEMBER_VIEW_ONLY,
        ]

        inviter_level = membership_level(inviter, org)
        role = params.role
        # A seat holds the workspace role and its level together, so the
        # level read by access checks always matches the role shown. An
        # organization role is held as the workspace role it maps to (Owner
        # and Admin as workspace_admin, Member as workspace_member, Viewer as
        # workspace_viewer), at that role's level. An unknown role is refused
        # here, before any account, invite or membership is written.
        try:
            workspace_role, workspace_level = workspace_role_and_level(role)
        except UnknownWorkspaceRole as error:
            return ToolResult.error(str(error), error_code="VALIDATION_ERROR")
        is_org_role = role in [r.value for r in organization_level_roles]
        if is_org_role:
            org_level = Level.STRING_TO_LEVEL[role]
            # An invite grants at most the inviter's own organization level.
            if not can_invite_at_level(inviter_level, org_level):
                return ToolResult.error(
                    "You can't invite someone with a role above your own.",
                    error_code="PERMISSION_DENIED",
                )
        else:
            # The organization level used when the account has none yet.
            org_level = Level.MEMBER

        results = []
        errors = []

        # Each address, with whether it may still be tried once more after a
        # unique-key failure or a deadlock (see the handler below). A retry
        # goes back to the front, so results keep the order of the request.
        queue = [(address.strip(), True) for address in params.emails]
        while queue:
            address, may_retry = queue.pop(0)
            email = address.lower()
            try:
                # Every refusal below raises inside this block, so nothing
                # written for the address before it, an account or the
                # pending invite written first included, is kept.
                with transaction.atomic():
                    # Lock all matching accounts by pk before resolving the
                    # address. Then lock the pending invite, organization
                    # memberships and workspace seats, in that order.
                    # The role tool, the role service, Reactivate,
                    # Deactivate and the invite link's POST accept take the
                    # account row first too, so this tool and any of them
                    # meet on the account row, and neither holds the invite
                    # or a membership while waiting on the other. A Members
                    # page invite takes no account lock and takes the
                    # invite, then the membership, the order used here.
                    # When the address has no account yet, the pending
                    # invite is locked, or written, first, then the account
                    # made for it, its membership rows and its seats. That
                    # can still meet a Members page member create for the
                    # same address, which inserts the account and then the
                    # invite in one transaction. Once that one commits, the
                    # account insert here fails on the unique email; if it
                    # has not, the two can wait on each other's unique keys
                    # until the database fails one of them on a deadlock.
                    # A unique-key failure or a deadlock rolls back this
                    # attempt, the invite it wrote included, and the address
                    # is tried once more from the top (below). When the
                    # unique-key failure came from such a member create, that
                    # request has committed, so the lookup finds the account
                    # and takes it first. After a deadlock it may not have
                    # yet, and some conflicts last, so that retry can fail in
                    # turn; then the address is reported as conflicting.
                    inviter_lock_state: dict[str, Any] = {
                        "inviter_id": inviter.pk,
                        "locked_inviter": None,
                        "inviter_checked": False,
                    }
                    lock_token = _INVITER_LOCK_STATE.set(inviter_lock_state)
                    try:
                        found_user = _locked_account_for_address(address, org)
                    finally:
                        _INVITER_LOCK_STATE.reset(lock_token)

                    # Then the pending invite. One is found whatever the case
                    # of its address, as invite lookups elsewhere match it;
                    # one is written, at the lowercased address the Members
                    # page writes, only when none is found, and filled in
                    # below; a refusal rolls it back. So the address never
                    # gets a second pending invite that differs in case only.
                    locked_invites = OrganizationInvite.objects.select_for_update()
                    held_invite = locked_invites.filter(
                        organization=org,
                        target_email__iexact=email,
                        status=InviteStatus.PENDING,
                    ).first()
                    held_created = False
                    if held_invite is None:
                        held_invite, held_created = locked_invites.get_or_create(
                            organization=org,
                            target_email=email,
                            status=InviteStatus.PENDING,
                            defaults={
                                "level": org_level,
                                "workspace_access": [],
                                "invited_by": inviter,
                            },
                        )
                    # Only an invite pending before this run is weighed and
                    # merged below; the one written here holds nothing yet.
                    pending_invite = None if held_created else held_invite
                    # Read now, before this run refreshes its expiry: whether
                    # an invite pending before this run can still be
                    # accepted, by the check accept() makes. An inactive
                    # membership row is waiting for that accept only then.
                    waiting = pending_invite is not None and not (
                        pending_invite.is_expired
                    )
                    # An invite already pending, expired or not, for an
                    # account activated or not, or for an address whose
                    # account is gone, may hold
                    # a higher level or other workspaces. It is changed only
                    # when the inviter could have sent it, and then keeps
                    # its higher level and every seat it offers. This is
                    # decided before an account is made for the address.
                    # This is the one gate before any write to that invite:
                    # the merge, the expiry refresh and the accept below
                    # all act on it only past here.
                    if pending_invite and not may_replace_pending_invite(
                        inviter, inviter_level, pending_invite
                    ):
                        raise _AddressRefused(
                            "Already invited, with an invite you can't "
                            "change here. Resend or change it on the "
                            "Members page."
                        )

                    if found_user is not None:
                        # The account here, locked above before the invite.
                        target_user = found_user
                        status = "existing"
                    else:
                        password = generate_password()
                        created_user = User.objects.create_user(
                            email=email,
                            password=password,
                            name=email.split("@")[0],
                            organization=org,
                            organization_role=(
                                role
                                if role in [r.value for r in organization_level_roles]
                                else OrganizationRoles.MEMBER
                            ),
                            invited_by=inviter,
                        )
                        # Locked as an existing account is, here after the
                        # pending invite; no other transaction sees the new
                        # row before this one ends.
                        target_user = User.objects.select_for_update(no_key=True).get(
                            pk=created_user.pk
                        )
                        status = "created"

                    # After the account and the pending invite, the inviter's
                    # and target's membership rows here (in one PK-ordered
                    # statement) and then the target's workspace seats here
                    # (in PK order) are read locked, so a role change, removal
                    # or seat change running at the same time waits, or is
                    # seen, before authorization and levels are worked out
                    # from them.
                    locked_memberships = list(
                        OrganizationMembership._base_manager.select_for_update()
                        .filter(
                            user_id__in={inviter.pk, target_user.pk},
                            organization=org,
                        )
                        .order_by("id")
                    )
                    inviter_membership_rows = [
                        row for row in locked_memberships if row.user_id == inviter.pk
                    ]
                    membership_rows = [
                        row
                        for row in locked_memberships
                        if row.user_id == target_user.pk
                    ]
                    locked_inviter = (
                        inviter_lock_state["locked_inviter"]
                        if inviter_lock_state["inviter_checked"]
                        else User.objects.filter(pk=inviter.pk).first()
                    )
                    current_inviter_level = _locked_actor_level(
                        locked_inviter, inviter_membership_rows, org
                    )
                    if current_inviter_level < Level.ADMIN:
                        raise _InviterRefused(
                            ToolResult.error(
                                "You do not have permission to invite users. "
                                "Only Owner or Admin roles can invite.",
                                error_code="PERMISSION_DENIED",
                            )
                        )
                    if is_org_role and not can_invite_at_level(
                        current_inviter_level, org_level
                    ):
                        raise _InviterRefused(
                            ToolResult.error(
                                "You can't invite someone with a role above your own.",
                                error_code="PERMISSION_DENIED",
                            )
                        )
                    if pending_invite and not may_replace_pending_invite(
                        inviter, current_inviter_level, pending_invite
                    ):
                        raise _AddressRefused(
                            "Already invited, with an invite you can't "
                            "change here. Resend or change it on the "
                            "Members page."
                        )
                    seat_rows = list(
                        WorkspaceMembership._base_manager.select_for_update(
                            of=("self",)
                        )
                        .filter(user=target_user, workspace__organization=org)
                        .order_by("id")
                    )

                    if target_user.is_deactivated:
                        # As on the Members page, a deactivated account comes
                        # back only through Reactivate.
                        raise _AddressRefused(
                            get_error_message("CANNOT_INVITE_ADDRESS")
                        )

                    # An inactive, not deleted membership row here is either
                    # waiting or removed. It is waiting when an invite for
                    # the address was pending before this run and has not
                    # expired (read above): the row is the one that invite's
                    # accept makes active, and that invite was weighed above
                    # as one the inviter may change. Any other such row is a
                    # member removed from this organization, at their last
                    # level, whether the account is active or not yet
                    # activated. The invite written below would make it
                    # active, on accept here or through the link, so the
                    # inviter must pass Reactivate's own level rule: an
                    # Owner, or strictly above that last level (an Admin
                    # does not bring back a removed Admin). Otherwise the
                    # address is refused, with nothing written. One
                    # allowed comes back at this invite's level, worked out
                    # below as for anyone with no active membership, not at
                    # their last level.
                    removed = next(
                        (
                            row
                            for row in membership_rows
                            if not row.is_active and not row.deleted
                        ),
                        None,
                    )
                    if (
                        removed is not None
                        and not waiting
                        and current_inviter_level < Level.OWNER
                        and current_inviter_level <= removed.level_or_legacy
                    ):
                        raise _AddressRefused(
                            "This account was removed from the organization "
                            "at a role at or above your own. Someone above "
                            "that role can bring it back with Reactivate on "
                            "the Members page."
                        )

                    # As for a Members page invite, accept() writes the
                    # organization and workspace memberships. This invite
                    # never lowers the account's current organization
                    # level, read as access checks read it: the active
                    # membership, or the legacy organization_role of an
                    # account with no membership rows in this organization.
                    # An organization role can raise that level, up to the
                    # inviter's own level (checked above); a workspace-only
                    # role keeps it, or gives Member when there is none.
                    current_level = membership_level(target_user, org)
                    if is_org_role:
                        invite_level = max(org_level, current_level)
                    else:
                        invite_level = current_level or org_level

                    # Accepting writes the membership at that level, invited
                    # by this inviter. So the level, kept from an active
                    # membership or a legacy role, must be one the inviter
                    # could grant, as for a requested role; an Admin does
                    # not write an invite for an Owner. That address is
                    # refused, with nothing written.
                    if not can_invite_at_level(current_inviter_level, invite_level):
                        raise _AddressRefused(
                            "This account's organization role is above what "
                            "you can grant. Change it on the Members page."
                        )

                    # Each requested workspace at the requested role's level,
                    # the one workspace_role_and_level gave with its role.
                    workspace_access: list[dict[str, Any]] = [
                        {"workspace_id": str(workspace.id), "level": workspace_level}
                        for workspace in workspaces
                    ]

                    # The pending invite, which the inviter may change
                    # (checked above), keeps its higher level and its seats
                    # in workspaces a request could name: active, not
                    # deleted, of this organization.
                    if pending_invite:
                        invite_level = max(invite_level, pending_invite.level)
                        workspace_access = _merged_workspace_access(
                            _entries_in_live_workspaces(
                                pending_invite.workspace_access, org
                            ),
                            workspace_access,
                        )

                    # Nor does it lower a workspace seat the account holds,
                    # in any workspace the invite names, the requested ones
                    # and those of a pending invite merged in: each gets the
                    # higher of the invite's level and the current active
                    # seat's. This rule is the tool's own, applied here, not
                    # in accept(), which writes the invite's levels as given
                    # for every other caller. Each level is then the one its
                    # workspace role holds (_seat_level), so every seat
                    # accept() writes or brings back holds a role and level
                    # that match.
                    seat_levels = {
                        str(seat.workspace_id): seat.level_or_legacy
                        for seat in seat_rows
                        if seat.is_active and not seat.deleted
                    }
                    workspace_access = [
                        {
                            "workspace_id": entry["workspace_id"],
                            "level": _seat_level(
                                max(
                                    entry["level"],
                                    seat_levels.get(entry["workspace_id"]) or 0,
                                )
                            ),
                        }
                        for entry in workspace_access
                    ]
                    # Write existing workspace seats in ascending PK order
                    # (matching the ORDER BY id lock order above and in
                    # member_role_service), followed by new workspaces in
                    # deterministic UUID order.
                    workspace_access = _sort_workspace_access_by_seat_pk(
                        workspace_access, seat_rows
                    )

                    # The invite held above, at the address as it is stored,
                    # which persist_pending_org_invite matches exactly. It
                    # records this inviter as the one who sent it, also when
                    # it rewrites an invite someone else sent, so accept()
                    # writes the memberships as invited by this inviter.
                    invite = persist_pending_org_invite(
                        organization=org,
                        target_email=held_invite.target_email,
                        org_role=Level.to_org_string(invite_level),
                        workspace_role=workspace_role,
                        workspaces=workspaces,
                        invited_by=inviter,
                        workspace_access=workspace_access,
                    )
                    invite.refresh_expiration()
                    if target_user.is_active:
                        invite.accept(target_user)
                    else:
                        # As a Members page resend does (its invite create
                        # does not refresh the expiry): a fresh expiry
                        # (above) and the invite email with the link.
                        # Accepting there adds the memberships.
                        send_invite_email(email, org, inviter)
                        status = "pending"

                    # What was written: the organization level and each
                    # workspace seat, merged and kept as above.
                    names = dict(
                        Workspace.objects.filter(
                            id__in=[entry["workspace_id"] for entry in workspace_access]
                        ).values_list("id", "name")
                    )
                    written = [
                        {
                            "workspace": names.get(
                                UUID(entry["workspace_id"]), entry["workspace_id"]
                            ),
                            "role": Level.to_ws_role(entry["level"]),
                        }
                        for entry in workspace_access
                    ]

                    row = {
                        "email": email,
                        "status": status,
                        "role": workspace_role,
                        "organization_role": Level.to_org_string(invite_level),
                        "workspaces": [seat["workspace"] for seat in written],
                        "workspace_roles": written,
                    }

                # Recorded only once the address's atomic block has ended
                # without an error, so an attempt that fails as the block
                # ends, and is retried, leaves no row of its own.
                results.append(row)

            except _InviterRefused as refusal:
                return refusal.result
            except _AddressRefused as refusal:
                errors.append({"email": email, "error": str(refusal)})
            except (IntegrityError, OperationalError) as failure:
                # Retried only for a unique key (SQLSTATE 23505) taken by
                # another write for this address since it was read, such as
                # a Members page member create making the account, or the
                # database failing this attempt on a deadlock (40P01) with
                # such a write. The atomic block above has already rolled
                # this attempt back, so it holds no row of the address now.
                # The address is tried once more from the top, account
                # lookup first, and not with a lock added here after the
                # invite's. A second failure is reported without the
                # database's text, and logged with the error's class and
                # SQLSTATE only, as that text can hold the address. Any
                # other IntegrityError (a foreign key or a NOT NULL column
                # broken, say) is not retried; its text can hold the row
                # being written, so it is reported with a neutral message
                # and logged the same way. Any other OperationalError is
                # not retried and is reported with its own text.
                if isinstance(failure, IntegrityError):
                    retryable = _is_unique_violation(failure)
                else:
                    retryable = _is_deadlock(failure)
                if not retryable and isinstance(failure, IntegrityError):
                    logger.warning(
                        "invite_users: an address failed on a database "
                        "constraint (%s, SQLSTATE %s)",
                        type(failure).__name__,
                        _sqlstate(failure),
                    )
                    errors.append({"email": email, "error": _FAILED_MESSAGE})
                elif not retryable:
                    errors.append({"email": email, "error": str(failure)})
                elif may_retry:
                    queue.insert(0, (address, False))
                else:
                    logger.warning(
                        "invite_users: an address failed again on its retry "
                        "(%s, SQLSTATE %s)",
                        type(failure).__name__,
                        _sqlstate(failure),
                    )
                    errors.append({"email": email, "error": _CONFLICT_MESSAGE})
            except Exception as e:
                errors.append({"email": email, "error": str(e)})

        # Build response
        rows = []
        for r in results:
            rows.append(
                [
                    r["email"],
                    r["status"],
                    r["organization_role"],
                    ", ".join(
                        f"{seat['workspace']} ({seat['role']})"
                        for seat in r["workspace_roles"]
                    ),
                ]
            )

        table = markdown_table(
            ["Email", "Status", "Organization role", "Workspaces"], rows
        )
        content = section(
            f"Invite Results ({len(results)} succeeded, {len(errors)} failed)", table
        )

        if errors:
            error_rows = [[e["email"], e["error"]] for e in errors]
            error_table = markdown_table(["Email", "Error"], error_rows)
            content += "\n\n" + section("Errors", error_table)

        return ToolResult(
            content=content,
            data={"results": results, "errors": errors},
        )
