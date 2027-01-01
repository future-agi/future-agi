import logging
import re
from typing import Any
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import markdown_table, section
from ai_tools.registry import register_tool
from ai_tools.tools.users._pending_invites import may_replace_pending_invite
from tfc.ee_gating import FeatureUnavailable

logger = logging.getLogger(__name__)


class InviteUsersInput(PydanticBaseModel):
    emails: list[str] = Field(
        max_length=50,  # As on the Members page: each address may get a mail.
        description="List of email addresses to invite, at most 50 per call",
    )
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


def _locked_account_for_address(address, organization, *, inviter_id=None):
    """Resolve only an unambiguous account this organization may act on, under lock.

    Scoped to accounts homed in ``organization`` or holding an active
    membership here, and to active accounts with any other membership row here
    (removed, waiting on an invite or cancelled), which the accept link checks
    against the invite. It locks only the ``User`` row, so an account with no
    tie to this organization is never read or locked. When ``inviter_id`` is
    provided, lock the inviter account together with matching target accounts
    in one pk-ordered query so account locking always precedes
    OrganizationInvite and OrganizationMembership locks.
    """
    from django.db.models import Q

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from tfc.utils.error_codes import get_error_message

    active_members = OrganizationMembership.no_workspace_objects.filter(
        organization_id=organization.pk, is_active=True
    ).values("user_id")
    # The base manager also reads soft-deleted rows.
    ever_members = OrganizationMembership._base_manager.filter(
        organization_id=organization.pk
    ).values("user_id")
    in_org_q = (
        Q(organization_id=organization.pk)
        | Q(id__in=active_members)
        | Q(is_active=True, id__in=ever_members)
    ) & Q(email__iexact=address)
    matches = User.objects.filter(in_org_q)
    lock_q = in_org_q
    if inviter_id is not None:
        lock_q = in_org_q | Q(pk=inviter_id)
    locking = (
        User.objects.filter(lock_q)
        .select_for_update(of=("self",), no_key=True)
        .order_by("pk")
    )
    locked_rows = list(locking)
    candidates = [
        user for user in locked_rows if (user.email or "").lower() == address.lower()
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
    return candidates[0]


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


def _mail_offer_to_address(email, organization, inviter, level):
    """Mail the pending invite to an address with no account here.

    An address with no account anywhere first gets the one a Members page
    invite makes: inactive, waiting for the accept. The mail's link opens it,
    the only way in on an install whose sign-up is closed. Its inactive
    membership row goes with it, or its legacy organization_role, Owner by
    default, would be read as its level here (``get_membership_level``).

    An account in another organization is not locked or changed. One that was
    turned off gets no mail, and the caller's answer does not say so.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.services.invite_identity import InviteAddressRefused
    from accounts.utils import send_invite_email
    from tfc.constants.levels import Level

    if not User.objects.using("default").filter(email__iexact=email).exists():
        account = User(
            email=email,
            name=email.split("@")[0],
            invited_by=inviter,
            is_active=False,
            organization=organization,
        )
        account.set_unusable_password()
        account.save(force_insert=True, using="default")
        OrganizationMembership.all_objects.create(
            user=account,
            organization=organization,
            role=Level.to_org_string(level),
            level=level,
            invited_by=inviter,
            is_active=False,
        )
    try:
        send_invite_email(email, organization, inviter)
    except InviteAddressRefused:
        logger.info("invite_users: no mail sent, the account cannot be invited")


@register_tool
class InviteUsersTool(BaseTool):
    name = "invite_users"
    description = (
        "Invites users to the organization and adds them to specified workspaces, "
        "at most 50 addresses per call. "
        "Emails a pending invite to addresses that are not members of this "
        "organization, which the person accepts themselves, or updates workspace "
        "access for existing members. Requires admin permissions."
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
        from accounts.utils import persist_pending_org_invite, send_invite_email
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
            )
            if workspaces.count() != len(params.workspace_ids):
                return ToolResult.error(
                    "Some workspace IDs were not found or don't belong to this organization.",
                    error_code="NOT_FOUND",
                )
        else:
            workspaces = Workspace.objects.filter(
                id=context.workspace.id, organization=org, is_active=True, deleted=False
            )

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
                # written for the address before it, including the pending
                # invite written first, is kept.
                with transaction.atomic():
                    # Lock any matching account this organization may act on
                    # by pk first, then the pending invite, organization
                    # memberships and workspace seats, in that order.
                    # The role tool, the role service, Reactivate,
                    # Deactivate and the invite link's POST accept take the
                    # account row first too, so this tool and any of them
                    # meet on the account row, and neither holds the invite
                    # or a membership while waiting on the other.
                    # When no account with a tie here matches (unknown address,
                    # or an account of another organization with no membership
                    # row here), no foreign account row is locked or changed,
                    # and the answer is the same for both.
                    # A unique-key failure or a deadlock rolls back this
                    # attempt, the invite it wrote included, and the address
                    # is tried once more from the top (below). When the
                    # unique-key failure came from such a member create, that
                    # request has committed, so the lookup finds the account
                    # and takes it first. After a deadlock it may not have
                    # yet, and some conflicts last, so that retry can fail in
                    # turn; then the address is reported as conflicting.
                    # Re-check the inviter's account status inside the transaction.
                    if not User.objects.filter(pk=inviter.pk, is_active=True).exists():
                        raise _AddressRefused(
                            "You do not have permission to invite users. "
                            "Only Owner or Admin roles can invite."
                        )
                    found_user = _locked_account_for_address(
                        address, org, inviter_id=inviter.pk
                    )
                    # As on the Members page, a deactivated account gets no
                    # invite: it is refused under its account lock, before
                    # anything is written for the address.
                    if found_user is not None and found_user.is_deactivated:
                        raise _AddressRefused(
                            get_error_message("CANNOT_INVITE_ADDRESS")
                        )

                    # Then the pending invite. One is found whatever the case
                    # of its address, as invite lookups elsewhere match it, the
                    # account's own spelling first; one is written only when
                    # none is found, and filled in below; a refusal rolls it
                    # back. So the address never gets a second pending invite
                    # that differs in case only. As on the Members page, it is
                    # written at the account's address as stored, which the
                    # accept link takes as naming that account even when
                    # another account's address differs in case only, or
                    # lowercased when there is no account here.
                    invite_address = email if found_user is None else found_user.email
                    locked_invites = OrganizationInvite.objects.select_for_update()
                    pending_here = list(
                        locked_invites.filter(
                            organization=org,
                            target_email__iexact=email,
                            status=InviteStatus.PENDING,
                        )
                    )
                    held_invite = next(
                        (
                            offer
                            for offer in pending_here
                            if offer.target_email == invite_address
                        ),
                        pending_here[0] if pending_here else None,
                    )
                    held_created = False
                    if held_invite is None:
                        held_invite, held_created = locked_invites.get_or_create(
                            organization=org,
                            target_email=invite_address,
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
                    # Lock the inviter's (and any in-org target's) organization
                    # memberships in canonical pk order after the invite row so
                    # a concurrent demotion is always observed before any write.
                    from accounts.services.member_role_service import locked_org_level

                    lock_member_user_ids = (
                        [inviter.pk]
                        if found_user is None
                        else [inviter.pk, found_user.pk]
                    )
                    all_locked_memberships = list(
                        OrganizationMembership._base_manager.select_for_update()
                        .filter(
                            user_id__in=lock_member_user_ids,
                            organization=org,
                        )
                        .order_by("id")
                    )
                    inviter_level = locked_org_level(
                        inviter, org, all_locked_memberships
                    )
                    if inviter_level < Level.ADMIN or (
                        is_org_role
                        and not can_invite_at_level(inviter_level, org_level)
                    ):
                        raise _AddressRefused(
                            "You do not have permission to invite users at this role."
                        )

                    if pending_invite and not may_replace_pending_invite(
                        inviter, inviter_level, pending_invite
                    ):
                        raise _AddressRefused(
                            "Already invited, with an invite you can't "
                            "change here. Resend or change it on the "
                            "Members page."
                        )

                    # Nor is an invite that belongs to another account
                    # changed, whatever this address's account is: a member,
                    # removed, not yet activated or not known here. With an
                    # account here, the accept link's own rule decides. With
                    # none, an invite bound to an account must be bound to
                    # one that has this address.
                    if found_user is not None:
                        is_theirs = (
                            OrganizationInvite.pending_for(found_user)
                            .filter(pk=held_invite.pk)
                            .exists()
                        )
                    else:
                        is_theirs = (
                            held_invite.accepted_by_id is None
                            or User.objects.filter(
                                pk=held_invite.accepted_by_id, email__iexact=email
                            ).exists()
                        )
                    if not is_theirs:
                        raise _AddressRefused(
                            get_error_message("CANNOT_INVITE_ADDRESS")
                        )

                    target_user: Any = None
                    # The active account that must accept this invite itself.
                    awaiting_user: Any = None
                    seat_levels: dict[str, int] = {}
                    # The level the account holds here now; 0 for none.
                    current_level = 0
                    if found_user is not None:
                        # The account here, locked above before the invite.
                        target_user = found_user
                        status = "existing"

                        membership_rows = [
                            row
                            for row in all_locked_memberships
                            if row.user_id == target_user.pk
                        ]
                        seat_rows = list(
                            WorkspaceMembership._base_manager.select_for_update(
                                of=("self",)
                            )
                            .filter(user=target_user, workspace__organization=org)
                            .order_by("id")
                        )

                        live_rows = [
                            row
                            for row in membership_rows
                            if row.is_active and not row.deleted
                        ]
                        # With no live row, the inactive row Reactivate would
                        # read: the one not deleted, else the newest one marked
                        # as removed. It holds a removed member's last level,
                        # or the level a waiting account was offered. The
                        # invite written below makes it active on accept, so
                        # the inviter must pass Reactivate's own level rule,
                        # an invite pending or not: an Owner, or strictly
                        # above that level (an Admin does not bring back a
                        # removed Admin). Otherwise the address is refused,
                        # with nothing written. One allowed comes back at this
                        # invite's level, worked out below as for anyone with
                        # no active membership, not at their last level.
                        removed = max(
                            (
                                row
                                for row in membership_rows
                                if not live_rows
                                and not row.is_active
                                and (not row.deleted or row.removed_at is not None)
                            ),
                            key=lambda row: (not row.deleted, row.created_at),
                            default=None,
                        )
                        # The inviter may still rerun an unexpired invite of
                        # their own that already offers that level to a row
                        # not marked as removed, as for an Admin they invited.
                        # An expired one counts too for an account that was
                        # never activated: it has not accepted yet, so it was
                        # not removed. It offers no higher level than that
                        # invite does: the pending invite's own check below
                        # refuses a raise.
                        reruns_own_offer = (
                            removed is not None
                            and removed.removed_at is None
                            and (waiting or not target_user.is_active)
                            and pending_invite is not None
                            and pending_invite.invited_by_id == inviter.pk
                            and removed.level_or_legacy <= pending_invite.level
                        )
                        if (
                            removed is not None
                            and not reruns_own_offer
                            and inviter_level < Level.OWNER
                            and inviter_level <= removed.level_or_legacy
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
                        if not can_invite_at_level(inviter_level, invite_level):
                            raise _AddressRefused(
                                "This account's organization role is above what "
                                "you can grant. Change it on the Members page."
                            )

                        # An active account with rows here, none of them live,
                        # is not a member: it was removed, or has yet to accept
                        # an invite. It joins only by accepting this invite. An
                        # account with no rows here at all is a member through
                        # its legacy role, as access checks read it.
                        if target_user.is_active and membership_rows and not live_rows:
                            awaiting_user = target_user
                            status = "pending"
                            # The accept link takes an inactive row for one that
                            # waits on this invite when both name one inviter
                            # and the invite names the account. The row keeps
                            # its last level, which the rule above reads, and
                            # its update time.
                            if removed is not None:
                                OrganizationMembership._base_manager.filter(
                                    pk=removed.pk
                                ).update(invited_by=inviter)

                        seat_levels = {
                            str(seat.workspace_id): seat.level_or_legacy
                            for seat in seat_rows
                            if seat.is_active and not seat.deleted
                        }
                    else:
                        # No account this organization may act on: a pending
                        # invite, and its mail (_mail_offer_to_address below).
                        # The answer does not tell an unknown address from an
                        # account in another organization.
                        status = "pending"
                        invite_level = org_level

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
                    #
                    # Only an Owner raises the organization level it offers,
                    # whoever sent it and expired or not. Anyone else asking
                    # for a level above both that and the one the account holds
                    # now is refused, with nothing written. A workspace-only
                    # role names no organization level, so for an account with
                    # none the invite keeps the level it offers.
                    if pending_invite:
                        if is_org_role:
                            held_level = max(pending_invite.level, current_level)
                            if inviter_level < Level.OWNER and org_level > held_level:
                                raise _AddressRefused(
                                    "Already invited at a lower role. Only an "
                                    "Owner can raise a pending invite here."
                                )
                        elif not current_level:
                            invite_level = pending_invite.level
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

                    # The invite held above, at the address as it is stored,
                    # which persist_pending_org_invite matches exactly. It
                    # records this inviter as the one who sent it, also when
                    # it rewrites an invite someone else sent, so accept()
                    # writes the memberships as invited by this inviter.
                    from accounts.services.builder_plan_limit import (
                        enforce_new_builder_seats,
                        invite_grants_builder,
                    )

                    if invite_grants_builder(invite_level, workspace_access):
                        enforce_new_builder_seats(
                            org, [target_user.pk if target_user is not None else None]
                        )

                    invite = persist_pending_org_invite(
                        organization=org,
                        target_email=held_invite.target_email,
                        org_role=Level.to_org_string(invite_level),
                        workspace_role=workspace_role,
                        workspaces=workspaces,
                        invited_by=inviter,
                        workspace_access=workspace_access,
                        accepted_by=awaiting_user,
                    )
                    invite.refresh_expiration()
                    if awaiting_user is not None:
                        # The email's link asks the account to accept.
                        send_invite_email(
                            awaiting_user.email, org, inviter, offer=invite
                        )
                    elif target_user is not None:
                        if target_user.is_active:
                            # A member already: only the access changes.
                            invite.accept(target_user)
                        else:
                            # As a Members page resend does (its invite create
                            # does not refresh the expiry): a fresh expiry
                            # (above) and the invite email with the link.
                            # Accepting there adds the memberships. Sent to
                            # the address as stored, so to this account only.
                            send_invite_email(target_user.email, org, inviter)
                            status = "pending"
                    else:
                        _mail_offer_to_address(email, org, inviter, invite_level)

                    # What was written: the organization level and each
                    # workspace seat, merged and kept as above.
                    names = {
                        ws_id: display_name or name
                        for ws_id, name, display_name in Workspace.objects.filter(
                            id__in=[entry["workspace_id"] for entry in workspace_access]
                        ).values_list("id", "name", "display_name")
                    }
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

            except FeatureUnavailable as refusal:
                errors.append({"email": email, "error": str(refusal.detail)})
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
