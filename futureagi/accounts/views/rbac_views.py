"""
New RBAC API views.

These run alongside the old endpoints during transition.
Old endpoints remain untouched until Phase 4 cutover.
"""

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import MemberWorkspaceAuthentication
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership, org_admin_q
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import (
    MemberWorkspaceScope,
    RefuseOrgApiKeyChanges,
)
from accounts.serializers.contracts import ACCOUNTS_ERROR_RESPONSES
from accounts.serializers.rbac import (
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
from accounts.services.invite_grants import (
    INVITE_CANCEL,
    INVITE_RESEND,
    InviteGrantRefused,
    check_pending_invite_grant,
    invite_workspace_levels,
)
from accounts.services.member_role_service import _revocable_workspace_ids
from accounts.services.workspace_members import list_workspace_members
from accounts.utils import (
    build_invite_links,
    existing_member_access_will_change,
    generate_password,
    lock_account_and_membership,
    removed_membership_refusal,
    resolve_org,
    send_invite_email,
)
from tfc.constants.levels import Level
from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    CanManageTargetUser,
    IsOrganizationAdmin,
    IsOrganizationAdminOrWorkspaceAdmin,
    _is_workspace_bound_key,
    bound_key_names_other_workspace,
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


def _drop_waiting_membership(user, organization):
    """Soft-delete a membership here that was still waiting on an invite.

    The membership model has no accepted flag: an inactive, not deleted
    membership with an invite pending here is one the user has not accepted.
    Once that invite is cancelled the membership goes too, so a later invite
    asks the user to accept again instead of restoring it as a removed
    member.

    The membership in the account's own organization is never one of these:
    the user joined it, and every deactivate path acts on that organization.
    It is kept, so Reactivate there can still restore it.
    """
    if user.organization_id == organization.id:
        return
    now = timezone.now()
    OrganizationMembership._base_manager.filter(
        user=user,
        organization=organization,
        is_active=False,
        deleted=False,
    ).update(deleted=True, deleted_at=now)
    WorkspaceMembership._base_manager.filter(
        user=user,
        workspace__organization=organization,
        is_active=False,
        deleted=False,
    ).update(deleted=True, deleted_at=now)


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


def _membership_removed(account, organization, email):
    """Whether ``account``'s membership in ``organization`` was removed or
    turned off, so that only Reactivate or an organization Admin brings it back.

    Only this organization's rows decide. An inactive membership here that
    still has an invite pending from this organization, expired or not, is a
    pending invite, whatever the account does elsewhere. An account that has
    never been active and was only invited, its invite pending or expired, is
    not a removed member either.
    """
    if (
        removed_membership_refusal(account, organization, email)
        != "INVITE_MEMBERSHIP_REMOVED"
    ):
        return False
    waiting_row = OrganizationMembership.all_objects.filter(
        user=account, organization=organization, deleted=False, is_active=False
    ).exists()
    if not waiting_row:
        return True
    return not OrganizationInvite.objects.filter(
        organization=organization,
        target_email__iexact=email,
        status=InviteStatus.PENDING,
    ).exists()


def _still_a_member(organization, account):
    """Whether ``account`` is still an active member of ``organization``, read
    under the account lock (the account row, then its membership row)."""
    membership = lock_account_and_membership(organization, account)
    return membership is not None and membership.is_active and not membership.deleted


class InviteCreateAPIView(APIView):
    """
    POST /accounts/organization/invite/

    Create invites for one or more email addresses.
    Also dual-writes to legacy User/membership records for backward compat.
    """

    permission_classes = [
        IsAuthenticated,
        RefuseOrgApiKeyChanges,
        IsOrganizationAdminOrWorkspaceAdmin,
    ]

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
            if bound_key_names_other_workspace(request, ws_id):
                return gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
            # Verify workspace belongs to org
            if not Workspace.objects.filter(
                id=ws_id, organization=organization
            ).exists():
                return gm.bad_request(get_error_message("WS_NOT_IN_ORG"))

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
        emails = [e.lower().strip() for e in data["emails"]]

        for email in emails:
            if email == user.email.lower():
                return gm.bad_request(get_error_message("CANNOT_INVITE_SELF"))

        # A deactivated account gets no invite, membership or link: it comes
        # back only through Reactivate. The whole request is refused before
        # any write, with an answer that does not say why.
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

        # Below org Admin, an address whose membership here was removed or
        # turned off is refused: it comes back only through Reactivate or an
        # organization Admin's invite. The whole request is refused before any
        # write, and each address is checked again under its account lock.
        if actor_level < Level.ADMIN:
            invited_accounts = User.objects.annotate(email_lower=Lower("email")).filter(
                email_lower__in=emails
            )
            for account in invited_accounts:
                if _membership_removed(account, organization, account.email):
                    logger.info(
                        "invite_refused_removed_membership",
                        user_id=str(account.id),
                    )
                    return gm.forbidden_response(
                        get_error_message("INVITE_MEMBERSHIP_REMOVED")
                    )

        # The upsert below replaces a pending invite's workspace access. Below
        # org Admin, the actor may only do that when every workspace already on
        # the invite is one they administer; otherwise nothing is written.
        if actor_level < Level.ADMIN:
            managed_ids = _revocable_workspace_ids(organization, user) or set()
            managed = {str(ws_id) for ws_id in managed_ids}
            pending_invites = OrganizationInvite.objects.annotate(
                email_lower=Lower("target_email")
            ).filter(
                organization=organization,
                email_lower__in=emails,
                status=InviteStatus.PENDING,
            )
            for pending in pending_invites:
                for ws_entry in pending.workspace_access or []:
                    ws_id = ws_entry.get("workspace_id")
                    if ws_id and str(ws_id) not in managed:
                        return gm.forbidden_response(
                            get_error_message("INVITE_WS_ACCESS_FORBIDDEN")
                        )

        created_invites = []
        already_members = []

        for email in emails:
            # Ids for the failure log lines below, which never name the address.
            existing_user = None
            invite_id = None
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
                            if actor_level < Level.ADMIN and not _still_a_member(
                                organization, existing_user
                            ):
                                # Removed since the read above: below org
                                # Admin, nothing brings the membership back.
                                logger.info(
                                    "invite_skipped_removed_membership",
                                    user_id=str(existing_user.id),
                                )
                                continue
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
                    if actor_level < Level.ADMIN and existing_user is not None:
                        # Checked again under the account lock: a membership
                        # removed since the check above gets no invite here.
                        lock_account_and_membership(organization, existing_user)
                        locked_user = User.objects.get(pk=existing_user.pk)
                        if _membership_removed(locked_user, organization, email):
                            logger.info(
                                "invite_skipped_removed_membership",
                                user_id=str(existing_user.id),
                            )
                            continue
                    # Read before the upsert below: an invite already pending
                    # here means this call re-sends it, not a return.
                    awaiting_accept = OrganizationInvite.objects.filter(
                        organization=organization,
                        target_email=email,
                        status=InviteStatus.PENDING,
                    ).exists()
                    invite, created = OrganizationInvite.objects.update_or_create(
                        organization=organization,
                        target_email=email,
                        status=InviteStatus.PENDING,
                        defaults={
                            "level": target_org_level,
                            "workspace_access": workspace_access,
                            "invited_by": user,
                        },
                    )
                    if not created:
                        # Re-invite: the new email gets a full validity period.
                        invite.refresh_expiration()
                    invite_id = invite.id

                    self._dual_write_legacy(
                        email,
                        organization,
                        user,
                        target_org_level,
                        workspace_access,
                        awaiting_accept=awaiting_accept,
                    )

                    existing = User.objects.filter(email=email).first()
                    # Accept only when this invite activated the membership.
                    # A first invite of a user from another org stays pending
                    # until they accept; marking it accepted here would hide
                    # the invite while the membership is still inactive.
                    if (
                        existing
                        and existing.is_active
                        and OrganizationMembership.all_objects.filter(
                            user=existing,
                            organization=organization,
                            is_active=True,
                            deleted=False,
                        ).exists()
                    ):
                        invite.status = InviteStatus.ACCEPTED
                        invite.accepted_by = existing
                        invite.save(update_fields=["status", "accepted_by"])

                    send_invite_email(email, organization, user)

                    log_audit(
                        organization=organization,
                        action="member.invited",
                        scope="organization",
                        target_id=invite_id,
                        changes={
                            "email": email,
                            "level": target_org_level,
                            "workspace_access": workspace_access,
                        },
                    )

                    created_invites.append(email)

            except IntegrityError:
                logger.error(
                    "invite_integrity_error",
                    invite_id=str(invite_id) if invite_id else None,
                    user_id=str(existing_user.id) if existing_user else None,
                )
            except Exception as e:  # noqa: BLE001 - per-invite boundary; class only
                # Database errors can repeat the address, so log the failure
                # class only, without the exception text or traceback.
                logger.error(
                    "invite_unexpected_error",
                    invite_id=str(invite_id) if invite_id else None,
                    user_id=str(existing_user.id) if existing_user else None,
                    error_type=type(e).__name__,
                )

        result = {"invited": created_invites}
        if already_members:
            result["already_members"] = already_members
        # Saves the admin a round trip to the members list, which is the only
        # other place the link is exposed.
        links = build_invite_links(created_invites)
        if links:
            result["invites"] = [
                {"email": email, "invite_link": links[email.lower()]}
                for email in created_invites
                if email.lower() in links
            ]
        return gm.success_response(result)

    def _dual_write_legacy(
        self,
        email,
        organization,
        inviter,
        org_level,
        workspace_access,
        awaiting_accept=False,
    ):
        """
        Create/update User + OrganizationMembership + WorkspaceMembership
        using old fields so old endpoints still work during transition.
        """
        org_role_string = Level.to_org_string(org_level)

        existing_user = User.objects.filter(email=email).first()
        if existing_user:
            # Multi-org support: users can belong to multiple organizations
            # OrganizationMembership table handles multi-org relationships

            # Use all_objects to include soft-deleted rows — BaseModel soft-delete
            # leaves the DB row (and unique constraint) intact, so objects.update_or_create
            # would hit an IntegrityError for previously-removed members.
            # E1: For first-time invites of inactive users (no existing membership),
            # keep is_active=False so they go through the invite-accept flow.
            # Re-invites of an existing membership follow the rules in the
            # else-branch below.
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
                # A user who has never had a membership here stays inactive,
                # even if their account is active in another org. Their
                # membership becomes active when they accept the invite. A
                # membership still waiting on an earlier invite keeps waiting,
                # whatever the account's state, so a resend never turns it on.
                membership_active = (
                    existing_membership is not None and not awaiting_accept
                )
                if existing_user.is_active:
                    # For an account that is active elsewhere, only a member
                    # who was removed from this org comes back at once. A
                    # membership still waiting on an earlier invite, or one
                    # whose invite was cancelled, waits for the user to accept.
                    membership_active = (
                        existing_membership is not None
                        and not existing_membership.deleted
                        and not awaiting_accept
                    )
                OrganizationMembership.all_objects.update_or_create(
                    user=existing_user,
                    organization=organization,
                    defaults={
                        "role": org_role_string,
                        "level": org_level,
                        "invited_by": inviter,
                        "is_active": membership_active,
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

    permission_classes = [
        IsAuthenticated,
        RefuseOrgApiKeyChanges,
        IsOrganizationAdminOrWorkspaceAdmin,
    ]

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
        if actor_membership and actor_membership.level_or_legacy < Level.ADMIN:
            if not _actor_manages_invite_workspaces(request.user, invite):
                return gm.forbidden_response(
                    get_error_message("INVITE_RESEND_WS_FORBIDDEN")
                )

        # Before any write, the expiry included: the level the invite will
        # offer, and its workspaces, must be ones this actor may offer.
        new_org_level = request.validated_data.get("org_level")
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

        invite.refresh_expiration()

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

    permission_classes = [
        IsAuthenticated,
        RefuseOrgApiKeyChanges,
        IsOrganizationAdminOrWorkspaceAdmin,
    ]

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

        invite.status = InviteStatus.CANCELLED
        invite.save(update_fields=["status"])

        # Clean up dual-write artifacts: soft-delete the OrganizationMembership
        # and WorkspaceMembership records created during invite for users who
        # never activated their account.
        # BUG-4 fix: soft-delete (not just deactivate) so cancelled invites
        # don't linger as "Deactivated" entries in the member list.
        # A deactivated account (inactive after having been active) keeps its
        # memberships here when this organization turned it off or is its own
        # organization, so Reactivate can still restore them. Otherwise its
        # membership here was still waiting on this invite and goes with it.
        try:
            user = User.objects.get(email__iexact=invite.target_email)
            if not user.is_active and not user.ever_activated:
                now = timezone.now()
                # Use _base_manager to bypass soft-delete and workspace filtering
                OrganizationMembership._base_manager.filter(
                    user=user,
                    organization=organization,
                ).update(is_active=False, deleted=True, deleted_at=now)
                WorkspaceMembership._base_manager.filter(
                    user=user,
                    workspace__organization=organization,
                ).update(is_active=False, deleted=True, deleted_at=now)
            elif user.is_active:
                # An account active in another org that never accepted this
                # invite: its waiting membership goes too, so a later invite
                # asks again instead of restoring it.
                OrganizationMembership._base_manager.filter(
                    user=user,
                    organization=organization,
                    is_active=False,
                    deleted=False,
                ).update(deleted=True, deleted_at=timezone.now())
            elif user.deactivation_source != str(organization.id):
                _drop_waiting_membership(user, organization)
        except User.DoesNotExist:
            pass

        log_audit(
            organization=organization,
            action="invite.cancelled",
            scope="organization",
            target_id=invite.id,
            changes={"email": invite.target_email},
        )

        return gm.success_response({"message": "Invite cancelled."})


# =====================================================================
# Member management endpoints
# =====================================================================


class MemberListAPIView(APIView):
    """
    GET /accounts/organization/members/

    Returns UNION of active members + pending/expired invites.
    Status is derived at query time (Active / Pending / Expired).
    """

    authentication_classes = [MemberWorkspaceAuthentication]
    permission_classes = [IsAuthenticated, MemberWorkspaceScope, IsOrganizationAdmin]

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

        # Org-level member list returns full workspace memberships;
        # workspace_id is NOT used here (it's only for workspace-scoped endpoints).
        # A workspace-bound key sees only its own workspace's members and their
        # memberships in that workspace.
        own_workspace_id = (
            str(request.org_api_key.workspace_id)
            if _is_workspace_bound_key(request)
            else None
        )

        viewer_membership = get_org_membership(request.user)
        viewer_org_level = viewer_membership.level_or_legacy if viewer_membership else 0

        # Build pending/expired invites
        invites = self._get_invites(organization, viewer_org_level)
        if own_workspace_id:
            invites = [
                inv
                for inv in invites
                if inv["org_level"] >= Level.ADMIN
                or any(w["workspace_id"] == own_workspace_id for w in inv["workspaces"])
            ]

        # Collect emails with pending invites so we can deduplicate
        invited_emails = {inv["email"] for inv in invites}

        # Build active members queryset, excluding those with pending invites
        # (dual-write creates both an OrganizationMembership and an
        # OrganizationInvite — the invite represents the true state)
        members = self._get_members(
            organization,
            workspace_id=None,
            exclude_emails=invited_emails,
            limit_workspace_id=own_workspace_id,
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

    def _get_members(
        self,
        organization,
        workspace_id=None,
        exclude_emails=None,
        limit_workspace_id=None,
    ):
        """Return org members (active and deactivated) as dicts.

        Args:
            exclude_emails: set of emails to skip (e.g. those with pending invites
                            created by dual-write, to avoid duplicate rows).
            limit_workspace_id: when set, only members of that workspace (and the
                            organization Admins with access to it) are returned,
                            with their memberships in that workspace only.
        """
        memberships = OrganizationMembership.objects.filter(
            organization=organization,
        ).select_related("user")
        if limit_workspace_id:
            in_workspace = WorkspaceMembership.no_workspace_objects.filter(
                workspace_id=limit_workspace_id, is_active=True
            ).values("user_id")
            memberships = memberships.filter(
                Q(user_id__in=in_workspace) | (org_admin_q() & Q(is_active=True))
            )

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
        if limit_workspace_id:
            ws_qs = ws_qs.filter(workspace_id=limit_workspace_id)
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
                    if limit_workspace_id:
                        all_org_workspaces = all_org_workspaces.filter(
                            pk=limit_workspace_id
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

        invite_links = build_invite_links([inv.target_email for inv in invites])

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
        RefuseOrgApiKeyChanges,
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
        RefuseOrgApiKeyChanges,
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

            # The membership row, after the account rows, FOR UPDATE and read
            # under that lock. A write that re-checks this member's access
            # under the row FOR SHARE either commits first or reads the
            # removal (tracer ``write_access_under_lock``).
            locked_membership = (
                OrganizationMembership.no_workspace_objects.select_for_update()
                .filter(pk=target_membership.pk)
                .first()
            )
            if locked_membership is None:
                return gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))
            target_membership = locked_membership

            was_active = target_membership.is_active
            target_user = User.objects.filter(id=user_id).first()
            pending_invites = (
                OrganizationInvite.objects.filter(
                    organization=organization,
                    target_email__iexact=target_user.email,
                    status=InviteStatus.PENDING,
                )
                if target_user
                else OrganizationInvite.objects.none()
            )

            if not was_active and pending_invites.exists():
                # This person has not joined yet, so removing them cancels
                # the invite, as InviteCancelAPIView does: the invite is
                # cancelled and the waiting org and workspace memberships are
                # soft-deleted. A later invite waits for the user to accept.
                pending_invites.update(status=InviteStatus.CANCELLED)
                now = timezone.now()
                OrganizationMembership._base_manager.filter(
                    pk=target_membership.pk
                ).update(is_active=False, deleted=True, deleted_at=now)
                WorkspaceMembership._base_manager.filter(
                    user=target_user,
                    workspace__organization=organization,
                ).update(is_active=False, deleted=True, deleted_at=now)
            else:
                # Soft-deactivate org membership (row preserved for audit trail
                # and future re-invite via update_or_create).
                target_membership.is_active = False
                target_membership.save(update_fields=["is_active"])

                # Soft-deactivate workspace memberships linked via org_membership FK
                WorkspaceMembership.objects.filter(
                    organization_membership=target_membership,
                    is_active=True,
                ).update(is_active=False)

                # Also deactivate ws memberships not linked via org_membership FK
                # (covers legacy rows where organization_membership was never set)
                if target_user:
                    WorkspaceMembership.objects.filter(
                        user=target_user,
                        workspace__organization=organization,
                        is_active=True,
                    ).update(is_active=False)

                # Removal ends any invite still open for this person here, so
                # a later invite starts fresh and brings a removed member back.
                pending_invites.update(status=InviteStatus.CANCELLED)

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
    still pending for it here is cancelled, along with the membership that
    was waiting on it.
    """

    permission_classes = [
        IsAuthenticated,
        RefuseOrgApiKeyChanges,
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

        # Before anything below: its refusal paths still cancel invites and
        # drop waiting memberships, which are org-level changes.
        managed_ws_ids = _revocable_workspace_ids(organization, request.user)
        if managed_ws_ids is not None:
            return self._restore_in_managed_workspaces(
                gm, organization, user_id, managed_ws_ids
            )

        try:
            # Only a current (not soft-deleted) membership can be reactivated.
            # A cancelled invite soft-deletes its waiting membership; that
            # user joins through a new invite and their accept.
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
                    cancelled = _cancel_pending_invites(pending_invites, user_id)
                    # Only the organization that turned the account off may
                    # turn it back on, or, for an account with no recorded
                    # source, the one holding its only membership when
                    # ACCOUNT_REACTIVATE_UNSOURCED is on. Otherwise the
                    # membership stays as it is, unless it was still waiting
                    # on the invite just cancelled: then it goes too, as
                    # InviteCancelAPIView does. The account's own
                    # organization keeps it.
                    if not _may_turn_account_back_on(target_user, organization):
                        if cancelled:
                            _drop_waiting_membership(target_user, organization)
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

    authentication_classes = [MemberWorkspaceAuthentication]
    permission_classes = [IsAuthenticated, MemberWorkspaceScope]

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

    authentication_classes = [MemberWorkspaceAuthentication]
    permission_classes = [IsAuthenticated, MemberWorkspaceScope, RefuseOrgApiKeyChanges]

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

        target_user = User.objects.filter(pk=user_id).first()
        if target_user is None:
            return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

        with transaction.atomic():
            # The target's account row, then its membership rows, in the order
            # the other member-changing paths take them. Every decision below
            # reads the target after these locks, so a concurrent promotion or
            # removal is seen before the role is written.
            target_org_membership = lock_account_and_membership(
                organization, target_user
            )
            list(
                WorkspaceMembership.no_workspace_objects.select_for_update(
                    of=("self",)
                )
                .filter(
                    user_id=user_id,
                    workspace__organization=organization,
                    is_active=True,
                )
                .order_by("pk")
            )

            # Cannot modify Org Admin+ workspace roles (they auto-have WS Admin)
            if (
                target_org_membership is not None
                and target_org_membership.level_or_legacy >= Level.ADMIN
            ):
                return gm.bad_request(get_error_message("WS_ROLE_MODIFY_ORG_ADMIN"))

            try:
                ws_membership = WorkspaceMembership.no_workspace_objects.get(
                    workspace=workspace, user_id=user_id, is_active=True
                )
            except WorkspaceMembership.DoesNotExist:
                return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

            # The actor's workspace level must be strictly above the target's.
            target_ws_level = ws_membership.level_or_legacy
            if org_level < Level.ADMIN:
                actor_ws_level = get_effective_workspace_level(
                    request.user, workspace_id
                )
                if actor_ws_level is None or actor_ws_level <= target_ws_level:
                    return gm.forbidden_response(
                        get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                    )
                # Below org Admin, no role at or above the actor's own.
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

    authentication_classes = [MemberWorkspaceAuthentication]
    permission_classes = [IsAuthenticated, MemberWorkspaceScope, RefuseOrgApiKeyChanges]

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

        target_user = User.objects.filter(pk=user_id).first()
        if target_user is None:
            return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

        with transaction.atomic():
            # The target's account row, then all of its workspace membership
            # rows in this organization, so two removals of the same member in
            # different workspaces wait on each other and the second counts
            # what the first left.
            target_org_membership = lock_account_and_membership(
                organization, target_user
            )
            active_rows = list(
                WorkspaceMembership.no_workspace_objects.select_for_update(
                    of=("self",)
                )
                .filter(
                    user_id=user_id,
                    workspace__organization=organization,
                    is_active=True,
                )
                .order_by("pk")
            )

            # Cannot remove Org Admin+ (they auto-access all workspaces)
            if (
                target_org_membership is not None
                and target_org_membership.level_or_legacy >= Level.ADMIN
            ):
                return gm.bad_request(
                    get_error_message("CANNOT_REMOVE_ORG_ADMIN_FROM_WS")
                )

            ws_membership = next(
                (row for row in active_rows if row.workspace_id == workspace.pk), None
            )
            if ws_membership is None:
                return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

            # Below org Admin, another Workspace Admin of this workspace stays.
            if (
                org_level < Level.ADMIN
                and ws_membership.level_or_legacy >= Level.WORKSPACE_ADMIN
            ):
                return gm.forbidden_response(
                    get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                )

            # Every org member keeps at least one workspace, counted across all
            # of them under the locks above.
            if len(active_rows) <= 1:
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
