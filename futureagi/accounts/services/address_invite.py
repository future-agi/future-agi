"""Invites sent by callers below organization Admin to addresses that are not
active members of the organization.

The request takes one path for every such address, whoever holds it: no
account, an account active, never activated or deactivated in another
organization, or a former member of this one. The grant is checked against
the live pending invite (``check_pending_invite_grant``); then one pending
``OrganizationInvite`` is written and, when this call created or changed it,
one background task is queued. The answer is the same either way. It creates
no account, no membership and no legacy ``User.organization`` link, hashes no
password, mints no token and sends no email.

The background task decides what the address is sent. Memberships are written
only by ``OrganizationInvite.accept``, at the invite's level, so a former
member comes back at the level of the new invite, never their old one.

A batch is normalised and de-duplicated, then classified with one query of
the same shape (``classify_addresses``). Before anything is written, every
address and workspace goes through ``check_workspace_grant``; an active member
then gets its workspaces through ``grant_member_workspace``.
"""

import re
from typing import NamedTuple

import structlog
from django.db import IntegrityError, transaction
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.user import User
from accounts.services.invite_grants import (
    INVITE_CREATE,
    INVITE_OVERWRITE,
    InviteGrantRefused,
    check_pending_invite_grant,
)
from accounts.utils import (
    INVITED_TO_ORGANIZATION_KEY,
    accept_link_may_be_emailed,
    build_invite_accept_link,
    created_for_invite,
    generate_password,
    live_pending_invite,
    make_invite_accept_token,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles, RoleMapping
from tfc.middleware.workspace_context import (
    get_current_organization,
    set_workspace_context,
)
from tfc.settings import settings
from tfc.settings.settings import ssl
from tfc.utils.email import email_helper

logger = structlog.get_logger(__name__)

DELIVERY_ACTIVITY = "deliver_address_invite_activity"

# The organization level a caller below Admin invites at.
INVITE_LEVEL = Level.VIEWER

# The highest workspace level a caller below Admin may grant: strictly below
# Workspace Admin.
WORKSPACE_LEVEL_CAP = Level.WORKSPACE_MEMBER

_ORGANIZATION_LEVEL_ROLES = (
    OrganizationRoles.OWNER,
    OrganizationRoles.ADMIN,
    OrganizationRoles.MEMBER,
    OrganizationRoles.MEMBER_VIEW_ONLY,
)


def normalise_email(email):
    """The address as invites store it: no surrounding spaces, lower case (the
    same rule as the database's ``Lower`` the lookups use)."""
    return (email or "").strip().lower()


def unique_addresses(raw_emails):
    """The batch's addresses, normalised, blanks dropped, each once, in order."""
    return list(dict.fromkeys(e for e in map(normalise_email, raw_emails) if e))


def display_name_for(email):
    """The name shown for an invited address, built from the address alone."""
    username = email.split("@")[0]
    name = re.sub(r"[0-9._-]+", " ", username)
    return " ".join(word.capitalize() for word in name.split())


def workspace_level_for_role(role):
    """The workspace level a requested role grants, or None for an unknown role.

    An organization-level role maps to its default workspace role: the invite
    itself is always at the Viewer organization level. A level at or above
    Workspace Admin is refused by ``check_workspace_grant``, not lowered.
    """
    try:
        if role in _ORGANIZATION_LEVEL_ROLES:
            role = RoleMapping.get_workspace_role(role)
        return Level.from_string(Level.normalize_ws_role(role))
    except (TypeError, ValueError):
        return None


# Role strings whose level (``level_or_legacy``) is Admin / Workspace Admin or
# higher, for rows that have no integer level yet.
_ADMIN_ROLE_STRINGS = tuple(
    role for role, level in Level.STRING_TO_LEVEL.items() if level >= Level.ADMIN
)


class Target(NamedTuple):
    """An address in a batch, as a caller below organization Admin sees it."""

    account: User | None
    # An active account with a level here (``User.get_membership_level``).
    is_member: bool
    # A member who is an organization Admin or Owner here, or Workspace Admin
    # or higher in one of the request's workspaces.
    protected: bool


def classify_addresses(emails, organization, workspace_ids=()):
    """``{email: Target}`` for a batch of normalised addresses.

    One query of the same shape for the whole batch, whatever the addresses
    belong to: the accounts and their rows here are read together, and the
    rest is decided in Python. Membership follows ``User.get_membership_level``:
    an active row here, or a legacy account of this organization with no rows
    here at all. The legacy ``User.organization`` field alone never makes an
    account a member.
    """
    from django.db.models import Exists, OuterRef, Q, Value
    from django.db.models.functions import Lower

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    at_least_admin = Q(level__gte=Level.ADMIN) | Q(
        level__isnull=True, role__in=_ADMIN_ROLE_STRINGS
    )
    rows = OrganizationMembership._base_manager.filter(
        user=OuterRef("pk"), organization=organization
    )
    live = rows.filter(is_active=True, deleted=False)
    workspace_ids = [str(ws_id) for ws_id in workspace_ids]
    workspace_admin: Exists | Value
    if workspace_ids:
        workspace_admin = Exists(
            WorkspaceMembership._base_manager.filter(
                at_least_admin,
                user=OuterRef("pk"),
                workspace_id__in=workspace_ids,
                is_active=True,
                deleted=False,
            )
        )
    else:
        workspace_admin = Value(False)
    accounts = User.objects.annotate(
        email_key=Lower("email"),
        has_live_row=Exists(live),
        has_any_row=Exists(rows),
        live_admin_row=Exists(live.filter(at_least_admin)),
        workspace_admin=workspace_admin,
    ).filter(email_key__in=list(emails))
    by_email = {account.email_key: account for account in accounts}
    return {email: _target(by_email.get(email), organization) for email in emails}


def _target(account, organization):
    if account is None or not account.is_active:
        return Target(account, False, False)
    if account.has_live_row:
        org_admin = account.live_admin_row
    elif account.organization_id == organization.id and not account.has_any_row:
        legacy_level = Level.STRING_TO_LEVEL.get(
            account.organization_role, Level.VIEWER
        )
        org_admin = legacy_level >= Level.ADMIN
    else:
        return Target(account, False, False)
    return Target(account, True, bool(org_admin or account.workspace_admin))


def invite_created_account(email):
    """The inactive account created for an invite at this address, or None.

    Such an account has no home organization, so lookups by the legacy
    ``User.organization`` field miss it. Paths that would create an account
    for the address attach this one instead of creating a duplicate. A
    deactivated account (inactive after having been active) is never one: it
    comes back only through Reactivate.
    """
    account = User.objects.filter(email__iexact=email).first()
    if account is None or account.is_active or not created_for_invite(account):
        return None
    if account.is_deactivated:
        return None
    return account


class WorkspaceGrantRefused(Exception):
    """A caller below organization Admin asked for a workspace grant it may not
    make. Answered with 403 and ``GRANT_REFUSED_ERROR`` every time."""


GRANT_REFUSED_ERROR = "WS_ROLE_ASSIGN_FORBIDDEN"


def check_workspace_grant(*, target, requested_level):
    """Refuse a workspace grant a caller below organization Admin may not make.

    Run for every address and workspace of a batch before anything is
    written; one refusal refuses the batch. Refused:

    - an unknown level, or one at or above Workspace Admin;
    - any change to a member who is an organization Admin or Owner here, or
      Workspace Admin or higher in a requested workspace.

    What is allowed never lowers a membership and never rewrites its
    ``invited_by`` (``grant_member_workspace``).
    """
    if requested_level is None or requested_level >= Level.WORKSPACE_ADMIN:
        raise WorkspaceGrantRefused
    if target is not None and target.is_member and target.protected:
        raise WorkspaceGrantRefused


GRANT_ADDED = "added"
GRANT_RAISED = "raised"
GRANT_UNCHANGED = "unchanged"


def grant_member_workspace(*, workspace, account, level, granted_by):
    """Give an active member ``level`` in ``workspace``, for a caller below
    organization Admin, after ``check_workspace_grant`` passed.

    - An active membership is raised to ``level`` when it is lower, and
      otherwise left as it is: it is never lowered.
    - An inactive or removed one is turned back on at ``level``.
    - Otherwise a membership is created at ``level``.

    An existing row keeps its ``invited_by``. The organization level is never
    lowered either: a legacy member with no organization row here gets one at
    its legacy level (``_org_row_for_grant``). Returns ``GRANT_ADDED``,
    ``GRANT_RAISED`` or ``GRANT_UNCHANGED``, and the level now held.
    """
    from accounts.models.workspace import WorkspaceMembership
    from accounts.services.workspace_membership import (
        create_workspace_membership,
        resolve_org_membership,
    )

    role = Level.to_ws_role(level)
    rows = WorkspaceMembership._base_manager.filter(workspace=workspace, user=account)
    row = rows.filter(deleted=False).first() or rows.first()
    if row is None:
        create_workspace_membership(
            workspace=workspace,
            user=account,
            role=role,
            level=level,
            invited_by=granted_by,
            organization_membership=_org_row_for_grant(
                account, workspace.organization, granted_by
            ),
        )
        return GRANT_ADDED, level
    if row.is_active and not row.deleted:
        current = row.level_or_legacy
        if level <= current:
            return GRANT_UNCHANGED, current
        row.level = level
        row.role = role
        row.save(update_fields=["level", "role"])
        return GRANT_RAISED, level
    row.is_active = True
    row.deleted = False
    row.deleted_at = None
    row.level = level
    row.role = role
    fields = ["is_active", "deleted", "deleted_at", "level", "role"]
    if row.organization_membership_id is None:
        row.organization_membership = resolve_org_membership(
            account, workspace.organization
        )
        fields.append("organization_membership")
    row.save(update_fields=fields)
    return GRANT_ADDED, level


def _org_row_for_grant(account, organization, granted_by):
    """The active organization row a new workspace row of ``account`` belongs
    to, or None for a member removed here.

    An active row is used as it is. A legacy member, with no organization row
    here at all, gets one at its legacy level, where ``ensure_org_membership``
    would write Viewer and so lower an organization Member.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.services.workspace_membership import (
        ensure_org_membership,
        resolve_org_membership,
    )

    org_row = resolve_org_membership(account, organization)
    if org_row is not None:
        return org_row
    legacy_member = (
        account.organization_id == organization.id
        and not OrganizationMembership._base_manager.filter(
            user=account, organization=organization
        ).exists()
    )
    if not legacy_member:
        return ensure_org_membership(account, organization, invited_by=granted_by)
    legacy_level = Level.STRING_TO_LEVEL.get(account.organization_role, Level.VIEWER)
    return OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=Level.to_org_string(legacy_level),
        level=legacy_level,
        invited_by=granted_by,
        is_active=True,
    )


def _requested_access(workspace_access):
    """The request's workspace entries as invites store them: the id as a
    string, and the level capped strictly below Workspace Admin."""
    return [
        {
            "workspace_id": str(entry["workspace_id"]),
            "level": min(
                int(entry.get("level", Level.WORKSPACE_VIEWER)), WORKSPACE_LEVEL_CAP
            ),
        }
        for entry in workspace_access
        if entry.get("workspace_id")
    ]


def _requested_levels(workspace_access):
    """The request's workspaces and levels as ``check_pending_invite_grant``
    takes them: uncapped, so a level at or above Workspace Admin is refused,
    not lowered."""
    return {
        str(entry["workspace_id"]): int(entry.get("level", Level.WORKSPACE_VIEWER))
        for entry in workspace_access
        if entry.get("workspace_id")
    }


def invite_address(*, email, organization, workspace_access, invited_by):
    """Invite an address that is not an active member of ``organization``.

    The same steps for every address:

    - Check that ``invited_by`` may offer this invite
      (``check_pending_invite_grant``): an overwrite of the live pending
      invite when there is one, otherwise a create. An expired pending invite
      is closed by the upsert and replaced, so it counts as a create.
    - Upsert the pending invite (``upsert_pending_invite``).
    - Queue the task that decides what to send, only when this call created
      or changed the invite.

    A refused check writes nothing and queues nothing. Every outcome gets the
    same answer from the caller. Returns the invite this call created or
    changed, or None when it wrote nothing.
    """
    live = live_pending_invite(organization, email)
    try:
        check_pending_invite_grant(
            invited_by,
            organization,
            operation=INVITE_OVERWRITE if live is not None else INVITE_CREATE,
            org_level=INVITE_LEVEL,
            workspace_levels=_requested_levels(workspace_access),
            existing_invite=live,
        )
    except InviteGrantRefused:
        return None
    invite, changed = upsert_pending_invite(
        organization=organization,
        email=email,
        workspace_access=workspace_access,
        invited_by=invited_by,
    )
    if not changed:
        return None
    first = next((e for e in workspace_access if e.get("workspace_id")), None)
    enqueue_invite_delivery(
        organization=organization,
        email=email,
        invited_by=invited_by,
        workspace_id=first["workspace_id"] if first else None,
    )
    return invite


def upsert_pending_invite(*, organization, email, workspace_access, invited_by):
    """Create the pending invite, or add these workspaces to the live one.

    - An expired pending invite is closed (status Expired, expiry not reset;
      ``leave_pending``, which keeps every membership row), and a fresh
      invite is created at the Viewer level.
    - A live invite above the Viewer level was sent by an organization Admin
      or Owner. It is left exactly as it is.
    - Otherwise the requested workspaces are added to the live invite, and an
      entry already on it is raised to the requested level, never lowered.
      Its organization level, sender and expiry stay as they are.
    - An invite a concurrent request created first is changed only when
      ``invited_by`` may overwrite it (``check_pending_invite_grant``), as
      ``invite_address`` checks the live invite it finds.

    ``workspace_access`` holds only workspaces the caller manages; the views
    check that before calling. Every requested level is capped strictly below
    Workspace Admin (``WORKSPACE_LEVEL_CAP``), so this path never creates or
    raises an entry to Workspace Admin.

    Returns ``(invite, changed)``: the pending invite, or None, and whether
    this call created it or changed it.
    """
    requested = _requested_access(workspace_access)
    pending = OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=email,
        status=InviteStatus.PENDING,
    )
    invite = pending.first()
    if invite is not None and invite.is_expired:
        # Closed before the fresh invite exists. An inactive row here stays
        # (``leave_pending``), so the fresh invite, sent below org Admin, is
        # refused at the accept when that row reads as a removal.
        invite.leave_pending(InviteStatus.EXPIRED)
        invite = None
    if invite is None:
        try:
            with transaction.atomic():
                created = OrganizationInvite.objects.create(
                    organization=organization,
                    target_email=email,
                    level=INVITE_LEVEL,
                    workspace_access=requested,
                    invited_by=invited_by,
                    # This path writes no membership before accept.
                    sent_by_org_admin=False,
                )
            return created, True
        except IntegrityError:
            # Created by a concurrent request; treat it as the live invite,
            # which this call may change only as an overwrite.
            invite = pending.first()
            if invite is None:
                return None, False
            try:
                check_pending_invite_grant(
                    invited_by,
                    organization,
                    operation=INVITE_OVERWRITE,
                    org_level=INVITE_LEVEL,
                    workspace_levels=_requested_levels(workspace_access),
                    existing_invite=invite,
                )
            except InviteGrantRefused:
                return invite, False

    if invite.level > INVITE_LEVEL:
        return invite, False

    access = [dict(entry) for entry in invite.workspace_access or []]
    by_workspace = {str(entry.get("workspace_id")): entry for entry in access}
    changed = False
    for entry in requested:
        existing = by_workspace.get(entry["workspace_id"])
        if existing is None:
            access.append(entry)
            by_workspace[entry["workspace_id"]] = entry
            changed = True
        elif (existing.get("level") or 0) < entry["level"]:
            existing["level"] = entry["level"]
            changed = True
    if changed:
        invite.workspace_access = access
        invite.save(update_fields=["workspace_access"])
    return invite, changed


def resend_invite_delivery(*, invite, invited_by):
    """Queue the delivery task again for a pending invite.

    The resend path for callers below Admin: the same queued work for every
    address, decided by the task, instead of an email sent on the request.
    """
    access = invite.workspace_access or []
    first = next((e for e in access if e.get("workspace_id")), None)
    enqueue_invite_delivery(
        organization=invite.organization,
        email=invite.target_email,
        invited_by=invited_by,
        workspace_id=first["workspace_id"] if first else None,
    )


def enqueue_invite_delivery(*, organization, email, invited_by, workspace_id):
    """Queue the delivery task once the request's writes are committed."""
    args = (
        str(organization.id),
        email,
        str(invited_by.id),
        str(workspace_id) if workspace_id else None,
    )
    transaction.on_commit(lambda: _start_delivery(args))


def _start_delivery(args):
    import tfc.temporal.background_tasks.activities  # noqa: F401
    from tfc.temporal.drop_in import start_activity

    try:
        start_activity(
            DELIVERY_ACTIVITY,
            args=args,
            queue="default",
            dispatch_timeout_seconds=2,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort after commit; a resend queues it again
        logger.warning("address_invite_dispatch_failed", error_class=type(exc).__name__)


def deliver_address_invite(organization_id, email, invited_by_id, workspace_id=None):
    """Background task: send the invited address what it should get.

    - No account: create the inactive account, with no home organization, and
      send the sign-in details and accept link.
    - An active account: the link bound to this invite, as a password
      sign-in accepts nothing (``sign_in_proves_mailbox``). For an active
      account that link records nothing: it sends the user to sign in, and
      the accept needs its token under that session
      (``InviteAcceptWithTokenAPIView``).
    - An inactive account whose accept link may be emailed for this
      organization (``accept_link_may_be_emailed``: one created for an invite,
      or this organization's own legacy invitee; a resend): send that link
      again.
    - Any other inactive or deactivated account: nothing.

    Nothing is sent once the invite is no longer live. A failure is logged by
    class only; the request was answered already.
    """
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    try:
        organization = Organization.objects.get(id=organization_id)
        live = [
            invite
            for invite in OrganizationInvite.objects.filter(
                organization=organization,
                target_email__iexact=email,
                status=InviteStatus.PENDING,
            )
            if not invite.is_expired
        ]
        if not live:
            return
        inviter = User.objects.filter(id=invited_by_id).first()
        workspace = None
        if workspace_id:
            workspace = Workspace.objects.filter(
                id=workspace_id, organization=organization
            ).first()

        # A link sent here is bound to this organization's live invite.
        invite = live[0]
        account = User.objects.filter(email__iexact=email).first()
        if account is None:
            account, password = _create_pending_account(
                email, organization, inviter, workspace
            )
            if password is not None:
                _send_credentials_email(
                    account, password, email, organization, workspace, inviter, invite
                )
        elif account.is_active:
            # A password sign-in accepts no invite (``sign_in_proves_mailbox``).
            # The link bound to this invite carries the token the accept
            # needs, sent under a normal sign-in; the link itself records
            # nothing for an active account.
            _send_link_email(account, email, organization, workspace, inviter, invite)
        elif not account.is_deactivated:
            if accept_link_may_be_emailed(account, organization):
                _send_link_email(
                    account, email, organization, workspace, inviter, invite
                )
    except Exception as exc:  # noqa: BLE001 - best-effort background send; logged by class only
        logger.warning("address_invite_delivery_failed", error_class=type(exc).__name__)


def _create_pending_account(email, organization, inviter, workspace):
    """Create the inactive account a new address needs for its accept link.

    It has no home organization: ``User.organization`` stays empty, so nothing
    that reads that field lists it before an invite is accepted. Its config
    names the organization whose invite created it, the one whose Admins see
    its link (``build_invite_links``). Every link it gets is bound to the live
    invite it was minted for and activates it into that organization only.
    """
    password = generate_password()
    config = {INVITED_TO_ORGANIZATION_KEY: str(organization.id)}
    if workspace:
        config["defaultWorkspaceId"] = str(workspace.id)
    # No organization in scope while the account is written: the post_save
    # hook (``tfc.utils.signals.ensure_workspace_after_save``) fills an empty
    # ``organization`` from the current one, which would give the account a
    # home organization. The caller's organization is put back afterwards.
    previous_organization = get_current_organization()
    set_workspace_context(organization=None)
    try:
        with transaction.atomic():
            account = User.objects.create(
                email=email,
                name=display_name_for(email),
                organization=None,
                organization_role=None,
                invited_by=inviter,
                is_active=False,
                config=config,
            )
            account.set_password(password)
            account.save()
    except IntegrityError:
        # Created meanwhile; leave that account as it is and send nothing.
        return User.objects.filter(email__iexact=email).first(), None
    finally:
        set_workspace_context(organization=previous_organization)
    return account, password


def _context(organization, workspace, inviter):
    return {
        "org_name": organization.display_name or organization.name,
        "workspace_name": workspace.name if workspace else "",
        "invited_by": inviter.name if inviter else "",
        "app_url": settings.APP_URL,
        "ssl": ssl,
    }


def _subject(organization):
    org_name = organization.display_name or organization.name
    return f"You are invited to join {org_name} - Future AGI"


def _send_credentials_email(
    account, password, email, organization, workspace, inviter, invite
):
    # The account was just created for an invite: its link is bound to the
    # live invite the task was queued for.
    uidb64 = urlsafe_base64_encode(force_bytes(account.pk))
    token = make_invite_accept_token(account, invite)
    email_helper(
        _subject(organization),
        "member_invite.html",
        {
            **_context(organization, workspace, inviter),
            "email": email,
            "password": password,
            "uid": str(uidb64),
            "token": token,
        },
        [email],
    )


def _send_link_email(account, email, organization, workspace, inviter, invite):
    email_helper(
        _subject(organization),
        "invite_user.html",
        {
            **_context(organization, workspace, inviter),
            "invite_link": build_invite_accept_link(account, invite),
        },
        [email],
    )
