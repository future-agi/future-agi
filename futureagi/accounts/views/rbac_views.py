"""
New RBAC API views.

These run alongside the old endpoints during transition.
Old endpoints remain untouched until Phase 4 cutover.
"""

from collections.abc import Mapping

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import RefuseOrgApiKeyChanges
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
from accounts.services.hard_erase_issuance_entry import request_issuance_entry
from accounts.services.identity_issuance import issue_membership
from accounts.services.invite_grants import (
    INVITE_CANCEL,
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
    resolve_org,
    send_invite_email,
)
from tfc.constants.levels import Level
from tfc.permissions.rbac import (
    BOUND_KEY_OTHER_WORKSPACE,
    CanManageTargetUser,
    IsOrganizationAdmin,
    IsOrganizationAdminOrWorkspaceAdmin,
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


def _actor_outranks_invitee(actor_level, invite, organization):
    """Member removal's rank rule for a pending invite: an Owner acts on any
    invite, anyone else only on one strictly below them, and only when the
    not-yet-active account it names is ranked below them too."""
    from accounts.services.offboarding import actor_outranks

    if actor_level >= Level.OWNER:
        return True
    if actor_level <= (invite.level or 0):
        return False
    invitee = User.objects.filter(
        email__iexact=invite.target_email, is_active=False
    ).first()
    return invitee is None or actor_outranks(
        Level.to_org_string(actor_level), invitee, organization
    )


# =====================================================================
# Invite endpoints
# =====================================================================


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
    @request_issuance_entry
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

        # Before any write: inviting someone already known here may restore or
        # rewrite their access only when the actor outranks them.
        for email in emails:
            refusal = self._reinvite_refusal(
                email, organization, user, actor_level, workspace_access
            )
            if refusal:
                return gm.forbidden_response(get_error_message(refusal))

        created_invites = []
        already_members = []
        delivery_failed = []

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
                            self._dual_write_legacy(
                                email,
                                organization,
                                user,
                                target_org_level,
                                workspace_access,
                            )
                        if access_will_change:
                            if send_invite_email(email, organization, user) is False:
                                delivery_failed.append(email)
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

                    if send_invite_email(email, organization, user) is False:
                        delivery_failed.append(email)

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
        if delivery_failed:
            result["delivery_failed"] = delivery_failed
        if already_members:
            result["already_members"] = already_members
        # Saves the admin a round trip to the members list, which is the only
        # other place the link is exposed.
        links = build_invite_links(created_invites, organization=organization)
        if links:
            result["invites"] = [
                {"email": email, "invite_link": links[email.lower()]}
                for email in created_invites
                if email.lower() in links
            ]
        return gm.success_response(result)

    @staticmethod
    def _reinvite_refusal(email, organization, actor, actor_level, workspace_access):
        """The refusal code for re-inviting ``email``, or None.

        A removed or deactivated member comes back only under
        MemberReactivateAPIView's rule, and an existing or removed workspace
        seat is restored or changes level only under
        WorkspaceMemberRoleUpdateAPIView's.
        """
        from accounts.services.offboarding import (
            actor_outranks,
            actor_outranks_in_workspace,
        )

        existing_user = User.objects.filter(email=email).first()
        if existing_user is None:
            return None
        actor_role = Level.to_org_string(actor_level)
        membership = OrganizationMembership.all_objects.filter(
            user=existing_user, organization=organization
        ).first()
        if (
            membership is not None
            and not (membership.is_active and not membership.deleted)
            and not actor_outranks(actor_role, existing_user, organization)
        ):
            return "REACTIVATE_LEVEL_FORBIDDEN"
        for ws_entry in workspace_access:
            seat = (
                WorkspaceMembership._base_manager.filter(
                    workspace_id=ws_entry.get("workspace_id"),
                    user=existing_user,
                )
                .select_related("workspace__organization")
                .first()
            )
            if (
                seat is not None
                and (
                    seat.deleted
                    or seat.effective_level
                    != ws_entry.get("level", Level.WORKSPACE_VIEWER)
                )
                and not actor_outranks_in_workspace(
                    actor_role, actor, existing_user, seat.workspace
                )
            ):
                return "WS_ROLE_MODIFY_FORBIDDEN"
        return None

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
                    "removed_at": None,
                }
                if org_level > existing_membership.level_or_legacy:
                    update_fields["role"] = org_role_string
                    update_fields["level"] = org_level
                OrganizationMembership.all_objects.filter(
                    pk=existing_membership.pk
                ).update(**update_fields)
            else:
                # Existing inactive membership (deactivated or cancelled) →
                # always reactivate so the user can log in instead of being
                # stuck with requires_org_setup=True.
                # Brand-new membership for an inactive user → keep False so
                # they go through the invite-accept flow first.
                membership_active = (
                    True if existing_membership is not None else existing_user.is_active
                )
                issue_membership(
                    OrganizationMembership.all_objects,
                    "update_or_create",
                    user=existing_user,
                    organization=organization,
                    defaults={
                        "role": org_role_string,
                        "level": org_level,
                        "invited_by": inviter,
                        "is_active": membership_active,
                        "deleted": False,
                        "deleted_at": None,
                        "removed_at": None,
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
            # The through-row below is the invited_organizations membership.
            issue_membership(
                OrganizationMembership.all_objects,
                "update_or_create",
                user=target_user,
                organization=organization,
                defaults={
                    "role": org_role_string,
                    "level": org_level,
                    "invited_by": inviter,
                    "is_active": False,  # Stays False until invite is accepted
                    "deleted": False,
                    "deleted_at": None,
                    "removed_at": None,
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
    @transaction.atomic
    @request_issuance_entry
    def post(self, request):
        gm = GeneralMethods()
        organization = resolve_org(request)
        data = request.validated_data
        try:
            invite = OrganizationInvite.objects.select_for_update().get(
                id=data["invite_id"], organization=organization, status=InviteStatus.PENDING,
            )
        except OrganizationInvite.DoesNotExist:
            return gm.bad_request(get_error_message("INVITE_NOT_FOUND"))
        actor_membership = get_org_membership(request.user)
        if not actor_membership:
            return gm.forbidden_response(get_error_message("NOT_ORG_MEMBER"))
        actor_level = actor_membership.level_or_legacy
        if actor_level < Level.ADMIN and not _actor_manages_invite_workspaces(request.user, invite):
            return gm.forbidden_response(get_error_message("INVITE_RESEND_WS_FORBIDDEN"))
        if not _actor_outranks_invitee(actor_level, invite, organization):
            return gm.forbidden_response(CanManageTargetUser.message)
        new_level = data.get("org_level")
        new_level = invite.level if new_level is None else new_level
        if data.get("org_level") is not None and not can_invite_at_level(actor_level, new_level):
            return gm.forbidden_response(get_error_message("INVITE_LEVEL_SET_FORBIDDEN"))
        grants = data.get("workspace_access", invite.workspace_access)
        if invite.level >= Level.ADMIN and new_level < Level.ADMIN and not grants:
            return gm.bad_request("Select at least one active workspace for this role.")
        # Retain ordinary resend semantics; validate newly supplied grants and
        # every Admin/Owner-to-Member/Viewer transition before any mutation.
        validate_grants = "workspace_access" in data or (invite.level >= Level.ADMIN and new_level < Level.ADMIN)
        for grant in grants if validate_grants else []:
            ws_id = grant["workspace_id"]
            if not Workspace.objects.filter(id=ws_id, organization=organization, is_active=True).exists():
                return gm.bad_request(get_error_message("WS_NOT_IN_ORG"))
            if actor_level < Level.ADMIN:
                actor_ws_level = get_effective_workspace_level(request.user, ws_id)
                if actor_ws_level is None or actor_ws_level < Level.WORKSPACE_ADMIN:
                    return gm.forbidden_response(get_error_message("INVITE_WS_ACCESS_FORBIDDEN"))
        send_email = data.get("send_email", True)
        if not send_email:
            from tfc.ee_gating import is_oss
            if not is_oss():
                return gm.bad_request("Link-only renewal is available on self-hosted deployments.")
            recipient = User.objects.filter(email__iexact=invite.target_email).first()
            if recipient is None or (not recipient.is_active and recipient.organization_id != organization.id):
                return gm.bad_request("This recipient requires email delivery or sign-in; a shared activation link is unavailable.")
        invite.level = new_level
        invite.workspace_access = grants
        invite.save(update_fields=["level", "workspace_access"])
        invite.refresh_expiration()
        if send_email and send_invite_email(invite.target_email, organization, request.user) is False:
            return gm.bad_request("Invitation saved, but the email could not be sent. Retry delivery from Members.")
        log_audit(
            organization=organization, action="invite.resent" if send_email else "invite.renewed",
            scope="organization", target_id=invite.id,
        )
        return gm.success_response({
            "message": "Invite resent successfully." if send_email else "Invitation renewed. Copy the new link from Members.",
        })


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
        actor_level = actor_membership.level_or_legacy if actor_membership else 0
        if not _actor_outranks_invitee(actor_level, invite, organization):
            return gm.forbidden_response(CanManageTargetUser.message)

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
            if not user.is_active:
                from accounts.services.offboarding import offboard_organization_member

                offboard_organization_member(user, organization, actor=request.user)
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
        memberships = (
            OrganizationMembership.all_objects.filter(organization=organization)
            .filter(Q(deleted=False) | Q(removed_at__isnull=False))
            .select_related("user")
            .order_by("user_id", "deleted", "-created_at", "-pk")
        )

        if exclude_emails:
            memberships = memberships.exclude(user__email__in=exclude_emails)

        # Historical tombstones can coexist with a live membership. Prefer
        # that live row, otherwise the newest retained removal, once per user.
        members_by_user = {}
        for membership in memberships:
            members_by_user.setdefault(membership.user_id, membership)
        memberships = list(members_by_user.values())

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

            # A retained removal is never an active grant.
            member_status = (
                "Deactivated"
                if mem.removed_at is not None or not mem.is_active
                else "Active"
            )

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
            if member_status == "Deactivated":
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

        invite_links = build_invite_links([inv.target_email for inv in invites], organization=organization)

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


_BUILTIN_ORG_LEVELS = frozenset(level for level, _ in Level.CHOICES)
_BUILTIN_WS_LEVELS = frozenset(level for level, _ in Level.WORKSPACE_CHOICES)
_BUILTIN_ROLE_NAMES = frozenset(
    {
        "owner",
        "admin",
        "member",
        "viewer",
        "workspace_admin",
        "workspace_member",
        "workspace_viewer",
        "workspace admin",
        "workspace member",
        "workspace viewer",
    }
)


def _is_custom_role_assignment(validated_data, raw_data=None) -> bool:
    """Return True only when a role update assigns a custom (non-built-in) role.

    Built-in organization roles (Owner=15, Admin=8, Member=3, Viewer=1) and
    built-in workspace roles (Workspace Admin=8, Workspace Member=3, Workspace
    Viewer=1) are available on every plan without the Security Pack.
    """
    payload = (
        validated_data
        if isinstance(validated_data, Mapping)
        else raw_data
        if isinstance(raw_data, Mapping)
        else None
    )
    if payload is None:
        return False
    if payload.get("custom_role_id") or payload.get("custom_role"):
        return True
    org_level = payload.get("org_level")
    if org_level is not None and org_level not in _BUILTIN_ORG_LEVELS:
        return True
    ws_level = payload.get("ws_level")
    if ws_level is not None and ws_level not in _BUILTIN_WS_LEVELS:
        return True
    for entry in payload.get("workspace_access") or ():
        if isinstance(entry, Mapping):
            entry_level = entry.get("level")
            if entry_level is not None and entry_level not in _BUILTIN_WS_LEVELS:
                return True
    for key in ("org_level_role", "org_role", "ws_role", "role"):
        role_name = payload.get(key)
        if (
            isinstance(role_name, str)
            and role_name.strip()
            and role_name.strip().lower() not in _BUILTIN_ROLE_NAMES
        ):
            return True
    return False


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

        if organization and _is_custom_role_assignment(
            data, getattr(request, "data", None)
        ):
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

    Soft-deactivates this organization's grants. The shared offboarding
    service handles scoped credentials, session cache eviction and audit.
    """

    permission_classes = [
        IsAuthenticated,
        RefuseOrgApiKeyChanges,
        IsOrganizationAdmin,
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
            from accounts.services.offboarding import offboard_organization_member
            from accounts.services.team_members import active_owner_count

            # Lock an actual row: SELECT COUNT does not acquire row locks.
            # This also serializes with the sibling deactivation route.
            type(organization).objects.select_for_update().get(pk=organization.pk)
            target_membership.refresh_from_db()
            if target_membership.level_or_legacy >= Level.OWNER:
                if active_owner_count(organization) <= 1:
                    return gm.bad_request(get_error_message("LAST_OWNER_REMOVE"))

            offboard_organization_member(
                target_membership.user,
                organization,
                actor=request.user,
                mark_removed=True,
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

        from accounts.services.offboarding import reactivate_organization_member

        reactivate_organization_member(
            target_membership.user, organization, actor=request.user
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

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]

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

        data = request.validated_data
        if _is_custom_role_assignment(data, getattr(request, "data", None)):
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
        target_ws_level = ws_membership.effective_level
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

    permission_classes = [IsAuthenticated, RefuseOrgApiKeyChanges]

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

        # The member-removal rank rule, applied to this workspace's seats.
        from accounts.services.offboarding import actor_outranks_in_workspace

        if not actor_outranks_in_workspace(
            Level.to_org_string(org_level), request.user, ws_membership.user, workspace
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
