"""
New RBAC API views.

These run alongside the old endpoints during transition.
Old endpoints remain untouched until Phase 4 cutover.
"""

from functools import partial

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import authorizes_without_organization
from accounts.models.auth_token import (
    AUTH_ORIGIN_GITHUB,
    AUTH_ORIGIN_GOOGLE,
    AUTH_ORIGIN_MICROSOFT,
    AUTH_ORIGIN_PASSKEY,
    AUTH_ORIGIN_PASSKEY_UNPROVEN,
    AUTH_ORIGIN_PASSWORD,
    AUTH_ORIGIN_PASSWORD_2FA,
    AuthTokenOrigin,
)
from accounts.models.organization_invite import (
    RESEND_REFUSED_MESSAGE,
    InviteStatus,
    OrganizationInvite,
    is_org_admin_here,
)
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.serializers.contracts import ACCOUNTS_ERROR_RESPONSES
from accounts.serializers.rbac import (
    InviteAcceptWithTokenSerializer,
    InviteCancelSerializer,
    InviteCreateResponseSerializer,
    InviteCreateSerializer,
    InviteResendSerializer,
    MemberListRequestSerializer,
    MemberListResponseSerializer,
    MemberRemoveSerializer,
    MemberRoleUpdateResponseSerializer,
    MemberRoleUpdateSerializer,
    MemberUserMutationResponseSerializer,
    RBACMessageResponseSerializer,
    WorkspaceMemberListRequestSerializer,
    WorkspaceMemberListResponseSerializer,
    WorkspaceMemberRemoveSerializer,
    WorkspaceMemberRoleUpdateResponseSerializer,
    WorkspaceMemberRoleUpdateSerializer,
)
from accounts.services import member_role_service
from accounts.services.address_invite import (
    GRANT_REFUSED_ERROR,
    GRANT_UNCHANGED,
    WorkspaceGrantRefused,
    check_workspace_grant,
    classify_addresses,
    grant_member_workspace,
    invite_address,
    normalise_email,
    resend_invite_delivery,
    unique_addresses,
)
from accounts.services.invite_grants import (
    INVITE_CANCEL,
    INVITE_RESEND,
    InviteGrantRefused,
    check_pending_invite_grant,
    invite_workspace_levels,
    may_overwrite_invite,
    reinvite_operation,
)
from accounts.services.member_role_service import _revocable_workspace_ids
from accounts.services.token_service import session_origin
from accounts.services.workspace_members import list_workspace_members
from accounts.utils import (
    build_invite_links,
    existing_member_access_will_change,
    generate_password,
    invite_accept_token_matches,
    live_pending_invite,
    lock_account_and_membership,
    resolve_org,
    send_invite_email,
)
from tfc.constants.levels import Level
from tfc.permissions.rbac import (
    CanManageTargetUser,
    IsOrganizationAdmin,
    IsOrganizationAdminOrWorkspaceAdmin,
)
from tfc.permissions.utils import (
    can_invite_at_level,
    get_effective_workspace_level,
    get_org_membership,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.audit import log_audit
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


# =====================================================================
# Helpers
# =====================================================================


def _cancel_pending_invites(pending_invites, user_id):
    """Cancel invites a deactivated account can no longer accept, and return
    how many were cancelled."""
    cancelled = pending_invites.update(status=InviteStatus.CANCELLED)
    if cancelled:
        logger.info(
            "reactivate_cancelled_pending_invite",
            user_id=str(user_id),
            count=cancelled,
        )
    return cancelled


def _never_activated_locked(account):
    """Whether ``account`` has never been active (one created for an invite,
    or a signup, still waiting for its first activation), read on its row
    locked in the caller's transaction. The one test every branch that
    drops such an account's rows applies.

    The row is locked here too (FOR NO KEY UPDATE; a no-op when the caller
    holds it already) and read again, so an activation committed since the
    caller first read the account is seen. Call it where the caller takes
    account row locks: before any invite or membership row lock.
    """
    if account is None:
        return False
    locked = User.objects.select_for_update(no_key=True).filter(pk=account.pk).first()
    return locked is not None and not locked.is_active and not locked.ever_activated


def _drop_rows_of_a_never_activated_account(user, organization):
    """Soft-delete the organization row here, and the workspace rows in this
    organization's workspaces, of an account that has never been active
    (``_never_activated_locked``), as a cancel of its invite here or its
    removal here ends it. Rows it holds in any other organization, for that
    organization's pending invite, are left as they are.

    The one exception to keeping rows on every exit from Pending. Such an
    account was never a member anywhere, so its rows hold no removal to
    keep. Kept, they could be read as a later invite's own rows when the
    account's link is opened after that invite expires: the fallback turns
    on only rows at the expired invite's level and in its workspaces
    (``signup._rows_written_by``), which a withdrawn invite at the same
    level would match. A later invite writes fresh rows, which wait for the
    accept like any other.
    """
    now = timezone.now()
    OrganizationMembership._base_manager.filter(
        user=user,
        organization=organization,
    ).update(is_active=False, deleted=True, deleted_at=now)
    WorkspaceMembership._base_manager.filter(
        user=user,
        workspace__organization=organization,
    ).update(is_active=False, deleted=True, deleted_at=now)


def remove_member_here_locked(
    organization, target_user, target_membership, *, actor=None
):
    """An organization Admin's or Owner's removal of ``target_user`` from
    ``organization``: the one removal path, for ``MemberRemoveAPIView`` and
    the assistant's ``remove_user`` and ``deactivate_user`` tools.

    Call inside the caller's transaction, with ``target_user``'s account row
    locked already (the actor's too, in the order the caller takes them),
    and before any invite or membership row is locked here. In that order:

    - whether the account was ever active is read on its locked row
      (``_never_activated_locked``);
    - every invite still pending for the address here is cancelled, so its
      link no longer turns the membership on;
    - an account never active loses its rows here
      (``_drop_rows_of_a_never_activated_account``); any other keeps them,
      turned off, never soft-deleted: an inactive row does not record
      whether the person ever joined here, so dropping one could erase a
      removed member's, and a later invite sent below org Admin would then
      bring them back. A later invite waits for the person's accept
      (``_dual_write_legacy``); Reactivate by an org Admin or Owner is the
      one way without one.

    ``target_membership`` is the organization row here, or None for a
    legacy member with none. Returns how many active workspace rows here
    were turned off (0 when the rows were dropped).

    ``actor``, when given, must be one who may cancel each invite cancelled
    here, as the invite cancel endpoint checks (``check_pending_invite_grant``
    with ``INVITE_CANCEL``): those invites are locked, each is checked, and
    one refusal raises ``InviteGrantRefused`` before anything is written.
    The assistant's tools pass it.
    """
    drops_rows = _never_activated_locked(target_user)
    pending = OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=target_user.email,
        status=InviteStatus.PENDING,
    )
    if actor is not None:
        locked = list(pending.select_for_update())
        for invite in locked:
            check_pending_invite_grant(
                actor,
                organization,
                operation=INVITE_CANCEL,
                org_level=invite.level,
                workspace_levels=invite_workspace_levels(invite),
                existing_invite=invite,
            )
        # Exactly the invites checked, held locked since.
        pending = OrganizationInvite.objects.filter(pk__in=[i.pk for i in locked])
    pending.update(status=InviteStatus.CANCELLED)

    if drops_rows:
        _drop_rows_of_a_never_activated_account(target_user, organization)
        return 0

    workspace_rows_off = 0
    if target_membership is not None:
        # Row preserved for Reactivate and for a later invite's accept.
        target_membership.is_active = False
        target_membership.save(update_fields=["is_active"])
        # Workspace rows linked through the organization row, in every
        # workspace here, whatever workspace the request is scoped to.
        workspace_rows_off += WorkspaceMembership.no_workspace_objects.filter(
            organization_membership=target_membership,
            is_active=True,
        ).update(is_active=False)
    # And those not linked (legacy rows whose organization_membership was
    # never set).
    workspace_rows_off += WorkspaceMembership.no_workspace_objects.filter(
        user=target_user,
        workspace__organization=organization,
        is_active=True,
    ).update(is_active=False)
    return workspace_rows_off


def _may_turn_account_back_on(user, organization):
    """Whether Reactivate in this organization may turn the whole account
    back on.

    The organization that turned it off may; an account turned off by staff
    never comes back this way. One with no recorded source may only with
    ACCOUNT_REACTIVATE_UNSOURCED on, when it was active once and this
    organization holds its only membership that is not deleted, active or
    not.
    """
    source = user.deactivation_source
    if source is not None:
        return source == str(organization.id)
    if not settings.ACCOUNT_REACTIVATE_UNSOURCED or not user.ever_activated:
        return False
    if user.organization_id not in (None, organization.id):
        return False
    return not (
        OrganizationMembership._base_manager.filter(user=user, deleted=False)
        .exclude(organization=organization)
        .exists()
    )


def _requested_workspace_levels(workspace_access):
    """The request's workspaces and levels, as ``check_pending_invite_grant``
    takes them. A missing level is Workspace Viewer, as on accept."""
    return {
        str(entry["workspace_id"]): entry.get("level", Level.WORKSPACE_VIEWER)
        for entry in workspace_access
        if entry.get("workspace_id")
    }


def _actor_manages_invite_workspaces(actor, invite):
    """Whether an actor below org Admin may act on the invite: it offers org
    Viewer, and the actor is WS Admin of every workspace on it."""
    ws_access = invite.workspace_access or []
    if not ws_access or invite.level != Level.VIEWER:
        return False
    for ws_entry in ws_access:
        ws_id = ws_entry.get("workspace_id")
        actor_ws_level = get_effective_workspace_level(actor, ws_id) if ws_id else None
        if actor_ws_level is None or actor_ws_level < Level.WORKSPACE_ADMIN:
            return False
    return True


# =====================================================================
# Invite endpoints
# =====================================================================


class InviteCreateAPIView(APIView):
    """
    POST /accounts/organization/invite/

    Create invites for one or more email addresses.
    Also dual-writes to legacy User/membership records for backward compat.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdminOrWorkspaceAdmin]

    @validated_request(
        request_serializer=InviteCreateSerializer,
        responses={200: InviteCreateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        gm = GeneralMethods()

        data = request.validated_data
        user = request.user
        organization = resolve_org(request)

        if not organization:
            return gm.bad_request(get_error_message("USER_NOT_IN_ORG"))

        actor_membership = get_org_membership(user)
        if not actor_membership:
            return gm.forbidden_response(get_error_message("NOT_ORG_MEMBER"))

        actor_level = actor_membership.level_or_legacy
        target_org_level = data["org_level"]

        # WS Admin: can only invite as org Viewer
        if actor_level < Level.ADMIN:
            target_org_level = Level.VIEWER

        # Enforce invite level rule
        if not can_invite_at_level(actor_level, target_org_level):
            return gm.forbidden_response(get_error_message("INVITE_LEVEL_FORBIDDEN"))

        workspace_access = data.get("workspace_access", [])

        # Validate workspace access levels
        for ws_entry in workspace_access:
            ws_id = ws_entry.get("workspace_id")
            # Verify workspace belongs to org
            if not Workspace.objects.filter(
                id=ws_id, organization=organization
            ).exists():
                return gm.bad_request(get_error_message("WS_NOT_IN_ORG"))

        # Below org Admin an invite names a workspace: one with none would
        # seat the invitee in the Default Workspace on first sign-in.
        if actor_level < Level.ADMIN and not workspace_access:
            return gm.forbidden_response(
                get_error_message("INVITE_WS_ACCESS_FORBIDDEN")
            )

        # R1: WS Admins can only invite to workspaces they manage
        if actor_level < Level.ADMIN and workspace_access:
            for ws_entry in workspace_access:
                ws_id = ws_entry.get("workspace_id")
                actor_ws_level = get_effective_workspace_level(user, ws_id)
                if actor_ws_level is None or actor_ws_level < Level.WORKSPACE_ADMIN:
                    return gm.forbidden_response(
                        get_error_message("INVITE_WS_ACCESS_FORBIDDEN")
                    )

        # ── Validate emails upfront ──
        emails = unique_addresses(data["emails"])

        for email in emails:
            if email == normalise_email(user.email):
                return gm.bad_request(get_error_message("CANNOT_INVITE_SELF"))

        # Below organization Admin, every address that is not an active member
        # here takes one path: a pending invite and a queued delivery task,
        # with the same answer whoever holds the address. Nothing is refused
        # for the address, and no account or membership is written before the
        # invite is accepted. A deactivated account gets an inert invite: no
        # email, membership or link, and it cannot be accepted while the
        # account stays deactivated.
        if actor_level < Level.ADMIN:
            return self._invite_below_admin(
                gm, organization, user, emails, workspace_access
            )

        # For organization Admin+, a deactivated account gets no invite,
        # membership or link: it comes back only through Reactivate. The whole
        # request is refused before any write, with an answer that does not
        # say why.
        inactive_accounts = User.objects.annotate(email_lower=Lower("email")).filter(
            email_lower__in=emails, is_active=False
        )
        for inactive_account in inactive_accounts:
            if inactive_account.is_deactivated:
                logger.info(
                    "invite_refused_deactivated_account",
                    user_id=str(inactive_account.id),
                )
                return gm.bad_request(get_error_message("CANNOT_INVITE_ADDRESS"))

        # The upsert below writes each address's pending invite at the
        # requested levels. Every invite it would write is checked first, so
        # one refusal refuses the request before anything is written.
        try:
            self._check_admin_invites(
                organization, user, emails, target_org_level, workspace_access
            )
        except InviteGrantRefused as exc:
            return gm.forbidden_response(exc.message)

        created_invites = []
        already_members = []

        for email in emails:
            try:
                # For already-active org members, add them to the requested
                # workspaces without creating a new invite.
                existing_user = User.objects.filter(email=email).first()
                if existing_user and existing_user.is_active:
                    if OrganizationMembership.all_objects.filter(
                        user=existing_user,
                        organization=organization,
                        is_active=True,
                        deleted=False,
                    ).exists():
                        access_will_change = existing_member_access_will_change(
                            existing_user,
                            organization,
                            target_org_level,
                            workspace_access,
                        )
                        with transaction.atomic():
                            self._dual_write_legacy(
                                email,
                                organization,
                                user,
                                target_org_level,
                                workspace_access,
                            )
                        if access_will_change:
                            send_invite_email(email, organization, user)
                        already_members.append(email)
                        continue

                if existing_user and existing_user.is_deactivated:
                    # Refused above; an account turned off since that check
                    # still gets no invite, membership or link, and is not
                    # listed as invited.
                    logger.info(
                        "invite_skipped_deactivated_account",
                        user_id=str(existing_user.id),
                    )
                    continue

                with transaction.atomic():
                    granted_access = self._granted_access(
                        organization, user, email, target_org_level, workspace_access
                    )
                    invite, created = OrganizationInvite.objects.update_or_create(
                        organization=organization,
                        target_email=email,
                        status=InviteStatus.PENDING,
                        defaults={
                            "level": target_org_level,
                            "workspace_access": granted_access,
                            "invited_by": user,
                            # Every caller below org Admin returned above.
                            "sent_by_org_admin": True,
                        },
                    )
                    invite_id = invite.id
                    if not created:
                        # A re-invite, also of an expired invite: the link it
                        # sends must be one the accept view takes.
                        invite.refresh_expiration()

                    # The rows this writes for an address that is not an
                    # active member here stay inactive, a kept one included
                    # (a removed member's, or one an earlier invite left).
                    # The invite stays pending: only the person's accept
                    # turns the membership on, and Reactivate by an org Admin
                    # or Owner is the one way without an accept.
                    self._dual_write_legacy(
                        email,
                        organization,
                        user,
                        target_org_level,
                        granted_access,
                    )

                    send_invite_email(email, organization, user)

                    log_audit(
                        organization=organization,
                        action="member.invited",
                        scope="organization",
                        target_id=invite_id,
                        changes={
                            "email": email,
                            "level": target_org_level,
                            "workspace_access": granted_access,
                        },
                    )

                    created_invites.append(email)

            except IntegrityError:
                logger.error("invite_integrity_error", email=email)
            except Exception:
                logger.exception("invite_unexpected_error", email=email)

        result = {"invited": created_invites}
        if already_members:
            result["already_members"] = already_members
        # Saves the admin a round trip to the members list, which is the only
        # other place the link is exposed. As there, only organization Admin+
        # get links.
        links = {}
        if actor_level >= Level.ADMIN:
            links = build_invite_links(created_invites, organization)
        if links:
            result["invites"] = [
                {"email": email, "invite_link": links[email.lower()]}
                for email in created_invites
                if email.lower() in links
            ]
        return gm.success_response(result)

    def _check_admin_invites(
        self, organization, actor, emails, org_level, workspace_access
    ):
        """Raise ``InviteGrantRefused`` unless an org Admin or Owner may write
        the pending invite the request writes for every address
        (``check_pending_invite_grant``).

        An address the request adds as an active member gets no invite and is
        not checked. For any other, the operation is ``reinvite_operation``'s:
        a create when there is no live pending invite; a resend, which anyone
        who may resend at the invite's level may do, when the request keeps
        its org level and adds or raises no workspace access; otherwise an
        overwrite, which needs a strict outrank. An expired pending invite is
        not live: it counts as a create.
        """
        workspace_levels = _requested_workspace_levels(workspace_access)
        for email in emails:
            account = User.objects.filter(email=email).first()
            if (
                account is not None
                and account.is_active
                and OrganizationMembership.all_objects.filter(
                    user=account,
                    organization=organization,
                    is_active=True,
                    deleted=False,
                ).exists()
            ):
                continue
            live = live_pending_invite(organization, email)
            check_pending_invite_grant(
                actor,
                organization,
                operation=reinvite_operation(live, org_level, workspace_levels),
                org_level=org_level,
                workspace_levels=workspace_levels,
                existing_invite=live,
            )

    def _granted_access(self, organization, actor, email, org_level, workspace_access):
        """The workspace access the upsert writes for ``email``: the
        request's, unless ``actor`` may only resend the live pending invite
        there (``may_overwrite_invite``). That resend keeps the workspaces and
        levels the invite offers, so it can neither drop nor lower them."""
        live = live_pending_invite(organization, email)
        if live is None:
            return workspace_access
        workspace_levels = _requested_workspace_levels(workspace_access)
        if may_overwrite_invite(actor, organization, live, org_level, workspace_levels):
            return workspace_access
        return live.workspace_access or []

    def _invite_below_admin(self, gm, organization, actor, emails, workspace_access):
        """The whole request for a caller below organization Admin.

        Every address and workspace is checked (``check_workspace_grant``)
        before anything is written; one refusal refuses the batch. Then, in
        one transaction, an address that is not an active member goes through
        ``invite_address``: a pending invite this caller may offer
        (``check_pending_invite_grant``) and a queued delivery task when the
        call created or changed it. An invite the caller may not offer is
        left as it is and the answer is the same. An active member gets the
        requested workspaces through ``grant_member_workspace``: never
        lowered, ``invited_by`` kept, and no legacy dual write. Emails go out
        only after commit.
        """
        workspace_ids = [
            entry["workspace_id"]
            for entry in workspace_access
            if entry.get("workspace_id")
        ]
        targets = classify_addresses(emails, organization, workspace_ids)
        levels = [
            entry.get("level", Level.WORKSPACE_VIEWER) for entry in workspace_access
        ]
        try:
            for email in emails:
                for level in levels:
                    check_workspace_grant(target=targets[email], requested_level=level)
        except WorkspaceGrantRefused:
            return gm.forbidden_response(get_error_message(GRANT_REFUSED_ERROR))

        created_invites = []
        already_members = []
        with transaction.atomic():
            for email in emails:
                target = targets[email]
                if not target.is_member:
                    invite = invite_address(
                        email=email,
                        organization=organization,
                        workspace_access=workspace_access,
                        invited_by=actor,
                    )
                    if invite is not None:
                        log_audit(
                            organization=organization,
                            action="member.invited",
                            scope="organization",
                            target_id=invite.id,
                            changes={
                                "email": email,
                                "level": invite.level,
                                "workspace_access": invite.workspace_access,
                            },
                        )
                    created_invites.append(email)
                    continue

                changed = False
                for entry in workspace_access:
                    workspace = Workspace.objects.get(
                        id=entry["workspace_id"], organization=organization
                    )
                    outcome, _ = grant_member_workspace(
                        workspace=workspace,
                        account=target.account,
                        level=entry.get("level", Level.WORKSPACE_VIEWER),
                        granted_by=actor,
                    )
                    changed = changed or outcome != GRANT_UNCHANGED
                if changed:
                    transaction.on_commit(
                        partial(send_invite_email, email, organization, actor)
                    )
                already_members.append(email)

        result = {"invited": created_invites}
        if already_members:
            result["already_members"] = already_members
        return gm.success_response(result)

    def _dual_write_legacy(
        self,
        email,
        organization,
        inviter,
        org_level,
        workspace_access,
    ):
        """
        Create/update User + OrganizationMembership + WorkspaceMembership
        using old fields so old endpoints still work during transition.

        Only an active membership here stays active. Every other row this
        writes is inactive, whatever it was before (none, a soft-deleted one,
        a removed member's, or one an earlier invite left): the membership
        turns on only when the person accepts the invite
        (``OrganizationInvite.accept``), or by Reactivate.
        """
        org_role_string = Level.to_org_string(org_level)

        existing_user = User.objects.filter(email=email).first()
        if existing_user:
            # Multi-org support: users can belong to multiple organizations
            # OrganizationMembership table handles multi-org relationships

            # Use all_objects to include soft-deleted rows — BaseModel soft-delete
            # leaves the DB row (and unique constraint) intact, so objects.update_or_create
            # would hit an IntegrityError for previously-removed members.
            existing_membership = OrganizationMembership.all_objects.filter(
                user=existing_user, organization=organization
            ).first()

            if (
                existing_membership
                and existing_membership.is_active
                and not existing_membership.deleted
            ):
                # Already active member — only update org role if the new level
                # is higher (avoid accidental demotion when just adding to a workspace).
                # A soft-deleted row is not a current member, so it takes the
                # branch below instead of being restored here.
                update_fields = {
                    "invited_by": inviter,
                    "deleted": False,
                    "deleted_at": None,
                }
                if org_level > existing_membership.level_or_legacy:
                    update_fields["role"] = org_role_string
                    update_fields["level"] = org_level
                OrganizationMembership.all_objects.filter(
                    pk=existing_membership.pk
                ).update(**update_fields)
            else:
                # No row, a soft-deleted one, or an inactive one: it stays
                # inactive until the user accepts the invite, whether or not
                # the account is active in another org. An inactive row does
                # not record whether the person ever joined here, so a
                # removed member's and one an earlier invite left
                # (``OrganizationInvite.leave_pending``) wait alike.
                OrganizationMembership.all_objects.update_or_create(
                    user=existing_user,
                    organization=organization,
                    defaults={
                        "role": org_role_string,
                        "level": org_level,
                        "invited_by": inviter,
                        "is_active": False,
                        "deleted": False,
                        "deleted_at": None,
                    },
                )

            target_user = existing_user
        else:
            # Create new user
            target_user = User.objects.create_user(
                email=email,
                password=generate_password(),
                name=email.split("@")[0],
                invited_by=inviter,
                is_active=False,
                organization=organization,
            )
            target_user.invited_organizations.add(organization)
            OrganizationMembership.all_objects.update_or_create(
                user=target_user,
                organization=organization,
                defaults={
                    "role": org_role_string,
                    "level": org_level,
                    "invited_by": inviter,
                    "is_active": False,  # Stays False until invite is accepted
                    "deleted": False,
                    "deleted_at": None,
                },
            )

        # Create workspace memberships
        # Use _base_manager (plain Django Manager) to bypass both soft-delete
        # and workspace context filtering — both can cause IntegrityError on
        # re-invite after cancel (soft-deleted row not found → INSERT → unique violation).
        org_membership = OrganizationMembership._base_manager.filter(
            deleted=False,
        ).get(
            user=target_user,
            organization=organization,
        )
        # Workspace access follows the org membership. An account that is
        # active in another org waits for its accept here as well.
        is_existing_active = existing_user is not None and org_membership.is_active
        unfiltered_ws_qs = WorkspaceMembership._base_manager
        for ws_entry in workspace_access:
            ws_id = ws_entry.get("workspace_id")
            ws_level = ws_entry.get("level", Level.WORKSPACE_VIEWER)
            try:
                workspace = Workspace.objects.get(id=ws_id, organization=organization)
                ws_role = Level.to_ws_role(ws_level)
                unfiltered_ws_qs.update_or_create(
                    workspace=workspace,
                    user=target_user,
                    defaults={
                        "role": ws_role,
                        "level": ws_level,
                        "organization_membership": org_membership,
                        "invited_by": inviter,
                        "is_active": is_existing_active,
                        "deleted": False,
                        "deleted_at": None,
                    },
                )
            except Workspace.DoesNotExist:
                continue


class InviteResendAPIView(APIView):
    """
    POST /accounts/organization/invite/resend/
    Resets expiration and resends the invite email.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdminOrWorkspaceAdmin]

    @validated_request(
        request_serializer=InviteResendSerializer,
        responses={200: RBACMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        gm = GeneralMethods()

        organization = resolve_org(request)
        try:
            invite = OrganizationInvite.objects.get(
                id=request.validated_data["invite_id"],
                organization=organization,
                status=InviteStatus.PENDING,
            )
        except OrganizationInvite.DoesNotExist:
            return gm.bad_request(get_error_message("INVITE_NOT_FOUND"))

        # R2: WS Admins can only resend invites for workspaces they manage
        actor_membership = get_org_membership(request.user)
        below_admin = (
            actor_membership is not None
            and actor_membership.level_or_legacy < Level.ADMIN
        )
        if below_admin:
            if not _actor_manages_invite_workspaces(request.user, invite):
                return gm.forbidden_response(
                    get_error_message("INVITE_RESEND_WS_FORBIDDEN")
                )

        # Before any write, the expiry included: the level the invite will
        # offer, and its workspaces, must be ones this actor may offer.
        new_org_level = request.validated_data.get("org_level")
        if below_admin and new_org_level not in (None, invite.level):
            # Below organization Admin an invite stays at the level it has:
            # these callers invite at Viewer and never change an invite's
            # organization level. Naming the level it already has is a plain
            # resend.
            return gm.forbidden_response(
                get_error_message("INVITE_LEVEL_SET_FORBIDDEN")
            )

        try:
            check_pending_invite_grant(
                request.user,
                organization,
                operation=INVITE_RESEND,
                org_level=invite.level if new_org_level is None else new_org_level,
                workspace_levels=invite_workspace_levels(invite),
                existing_invite=invite,
            )
        except InviteGrantRefused as exc:
            return gm.forbidden_response(exc.message)

        # Below organization Admin an invite with no stored rank, or one
        # stored False whose accept would be a readmit, is refused before any
        # write, the expiry included (``resend_refused``).
        if invite.resend_refused(request.user):
            return gm.forbidden_response(RESEND_REFUSED_MESSAGE)

        # Optionally update org level if provided — with escalation guard
        if new_org_level is not None:
            actor_membership = get_org_membership(request.user)
            if not actor_membership:
                return gm.forbidden_response(get_error_message("NOT_ORG_MEMBER"))
            actor_level = actor_membership.level_or_legacy
            if not can_invite_at_level(actor_level, new_org_level):
                return gm.forbidden_response(
                    get_error_message("INVITE_LEVEL_SET_FORBIDDEN")
                )
            invite.level = new_org_level
            invite.save(update_fields=["level"])

        # An invite an org Admin resends is theirs (``stamp_resent_by``);
        # stored before the resend brings it back.
        invite.stamp_resent_by(request.user)
        invite.refresh_expiration()

        if below_admin:
            # The same queued work for every address; the task decides what
            # to send, so the request does no per-address email work.
            resend_invite_delivery(invite=invite, invited_by=request.user)
        else:
            send_invite_email(invite.target_email, organization, request.user)

        log_audit(
            organization=organization,
            action="invite.resent",
            scope="organization",
            target_id=invite.id,
        )

        return gm.success_response({"message": "Invite resent successfully."})


class InviteCancelAPIView(APIView):
    """
    DELETE /accounts/organization/invite/cancel/
    Hard deletes the invite record.
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdminOrWorkspaceAdmin]

    @validated_request(
        request_serializer=InviteCancelSerializer,
        responses={200: RBACMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def delete(self, request):
        gm = GeneralMethods()

        organization = resolve_org(request)
        try:
            invite = OrganizationInvite.objects.get(
                id=request.validated_data["invite_id"],
                organization=organization,
                status=InviteStatus.PENDING,
            )
        except OrganizationInvite.DoesNotExist:
            return gm.bad_request(get_error_message("INVITE_NOT_FOUND"))

        # R2: WS Admins can only cancel invites for workspaces they manage
        actor_membership = get_org_membership(request.user)
        if actor_membership and actor_membership.level_or_legacy < Level.ADMIN:
            if not _actor_manages_invite_workspaces(request.user, invite):
                return gm.forbidden_response(
                    get_error_message("INVITE_CANCEL_WS_FORBIDDEN")
                )

        # Before any write: only an invite the actor may offer, and outranks
        # when an org Admin, is theirs to cancel.
        try:
            check_pending_invite_grant(
                request.user,
                organization,
                operation=INVITE_CANCEL,
                org_level=invite.level,
                workspace_levels=invite_workspace_levels(invite),
                existing_invite=invite,
            )
        except InviteGrantRefused as exc:
            return gm.forbidden_response(exc.message)

        # A cancel ends the invite. Every membership row of an account that
        # has been active stays as it is, whoever cancels: an inactive row
        # does not record whether the person ever joined here, so dropping
        # one could erase a removed member's. No later invite turns a kept
        # row on before its accept (``_dual_write_legacy``); Reactivate by an
        # org Admin or Owner is the one way without one. Only an account
        # never active loses its rows here
        # (``_drop_rows_of_a_never_activated_account``).
        # The invite's address is fixed, so its account is read here and
        # locked with the canceller's below.
        invitee = User.objects.filter(email__iexact=invite.target_email).first()
        with transaction.atomic():
            # The account rows first, the canceller's and the invitee's in id
            # order, then the invite row, then membership rows: the order
            # every invite write takes. Whether the invitee was ever active
            # is read under its lock, before the invite is locked.
            accounts = {request.user.pk: request.user}
            if invitee is not None:
                accounts.setdefault(invitee.pk, invitee)
            for account_id in sorted(accounts, key=str):
                accounts[account_id].lock_row()
            drops_rows = invitee is not None and _never_activated_locked(invitee)
            locked = (
                OrganizationInvite.objects.select_for_update()
                .filter(pk=invite.pk, status=InviteStatus.PENDING)
                .first()
            )
            if locked is None:
                return gm.bad_request(get_error_message("INVITE_NOT_FOUND"))
            # The grant again, on the row as locked: an invite changed since the
            # check above (its level or workspaces) is judged as it is now.
            try:
                check_pending_invite_grant(
                    request.user,
                    organization,
                    operation=INVITE_CANCEL,
                    org_level=locked.level,
                    workspace_levels=invite_workspace_levels(locked),
                    existing_invite=locked,
                )
            except InviteGrantRefused as exc:
                return gm.forbidden_response(exc.message)
            locked.status = InviteStatus.CANCELLED
            locked.save(update_fields=["status"])
            if drops_rows:
                _drop_rows_of_a_never_activated_account(invitee, organization)

        log_audit(
            organization=organization,
            action="invite.cancelled",
            scope="organization",
            target_id=invite.id,
            changes={"email": invite.target_email},
        )

        return gm.success_response({"message": "Invite cancelled."})


INVITE_ACCEPT_REFUSED = "This invitation cannot be accepted."


# Sign-ins complete whatever the account has enrolled: a password and then
# the second factor, or a passkey. Not a passkey added from a session that
# had not completed the second factor (``AUTH_ORIGIN_PASSKEY_UNPROVEN``).
_COMPLETE_SIGN_IN_ORIGINS = frozenset({AUTH_ORIGIN_PASSWORD_2FA, AUTH_ORIGIN_PASSKEY})
# Sign-ins of one step, which ask for no second factor: a password in the
# login view, SAML, and the Google, GitHub and Microsoft callbacks.
_ONE_STEP_SIGN_IN_ORIGINS = frozenset(
    {
        AUTH_ORIGIN_PASSWORD,
        AuthTokenOrigin.SAML.value,
        AUTH_ORIGIN_GOOGLE,
        AUTH_ORIGIN_GITHUB,
        AUTH_ORIGIN_MICROSOFT,
    }
)


def session_may_accept_invite(origin, user):
    """Whether a session that started as ``origin`` (``session_origin``) is
    a full sign-in of ``user``, under which an emailed invite token accepts
    (``accept_invite_with_token``): any way the person signs in, with the
    second factor completed when the account has one enrolled now.

    - A password and then the second factor, or a passkey: always.
    - A password with no second factor, SAML, Google, GitHub or Microsoft:
      only while the account has no second factor enrolled, as none of
      these asks for it.
    - A passkey added from such a session while the account had a second
      factor enrolled (``AUTH_ORIGIN_PASSKEY_UNPROVEN``): never. Adding it
      did not need the enrolled factor, so signing in with it shows no
      more than that session did.
    - A session an invite link started: never. Whoever opened that link set
      the password, and on a self-hosted install an organization Admin is
      shown that link for an account its invite created
      (``build_invite_links``), so the session shows no more than that one
      invite's link.
    - No stored origin (an API key, the assistant's forced sign-in, a
      support session, or a token issued before origins were stored):
      never. No person signed in to it.
    """
    if origin in _COMPLETE_SIGN_IN_ORIGINS:
        return True
    return origin in _ONE_STEP_SIGN_IN_ORIGINS and not user.has_2fa_enabled


# ``User.config`` key: the ids of the account's passkeys added from a session
# that had not completed the second factor the account had enrolled then
# (``session_skips_second_factor``). A sign-in with one of them is stored as
# ``AUTH_ORIGIN_PASSKEY_UNPROVEN`` (``passkey_sign_in_origin``).
PASSKEYS_ADDED_WITHOUT_SECOND_FACTOR_KEY = "passkeysAddedWithoutSecondFactor"


def session_skips_second_factor(request):
    """Whether the request's session has not completed the second factor its
    account has enrolled: the account has one, and the session started some
    other way than a password and the second factor, or a passkey that
    counts as one (``_COMPLETE_SIGN_IN_ORIGINS``); no stored origin
    included. Read before a passkey is added, as adding one enrolls it. The
    account is read again, as the request's user may be cached."""
    account = User.objects.get(pk=request.user.pk)
    if not account.has_2fa_enabled:
        return False
    return session_origin(request) not in _COMPLETE_SIGN_IN_ORIGINS


def _passkeys_added_without_second_factor(user):
    config = (
        User.objects.filter(pk=user.pk).values_list("config", flat=True).first() or {}
    )
    added = config.get(PASSKEYS_ADDED_WITHOUT_SECOND_FACTOR_KEY)
    return list(added) if isinstance(added, list) else []


def record_passkey_added_without_second_factor(user, credential):
    """Record ``credential`` as added from a session that skipped the
    account's enrolled second factor (``session_skips_second_factor``).
    Call in the transaction that stores the credential, so the two commit
    together; the account row is locked for the read and the write."""
    user.lock_row()
    added = _passkeys_added_without_second_factor(user)
    added.append(str(credential.id))
    user.update_config(**{PASSKEYS_ADDED_WITHOUT_SECOND_FACTOR_KEY: added})


def passkey_sign_in_origin(user, credential):
    """The origin a passkey sign-in with ``credential`` stores: a passkey,
    unless it was added from a session that skipped the account's enrolled
    second factor (``AUTH_ORIGIN_PASSKEY_UNPROVEN``)."""
    if str(credential.id) in _passkeys_added_without_second_factor(user):
        return AUTH_ORIGIN_PASSKEY_UNPROVEN
    return AUTH_ORIGIN_PASSKEY


def _invite_for_emailed_token(user, token):
    """The pending, unexpired invite for ``user``'s address whose emailed
    link carries ``token`` (``invite_accept_token_matches``), or None."""
    invites = OrganizationInvite.objects.filter(
        target_email__iexact=user.email, status=InviteStatus.PENDING
    )
    for invite in invites:
        if invite.is_expired:
            continue
        if invite_accept_token_matches(user, invite, token):
            return invite
    return None


def accept_invite_with_token(account, token, *, origin):
    """Accept, for ``account``, the pending invite whose emailed link carries
    ``token``, under a session that started as ``origin``. Returns the
    accepted invite, or None for every refusal alike.

    Two proofs are needed together: the token of the invite link emailed to
    the address (``_invite_for_emailed_token``), and a full sign-in of the
    account (``session_may_accept_invite``). The accept runs the same checks
    as any other (``OrganizationInvite.accept``): a member removed here
    comes back only on an invite an org Admin or Owner sent.

    Shared by ``InviteAcceptWithTokenAPIView`` and the login view, which
    accepts the token a client kept for that sign-in before it decides the
    organization the session opens in. The token is never logged.
    """
    with transaction.atomic():
        # The account row first, then the invite, as the link accept does;
        # a deactivation, a cancel or a newly enrolled second factor since
        # is seen here (the caller's user may be cached).
        locked = User.objects.select_for_update(no_key=True).get(pk=account.pk)
        if not locked.is_active or not session_may_accept_invite(origin, locked):
            return None
        found = _invite_for_emailed_token(locked, token)
        if found is None:
            return None
        invite = (
            OrganizationInvite.objects.select_for_update()
            .filter(pk=found.pk, status=InviteStatus.PENDING)
            .first()
        )
        if invite is None or invite.is_expired:
            return None
        try:
            # A refused readmit leaves the invite as it is; for one that had
            # no stored answer, this transaction commits that answer, with
            # the invite cancelled when a row waiting on it is one nothing
            # shows was ever a member's; that row stays
            # (``counts_as_sent_by_org_admin``).
            invite.accept(locked)
        except ValueError:
            return None

    log_audit(
        organization=invite.organization,
        action="invite.accepted",
        scope="organization",
        target_id=invite.id,
        changes={"email": invite.target_email},
    )
    return invite


# Authentication resolves no organization for this request: the caller may
# have no live membership anywhere, or only a Viewer's role where it is now.
# Every check of the join is made here, from the token.
@authorizes_without_organization
class InviteAcceptWithTokenAPIView(APIView):
    """
    POST /accounts/organization/invite/accept/

    Accept an invite for an account that is active already: the token of the
    invite link emailed to the address, under a full sign-in of the account
    by any way it signs in (``accept_invite_with_token``). An invite list
    shown in the product carries no token, so it cannot accept on its own.

    Every refusal gets the same answer.
    """

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=InviteAcceptWithTokenSerializer,
        responses={200: RBACMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        gm = GeneralMethods()
        invite = accept_invite_with_token(
            request.user,
            request.validated_data["token"],
            origin=session_origin(request),
        )
        if invite is None:
            return gm.bad_request(INVITE_ACCEPT_REFUSED)
        return gm.success_response({"message": "Invitation accepted."})


# =====================================================================
# Member management endpoints
# =====================================================================


class MemberListAPIView(APIView):
    """
    GET /accounts/organization/members/

    Returns UNION of active members + pending/expired invites.
    Status is derived at query time (Active / Pending / Expired).
    """

    permission_classes = [IsAuthenticated, IsOrganizationAdmin]

    @validated_request(
        query_serializer=MemberListRequestSerializer,
        responses={200: MemberListResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def get(self, request):
        gm = GeneralMethods()
        params = request.validated_query_data
        organization = resolve_org(request)

        if not organization:
            return gm.bad_request(get_error_message("USER_NOT_IN_ORG"))

        # Org-level member list always returns full workspace memberships;
        # workspace_id is NOT used here (it's only for workspace-scoped endpoints).

        viewer_membership = get_org_membership(request.user)
        viewer_org_level = viewer_membership.level_or_legacy if viewer_membership else 0

        # Build pending/expired invites
        invites = self._get_invites(organization, viewer_org_level)

        # Collect emails with pending invites so we can deduplicate
        invited_emails = {inv["email"] for inv in invites}

        # Build active members queryset, excluding those with pending invites
        # (dual-write creates both an OrganizationMembership and an
        # OrganizationInvite — the invite represents the true state)
        members = self._get_members(
            organization,
            workspace_id=None,
            exclude_emails=invited_emails,
        )

        # Combine into a single list
        combined = list(members) + list(invites)

        # Apply search
        search = params.get("search", "").lower()
        if search:
            combined = [
                r
                for r in combined
                if search in r.get("name", "").lower()
                or search in r.get("email", "").lower()
            ]

        # Apply status filter
        filter_status = params.get("filter_status", [])
        if filter_status:
            combined = [r for r in combined if r["status"] in filter_status]

        # Apply role filter — values may be prefixed: "org_8", "ws_3",
        # or plain integers "8" for backward compat.
        filter_role = params.get("filter_role", [])
        if filter_role:
            org_levels = set()
            ws_levels = set()
            for val in filter_role:
                val = str(val)
                if val.startswith("org_"):
                    org_levels.add(int(val[4:]))
                elif val.startswith("ws_"):
                    ws_levels.add(int(val[3:]))
                else:
                    # Plain integer — match both fields (backward compat)
                    try:
                        level = int(val)
                        org_levels.add(level)
                        ws_levels.add(level)
                    except ValueError:
                        pass
            combined = [
                r
                for r in combined
                if r.get("org_level") in org_levels or r.get("ws_level") in ws_levels
            ]

        # Sort
        ALLOWED_SORT_FIELDS = {
            "name",
            "email",
            "org_level",
            "status",
            "type",
            "date_joined",
            "created_at",
        }
        sort_field = params.get("sort", "-created_at")
        reverse = sort_field.startswith("-")
        sort_key = sort_field.lstrip("-")
        if sort_key not in ALLOWED_SORT_FIELDS:
            sort_key = "name"
        combined.sort(
            key=lambda r: (r.get(sort_key) is None, r.get(sort_key) or ""),
            reverse=reverse,
        )

        # Paginate
        page = params.get("page", 1)
        limit = params.get("limit", 20)
        start = (page - 1) * limit
        end = start + limit

        return gm.success_response(
            {
                "results": combined[start:end],
                "total": len(combined),
                "page": page,
                "limit": limit,
            }
        )

    def _get_members(self, organization, workspace_id=None, exclude_emails=None):
        """Return org members (active and deactivated) as dicts.

        Args:
            exclude_emails: set of emails to skip (e.g. those with pending invites
                            created by dual-write, to avoid duplicate rows).
        """
        memberships = OrganizationMembership.objects.filter(
            organization=organization,
        ).select_related("user")

        if exclude_emails:
            memberships = memberships.exclude(user__email__in=exclude_emails)

        # Prefetch workspace memberships to avoid N+1 queries
        user_ids = [m.user_id for m in memberships]
        ws_qs = WorkspaceMembership.no_workspace_objects.filter(
            user_id__in=user_ids,
            workspace__organization=organization,
            is_active=True,
        ).select_related("workspace")
        if workspace_id:
            ws_qs = ws_qs.filter(workspace_id=workspace_id)
        # Build lookup: user_id -> list of workspace memberships
        ws_by_user = {}
        for ws_mem in ws_qs:
            ws_by_user.setdefault(ws_mem.user_id, []).append(ws_mem)

        results = []
        for mem in memberships:
            user = mem.user

            # Derive status from membership active flag
            member_status = "Deactivated" if not mem.is_active else "Active"

            row = {
                "id": str(user.id),
                "name": user.name or "",
                "email": user.email,
                "org_level": mem.level_or_legacy,
                "org_role": Level.to_org_string(mem.level_or_legacy),
                "status": member_status,
                "created_at": mem.joined_at.isoformat() if mem.joined_at else "",
                "type": "member",
            }

            # Deactivated members get no workspace role
            if not mem.is_active:
                row["ws_level"] = None
                row["ws_role"] = None
                row["workspaces"] = []
            elif workspace_id:
                # Get workspace level if workspace context
                user_ws_mems = ws_by_user.get(user.id, [])
                if user_ws_mems:
                    ws_mem = user_ws_mems[0]
                    row["ws_level"] = ws_mem.level_or_legacy
                    row["ws_role"] = Level.to_ws_string(ws_mem.level_or_legacy)
                else:
                    # Org Admin+ auto-gets workspace admin
                    if mem.level_or_legacy >= Level.ADMIN:
                        row["ws_level"] = Level.WORKSPACE_ADMIN
                        row["ws_role"] = "Workspace Admin"
                    else:
                        row["ws_level"] = None
                        row["ws_role"] = None
            else:
                # No workspace context — return ALL workspace memberships
                ws_memberships = ws_by_user.get(user.id, [])

                workspaces_list = [
                    {
                        "workspace_id": str(ws_mem.workspace_id),
                        "workspace_name": ws_mem.workspace.display_name
                        or ws_mem.workspace.name,
                        "ws_level": ws_mem.level_or_legacy,
                        "ws_role": Level.to_ws_string(ws_mem.level_or_legacy),
                    }
                    for ws_mem in ws_memberships
                ]

                # Admin+ auto-gets WS Admin in all org workspaces
                if mem.level_or_legacy >= Level.ADMIN:
                    explicit_ws_ids = {
                        str(ws_mem.workspace_id) for ws_mem in ws_memberships
                    }
                    all_org_workspaces = Workspace.objects.filter(
                        organization=organization, is_active=True
                    )
                    for ws in all_org_workspaces:
                        if str(ws.id) not in explicit_ws_ids:
                            workspaces_list.append(
                                {
                                    "workspace_id": str(ws.id),
                                    "workspace_name": ws.display_name or ws.name,
                                    "ws_level": Level.WORKSPACE_ADMIN,
                                    "ws_role": "Workspace Admin",
                                    "auto_access": True,
                                }
                            )

                row["workspaces"] = workspaces_list

                # Keep ws_level/ws_role for backward compat (highest role)
                if ws_memberships:
                    best = max(ws_memberships, key=lambda m: m.level_or_legacy)
                    row["ws_level"] = best.level_or_legacy
                    row["ws_role"] = Level.to_ws_string(best.level_or_legacy)
                elif mem.level_or_legacy >= Level.ADMIN:
                    row["ws_level"] = Level.WORKSPACE_ADMIN
                    row["ws_role"] = Level.to_ws_string(Level.WORKSPACE_ADMIN)
                else:
                    default_ws = Level.get_default_ws_level(mem.level_or_legacy)
                    row["ws_level"] = default_ws
                    row["ws_role"] = Level.to_ws_string(default_ws)

            results.append(row)

        return results

    def _get_invites(self, organization, viewer_org_level=0):
        """Return pending/expired invites as dicts."""
        invites = list(
            OrganizationInvite.objects.filter(
                organization=organization,
                status=InviteStatus.PENDING,
            )
        )

        # Pre-fetch all active workspaces for this org to avoid N+1 queries
        org_workspaces = {
            str(ws.id): ws
            for ws in Workspace.objects.filter(
                organization=organization, is_active=True
            )
        }

        invite_links = {}
        if viewer_org_level >= Level.ADMIN:
            invite_links = build_invite_links(
                [inv.target_email for inv in invites], organization
            )

        results = []
        for inv in invites:
            # Derive workspace role from invite data
            if inv.level >= Level.ADMIN:
                # Admin+ auto-gets workspace admin (same as active members)
                ws_level = Level.WORKSPACE_ADMIN
                ws_role = Level.to_ws_string(Level.WORKSPACE_ADMIN)
            elif inv.workspace_access:
                # Use the level from the first workspace entry
                ws_level = inv.workspace_access[0].get("level", Level.WORKSPACE_VIEWER)
                ws_role = Level.to_ws_string(ws_level)
            else:
                # No explicit workspace access — derive default from org level
                ws_level = Level.get_default_ws_level(inv.level)
                ws_role = Level.to_ws_string(ws_level)

            # Build workspaces list from invite's workspace_access JSON
            invite_workspaces = []
            if inv.workspace_access:
                for ws_entry in inv.workspace_access:
                    ws_id = ws_entry.get("workspace_id")
                    ws_lvl = ws_entry.get("level", Level.WORKSPACE_MEMBER)
                    ws_obj = org_workspaces.get(str(ws_id))
                    if ws_obj:
                        invite_workspaces.append(
                            {
                                "workspace_id": str(ws_id),
                                "workspace_name": ws_obj.display_name or ws_obj.name,
                                "ws_level": ws_lvl,
                                "ws_role": Level.to_ws_string(ws_lvl),
                            }
                        )

            row = {
                "id": str(inv.id),
                "name": inv.target_email.split("@")[0],
                "email": inv.target_email,
                "org_level": inv.level,
                "org_role": Level.to_org_string(inv.level),
                "ws_level": ws_level,
                "ws_role": ws_role,
                "workspaces": invite_workspaces,
                "status": inv.effective_status,  # "Pending" or "Expired"
                "created_at": inv.created_at.isoformat() if inv.created_at else "",
                "type": "invite",
            }

            if viewer_org_level >= inv.level:
                invite_link = invite_links.get(inv.target_email.lower())
                if invite_link:
                    row["invite_link"] = invite_link

            results.append(row)

        return results


class MemberRoleUpdateAPIView(APIView):
    """
    POST /accounts/organization/members/role/

    Update a member's org level and/or workspace level.
    """

    permission_classes = [
        IsAuthenticated,
        IsOrganizationAdminOrWorkspaceAdmin,
        CanManageTargetUser,
    ]

    @validated_request(
        request_serializer=MemberRoleUpdateSerializer,
        responses={200: MemberRoleUpdateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        gm = GeneralMethods()

        data = request.validated_data
        organization = resolve_org(request)

        if organization:
            from tfc.ee_gating import EEFeature, check_ee_feature

            check_ee_feature(EEFeature.CUSTOM_ROLES, org_id=str(organization.id))

        user_id = data["user_id"]

        try:
            changes = member_role_service.update_member_role(
                organization=organization,
                actor=request.user,
                target_user_id=user_id,
                org_level=data.get("org_level"),
                ws_level=data.get("ws_level"),
                workspace_id=data.get("workspace_id"),
                workspace_access=data.get("workspace_access"),
                workspace_access_provided="workspace_access" in request.data,
            )
        except member_role_service.MemberRoleUpdateError as exc:
            if exc.status_code == 403:
                return gm.forbidden_response(get_error_message(exc.code))
            return gm.bad_request(get_error_message(exc.code))

        log_audit(
            organization=organization,
            action="member.role_updated",
            scope="organization",
            target_id=user_id,
            changes=changes,
        )

        return gm.success_response(
            {
                "message": "Role updated successfully.",
                "changes": changes,
            }
        )


class MemberRemoveAPIView(APIView):
    """
    DELETE /accounts/organization/members/remove/

    Soft-deactivates OrganizationMembership and cascades to workspace
    memberships.  Signals handle Redis clear + audit log.
    """

    permission_classes = [
        IsAuthenticated,
        IsOrganizationAdminOrWorkspaceAdmin,
        CanManageTargetUser,
    ]

    @validated_request(
        request_serializer=MemberRemoveSerializer,
        responses={
            200: MemberUserMutationResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def delete(self, request):
        gm = GeneralMethods()

        organization = resolve_org(request)
        user_id = request.validated_data["user_id"]

        # Cannot remove yourself
        if str(request.user.id) == str(user_id):
            return gm.bad_request(get_error_message("CANNOT_REMOVE_SELF"))

        try:
            target_membership = OrganizationMembership.objects.get(
                user_id=user_id,
                organization=organization,
            )
        except OrganizationMembership.DoesNotExist:
            return gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))

        managed_ws_ids = _revocable_workspace_ids(organization, request.user)
        if managed_ws_ids is not None:
            return self._remove_from_managed_workspaces(
                gm, organization, user_id, managed_ws_ids
            )

        with transaction.atomic():
            # Last owner guard: the target's account and the legacy Owner
            # accounts, then the Owner membership rows, locked; whether the
            # target is an Owner is read under those locks.
            from accounts.views.workspace_management import is_last_active_owner

            target_account = User.objects.filter(id=user_id).first()
            if target_account is not None and is_last_active_owner(
                target_account, organization
            ):
                return gm.bad_request(get_error_message("LAST_OWNER_REMOVE"))

            target_user = User.objects.filter(id=user_id).first()
            if target_user is not None:
                # On the account row locked just above
                # (``is_last_active_owner``), before any invite row.
                remove_member_here_locked(organization, target_user, target_membership)
            else:
                target_membership.is_active = False
                target_membership.save(update_fields=["is_active"])
                WorkspaceMembership.objects.filter(
                    organization_membership=target_membership,
                    is_active=True,
                ).update(is_active=False)

            if target_user:
                # Invalidate session cache
                from accounts.views.workspace_management import clear_user_redis_cache

                clear_user_redis_cache(target_user.id)

        # Audit log (inline, since delete signals won't fire for soft-deactivate)
        log_audit(
            organization=organization,
            action="member.removed",
            scope="organization",
            target_id=user_id,
            changes={
                "role": target_membership.role,
                "level": target_membership.level,
            },
        )

        return gm.success_response(
            {
                "message": "Member removed from organization.",
                "user_id": str(user_id),
            }
        )

    def _remove_from_managed_workspaces(
        self, gm, organization, user_id, managed_ws_ids
    ):
        """Removal by an actor below org Admin, who administers only some
        workspaces. Only the target's memberships in those workspaces are
        turned off, and never one held at Workspace Admin. The org membership
        and any invite here are left as they are: removing someone from the
        organization takes an org Admin or Owner.
        """
        target_user = User.objects.filter(id=user_id).first()
        if target_user is None:
            return gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))

        with transaction.atomic():
            # The account row, then the membership rows, in the order every
            # member-changing path takes them, and the org membership is read
            # under that lock, so an org Admin's removal running alongside is
            # seen.
            target_membership = lock_account_and_membership(organization, target_user)
            if target_membership is None:
                return gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))
            if not target_membership.is_active:
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

            active_rows = list(
                WorkspaceMembership._base_manager.filter(
                    user_id=user_id,
                    workspace__organization=organization,
                    is_active=True,
                    deleted=False,
                ).only("workspace_id", "level", "role")
            )
            active_ws_ids = {row.workspace_id for row in active_rows}
            managed = set(managed_ws_ids)
            removed_rows = [row for row in active_rows if row.workspace_id in managed]
            removed_ws_ids = {row.workspace_id for row in removed_rows}
            if not removed_ws_ids:
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))
            # Another Workspace Admin is changed only by an org Admin or Owner.
            if any(
                row.level_or_legacy >= Level.WORKSPACE_ADMIN for row in removed_rows
            ):
                return gm.forbidden_response(
                    get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                )
            # Every org member keeps at least one workspace, as in
            # WorkspaceMemberRemoveAPIView.
            if removed_ws_ids == active_ws_ids:
                return gm.bad_request(get_error_message("CANNOT_REMOVE_LAST_WS"))

            # Turned off, not deleted, so Reactivate can turn them back on.
            WorkspaceMembership._base_manager.filter(
                user_id=user_id,
                workspace_id__in=removed_ws_ids,
                is_active=True,
                deleted=False,
            ).update(is_active=False)

            from accounts.views.workspace_management import clear_user_redis_cache

            clear_user_redis_cache(target_user.id)

        log_audit(
            organization=organization,
            action="workspace_member.removed",
            scope="workspace",
            target_id=user_id,
            changes={"workspace_ids": sorted(str(ws_id) for ws_id in removed_ws_ids)},
        )

        return gm.success_response(
            {
                "message": "Member removed from workspace.",
                "user_id": str(user_id),
            }
        )


class MemberReactivateAPIView(APIView):
    """
    POST /accounts/organization/members/reactivate/

    Re-activates a deactivated org membership and restores workspace
    memberships that were soft-deactivated during removal.  If no prior
    workspace memberships exist, the user is added to the default workspace.

    An account that is off as a whole is turned back on only when this
    organization turned it off (``User.deactivation_source``). With
    ``ACCOUNT_REACTIVATE_UNSOURCED`` on, one with no recorded source is also
    turned back on when this organization holds its only membership. One
    turned off by staff never is. Any other such account gets the
    no-deactivated-membership answer, and the only change is that an invite
    still pending for it here is cancelled; its membership stays as it is.

    Turning an organization membership back on takes an organization Admin
    or Owner of this organization (``is_org_admin_here``): it is the one way
    a membership comes back on without the person's own accept. A Workspace
    Admin below org Admin only turns back on workspace rows, in workspaces
    they administer, of a member whose organization membership is active
    (``_restore_in_managed_workspaces``).
    """

    permission_classes = [
        IsAuthenticated,
        IsOrganizationAdminOrWorkspaceAdmin,
        CanManageTargetUser,
    ]

    @validated_request(
        request_serializer=MemberRemoveSerializer,
        responses={
            200: MemberUserMutationResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        gm = GeneralMethods()

        organization = resolve_org(request)
        user_id = request.validated_data["user_id"]

        # Cannot reactivate yourself
        if str(request.user.id) == str(user_id):
            return gm.bad_request(get_error_message("CANNOT_REACTIVATE_SELF"))

        # Before anything below: its refusal paths still cancel invites,
        # which are org-level changes.
        managed_ws_ids = _revocable_workspace_ids(organization, request.user)
        if managed_ws_ids is not None:
            return self._restore_in_managed_workspaces(
                gm, organization, user_id, managed_ws_ids
            )

        # Turning an organization membership back on takes an organization
        # Admin or Owner of this organization, read on the actor's own row
        # here: the routing above reads the request's organization context,
        # which may not be the organization acted on. Anyone else gets 403
        # and nothing is written.
        if organization is None or not is_org_admin_here(request.user, organization.id):
            return gm.forbidden_response(
                get_error_message("REACTIVATE_ORG_ADMIN_REQUIRED")
            )

        try:
            # Only a current (not soft-deleted) membership can be reactivated.
            # Every exit from Pending keeps an inactive row as it is (a
            # cancel by anyone, removing a person who has not joined, an
            # expiry, an accept's cancel; ``OrganizationInvite.leave_pending``),
            # and no invite turns it on before its accept. This is the one
            # way to turn such a row on without the person's accept.
            target_membership = OrganizationMembership.all_objects.get(
                user_id=user_id,
                organization=organization,
                is_active=False,
                deleted=False,
            )
        except OrganizationMembership.DoesNotExist:
            return gm.bad_request(get_error_message("NO_DEACTIVATED_MEMBERSHIP"))

        # D2: Verify actor's level is strictly above the target's stored level
        # (prevents Admin from reactivating a former Owner)
        actor_membership = get_org_membership(request.user)
        if not actor_membership:
            return gm.forbidden_response(get_error_message("NOT_ORG_MEMBER"))
        actor_level = actor_membership.level_or_legacy
        target_level = target_membership.level_or_legacy
        if actor_level < Level.OWNER and actor_level <= target_level:
            return gm.forbidden_response(
                get_error_message("REACTIVATE_LEVEL_FORBIDDEN")
            )

        # D1: Wrap DB operations in transaction.atomic()
        with transaction.atomic():
            # Decide on the account under a lock, so a deactivation or
            # reactivation running alongside is seen.
            locked_users = User.objects.select_for_update(no_key=True)
            target_user = locked_users.filter(id=user_id).first()
            restores_account = False
            if target_user:
                pending_invites = OrganizationInvite.objects.filter(
                    organization=organization,
                    target_email__iexact=target_user.email,
                    status=InviteStatus.PENDING,
                )
                # A membership still waiting on an invite becomes active only
                # when the user accepts it.
                may_still_accept = (
                    target_user.is_active or not target_user.ever_activated
                )
                if may_still_accept and pending_invites.exists():
                    return gm.bad_request(
                        "This user has not accepted their invite yet. "
                        "They join when they accept it."
                    )
                if not target_user.is_active:
                    # A deactivated account cannot accept an invite, so one
                    # still pending for it is cancelled either way.
                    _cancel_pending_invites(pending_invites, user_id)
                    # Only the organization that turned the account off may
                    # turn it back on, or, for an account with no recorded
                    # source, the one holding its only membership when
                    # ACCOUNT_REACTIVATE_UNSOURCED is on. Otherwise the
                    # membership stays as it is, inactive, as on every exit
                    # from Pending.
                    if not _may_turn_account_back_on(target_user, organization):
                        return gm.bad_request(
                            get_error_message("NO_DEACTIVATED_MEMBERSHIP")
                        )
                    restores_account = True

            # Re-activate org membership
            target_membership.is_active = True
            target_membership.save(update_fields=["is_active"])

            # Re-activate workspace memberships that were soft-deactivated during removal.
            ws_restored = WorkspaceMembership._base_manager.filter(
                user_id=user_id,
                workspace__organization=organization,
                is_active=False,
            ).update(is_active=True)

            if ws_restored == 0:
                default_ws = Workspace.objects.filter(
                    organization=organization, is_default=True
                ).first()
                if default_ws:
                    ws_level = Level.get_default_ws_level(
                        target_membership.level_or_legacy
                    )
                    WorkspaceMembership._base_manager.update_or_create(
                        workspace=default_ws,
                        user_id=user_id,
                        defaults={
                            "role": Level.to_ws_role(ws_level),
                            "level": ws_level,
                            "organization_membership": target_membership,
                            "is_active": True,
                            "deleted": False,
                            "deleted_at": None,
                        },
                    )

            # Turn the account back on if this organization may.
            if target_user:
                if restores_account:
                    target_user.is_active = True
                    target_user.deactivation_source = None
                    target_user.save(update_fields=["is_active", "deactivation_source"])

                # Invalidate session cache
                from accounts.views.workspace_management import clear_user_redis_cache

                clear_user_redis_cache(target_user.id)

        log_audit(
            organization=organization,
            action="member.reactivated",
            scope="organization",
            target_id=user_id,
            changes={
                "role": target_membership.role,
                "level": target_membership.level,
            },
        )

        return gm.success_response(
            {
                "message": "Member reactivated.",
                "user_id": str(user_id),
            }
        )

    def _restore_in_managed_workspaces(self, gm, organization, user_id, managed_ws_ids):
        """Reactivate by an actor below org Admin, who administers only some
        workspaces. Turning an org membership or an account back on takes an
        org Admin or Owner, so this only turns back on the memberships, in
        workspaces the actor administers, of a member who is still active in
        the organization: the inverse of ``_remove_from_managed_workspaces``.
        Rows stored at Workspace Admin stay off.
        """
        target_user = User.objects.filter(id=user_id).first()
        if target_user is None:
            return gm.bad_request(get_error_message("NO_DEACTIVATED_MEMBERSHIP"))

        with transaction.atomic():
            # The account row, then the membership rows, and both are read
            # under those locks, so an org Admin's removal or a deactivation
            # running alongside is seen and not undone here.
            target_membership = lock_account_and_membership(organization, target_user)
            if target_membership is None:
                return gm.bad_request(get_error_message("NO_DEACTIVATED_MEMBERSHIP"))
            target_user.refresh_from_db(fields=["is_active"])
            if not target_membership.is_active or not target_user.is_active:
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

            inactive_rows = list(
                WorkspaceMembership._base_manager.filter(
                    user_id=user_id,
                    workspace__organization=organization,
                    workspace_id__in=managed_ws_ids,
                    is_active=False,
                    deleted=False,
                ).only("id", "level", "role")
            )
            # A Workspace Admin row stays off: only an org Admin or Owner
            # brings back a peer Workspace Admin.
            restorable_ids = [
                row.id
                for row in inactive_rows
                if row.level_or_legacy < Level.WORKSPACE_ADMIN
            ]
            if not restorable_ids:
                if inactive_rows:
                    return gm.forbidden_response(
                        get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                    )
                return gm.bad_request(get_error_message("NO_DEACTIVATED_MEMBERSHIP"))
            restored = WorkspaceMembership._base_manager.filter(
                id__in=restorable_ids
            ).update(is_active=True)

            from accounts.views.workspace_management import clear_user_redis_cache

            clear_user_redis_cache(target_user.id)

        log_audit(
            organization=organization,
            action="workspace_member.reactivated",
            scope="workspace",
            target_id=user_id,
            changes={"restored_workspaces": restored},
        )

        return gm.success_response(
            {
                "message": "Member reactivated.",
                "user_id": str(user_id),
            }
        )


# =====================================================================
# Workspace-scoped member endpoints
# =====================================================================


class WorkspaceMemberListAPIView(APIView):
    """
    GET /accounts/workspace/<workspace_id>/members/

    Returns members of a specific workspace.
    Org Admin+ users who auto-access are included with derived WS Admin role.
    """

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=WorkspaceMemberListRequestSerializer,
        responses={
            200: WorkspaceMemberListResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, workspace_id):
        gm = GeneralMethods()
        organization = resolve_org(request)
        if not organization:
            return gm.bad_request(get_error_message("USER_NOT_IN_ORG"))

        try:
            workspace = Workspace.objects.get(
                id=workspace_id, organization=organization, is_active=True
            )
        except Workspace.DoesNotExist:
            return gm.bad_request(get_error_message("WORKSPACE_NOT_FOUND"))

        org_membership = get_org_membership(request.user)
        org_level = org_membership.level_or_legacy if org_membership else 0
        if org_level < Level.ADMIN:
            ws_level = get_effective_workspace_level(request.user, workspace_id)
            if ws_level is None or ws_level < Level.WORKSPACE_ADMIN:
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

        params = request.validated_query_data
        page_data = list_workspace_members(
            workspace=workspace,
            organization=organization,
            search=params.get("search", ""),
            filter_status=params.get("filter_status", []),
            filter_role=params.get("filter_role", []),
            sort=params.get("sort", "-created_at"),
            page=params.get("page", 1),
            limit=params.get("limit", 20),
            viewer_org_level=org_level,
        )
        return gm.success_response(page_data)


class WorkspaceMemberRoleUpdateAPIView(APIView):
    """
    POST /accounts/workspace/<workspace_id>/members/role/

    Update a member's workspace role.
    """

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=WorkspaceMemberRoleUpdateSerializer,
        responses={
            200: WorkspaceMemberRoleUpdateResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, workspace_id):
        gm = GeneralMethods()
        organization = resolve_org(request)
        if not organization:
            return gm.bad_request(get_error_message("USER_NOT_IN_ORG"))

        from tfc.ee_gating import EEFeature, check_ee_feature

        check_ee_feature(EEFeature.CUSTOM_ROLES, org_id=str(organization.id))

        # Verify workspace
        try:
            workspace = Workspace.objects.get(
                id=workspace_id, organization=organization, is_active=True
            )
        except Workspace.DoesNotExist:
            return gm.bad_request(get_error_message("WORKSPACE_NOT_FOUND"))

        # Permission: must be WS Admin or Org Admin+
        org_membership = get_org_membership(request.user)
        org_level = org_membership.level_or_legacy if org_membership else 0
        if org_level < Level.ADMIN:
            actor_ws_level = get_effective_workspace_level(request.user, workspace_id)
            if actor_ws_level is None or actor_ws_level < Level.WORKSPACE_ADMIN:
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

        data = request.validated_data
        user_id = data["user_id"]
        new_ws_level = data["ws_level"]

        # Cannot modify Org Admin+ workspace roles (they auto-have WS Admin)
        target_org_membership = OrganizationMembership.objects.filter(
            user_id=user_id, organization=organization
        ).first()
        if (
            target_org_membership
            and target_org_membership.level_or_legacy >= Level.ADMIN
        ):
            return gm.bad_request(get_error_message("WS_ROLE_MODIFY_ORG_ADMIN"))

        try:
            ws_membership = WorkspaceMembership.no_workspace_objects.get(
                workspace=workspace, user_id=user_id, is_active=True
            )
        except WorkspaceMembership.DoesNotExist:
            return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

        # B2 fix: Verify actor's workspace level is strictly above target's
        target_ws_level = ws_membership.level_or_legacy
        if org_level < Level.ADMIN:
            actor_ws_level = get_effective_workspace_level(request.user, workspace_id)
            if actor_ws_level is None or actor_ws_level <= target_ws_level:
                return gm.forbidden_response(
                    get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                )
            # Issue 9 fix: prevent non-Org-Admin from setting level >= their own
            if new_ws_level >= actor_ws_level:
                return gm.forbidden_response(
                    get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
                )

        old_level = ws_membership.level_or_legacy
        ws_membership.level = new_ws_level
        ws_membership.role = Level.to_ws_role(new_ws_level)
        ws_membership.save(update_fields=["level", "role"])

        log_audit(
            organization=organization,
            action="workspace_member.role_updated",
            scope="workspace",
            target_id=user_id,
            changes={
                "workspace_id": str(workspace_id),
                "ws_level": {"old": old_level, "new": new_ws_level},
            },
        )

        return gm.success_response(
            {
                "message": "Workspace role updated successfully.",
                "user_id": str(user_id),
                "ws_level": new_ws_level,
                "ws_role": Level.to_ws_string(new_ws_level),
            }
        )


class WorkspaceMemberRemoveAPIView(APIView):
    """
    DELETE /accounts/workspace/<workspace_id>/members/remove/

    Remove a member from a workspace only (keeps org membership).
    """

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=WorkspaceMemberRemoveSerializer,
        responses={
            200: MemberUserMutationResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def delete(self, request, workspace_id):
        gm = GeneralMethods()
        organization = resolve_org(request)
        if not organization:
            return gm.bad_request(get_error_message("USER_NOT_IN_ORG"))

        # Verify workspace
        try:
            workspace = Workspace.objects.get(
                id=workspace_id, organization=organization, is_active=True
            )
        except Workspace.DoesNotExist:
            return gm.bad_request(get_error_message("WORKSPACE_NOT_FOUND"))

        # Permission: must be WS Admin or Org Admin+
        org_membership = get_org_membership(request.user)
        org_level = org_membership.level_or_legacy if org_membership else 0
        if org_level < Level.ADMIN:
            actor_ws_level = get_effective_workspace_level(request.user, workspace_id)
            if actor_ws_level is None or actor_ws_level < Level.WORKSPACE_ADMIN:
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

        user_id = request.validated_data["user_id"]

        # Cannot remove yourself
        if str(request.user.id) == str(user_id):
            return gm.bad_request(get_error_message("CANNOT_REMOVE_SELF_FROM_WS"))

        # Cannot remove Org Admin+ (they auto-access all workspaces)
        target_org_membership = OrganizationMembership.objects.filter(
            user_id=user_id, organization=organization
        ).first()
        if (
            target_org_membership
            and target_org_membership.level_or_legacy >= Level.ADMIN
        ):
            return gm.bad_request(get_error_message("CANNOT_REMOVE_ORG_ADMIN_FROM_WS"))

        try:
            ws_membership = WorkspaceMembership.no_workspace_objects.get(
                workspace=workspace, user_id=user_id, is_active=True
            )
        except WorkspaceMembership.DoesNotExist:
            return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

        # Below org Admin, another Workspace Admin of this workspace stays.
        if (
            org_level < Level.ADMIN
            and ws_membership.level_or_legacy >= Level.WORKSPACE_ADMIN
        ):
            return gm.forbidden_response(get_error_message("WS_ROLE_MODIFY_FORBIDDEN"))

        # Block removal if this is the user's last workspace in the org.
        # Every org member must have at least one workspace.
        # Use no_workspace_objects to count across ALL workspaces (not just current).
        active_ws_count = WorkspaceMembership.no_workspace_objects.filter(
            user_id=user_id,
            workspace__organization=organization,
            is_active=True,
        ).count()
        if active_ws_count <= 1:
            return gm.bad_request(get_error_message("CANNOT_REMOVE_LAST_WS"))

        ws_membership.delete()

        log_audit(
            organization=organization,
            action="workspace_member.removed",
            scope="workspace",
            target_id=user_id,
            changes={"workspace_id": str(workspace_id)},
        )

        return gm.success_response(
            {
                "message": "Member removed from workspace.",
                "user_id": str(user_id),
            }
        )
