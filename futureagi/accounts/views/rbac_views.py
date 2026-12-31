"""
New RBAC API views.

These run alongside the old endpoints during transition.
Old endpoints remain untouched until Phase 4 cutover.
"""

from collections.abc import Mapping
from functools import partial

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Collate, Lower
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import MemberWorkspaceAuthentication
from accounts.models.audit_log import AuditAction, AuditScope
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership, org_admin_q
from accounts.models.user import User
from accounts.models.workspace import (
    Workspace,
    WorkspaceMembership,
    seat_admits_workspace_admin,
)
from accounts.permissions import (
    MemberWorkspaceScope,
    RefuseOrgApiKeyChanges,
    RefusesSupportSession,
    RefusesWorkspaceBoundKey,
)
from accounts.serializers.contracts import ACCOUNTS_ERROR_RESPONSES
from accounts.serializers.rbac import (
    InviteCancelSerializer,
    InviteCreateResponseSerializer,
    InviteCreateSerializer,
    InviteResendResponseSerializer,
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
from accounts.services.builder_plan_limit import (
    enforce_new_builder_seats,
    invite_grants_builder,
    is_builder_level,
)
from accounts.services.invite_grants import (
    INVITE_CANCEL,
    INVITE_OVERWRITE,
    INVITE_RESEND,
    InviteGrantRefused,
    check_pending_invite_grant,
    invite_workspace_levels,
)
from accounts.services.invite_identity import (
    InviteAddressRefused,
    resolve_invite_account,
)
from accounts.services.member_role_service import (
    _revocable_workspace_ids,
    lock_member_role_rows,
    locked_org_level,
)
from accounts.services.workspace_members import (
    list_workspace_members,
    listed_seat_level,
)
from accounts.signals.membership_signals import (
    schedule_virtual_bundle_group_resync,
)
from accounts.utils import (
    build_invite_links,
    existing_member_access_will_change,
    lock_account_and_membership,
    removed_membership_refusal,
    resolve_org,
    send_invite_email,
)
from tfc import ee_gating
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
from tfc.utils.email import email_delivery_configured
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


# =====================================================================
# Helpers
# =====================================================================


def _offers_for_account(account, organization):
    """The pending offers in ``organization`` that belong to ``account``."""
    return OrganizationInvite.objects.using("default").filter(
        pk__in=OrganizationInvite.pending_for(account)
        .filter(organization=organization)
        .values("pk")
    )


def _account_of_offer(invite):
    """The account an offer belongs to: the bound recipient, else the sole
    account whose address matches the offer's address."""
    if invite.accepted_by_id is not None:
        return User.objects.using("default").filter(pk=invite.accepted_by_id).first()
    accounts = User.objects.using("default")
    exact = accounts.filter(email=invite.target_email).first()
    if exact is not None:
        return exact
    matches = list(accounts.filter(email__iexact=invite.target_email)[:2])
    return matches[0] if len(matches) == 1 else None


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


def _drop_workspace_memberships_unless_member(user, organization, now):
    """Soft-delete the user's workspace memberships in this organization,
    unless the user is a member there, through an active membership or the
    legacy account fields. Memberships in other organizations are kept."""
    if user.get_membership_level(organization) is not None:
        return
    affected_ws_ids = list(
        WorkspaceMembership._base_manager.filter(
            user=user,
            workspace__organization=organization,
            is_active=True,
            deleted=False,
        ).values_list("workspace_id", flat=True)
    )
    WorkspaceMembership._base_manager.filter(
        user=user,
        workspace__organization=organization,
    ).update(is_active=False, deleted=True, deleted_at=now)
    if affected_ws_ids:
        schedule_virtual_bundle_group_resync(
            organization.id, workspace_ids=affected_ws_ids
        )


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


def _workspace_access_refusal(request, organization, actor_level, workspace_access):
    """The answer that refuses the workspaces and levels of an invite, or None
    when this person may offer them."""
    gm = GeneralMethods()
    for ws_entry in workspace_access:
        ws_id = ws_entry.get("workspace_id")
        if bound_key_names_other_workspace(request, ws_id):
            return gm.forbidden_response(BOUND_KEY_OTHER_WORKSPACE)
        # Verify workspace belongs to org
        if not Workspace.objects.filter(id=ws_id, organization=organization).exists():
            return gm.bad_request(get_error_message("WS_NOT_IN_ORG"))

    # R1: WS Admins can only invite to workspaces they manage, and only
    # at levels strictly below Workspace Admin.
    if actor_level < Level.ADMIN:
        for ws_entry in workspace_access:
            ws_id = ws_entry.get("workspace_id")
            actor_ws_level = get_effective_workspace_level(request.user, ws_id)
            if actor_ws_level is None or actor_ws_level < Level.WORKSPACE_ADMIN:
                return gm.forbidden_response(
                    get_error_message("INVITE_WS_ACCESS_FORBIDDEN")
                )
            requested_ws_level = ws_entry.get("level", Level.WORKSPACE_VIEWER)
            if requested_ws_level >= Level.WORKSPACE_ADMIN:
                return gm.forbidden_response(
                    get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
                )
    return None


# =====================================================================
# Invite endpoints
# =====================================================================


class _SelfInviteRefused(Exception):
    pass


class _RemovedMembershipRefused(Exception):
    pass


def _is_org_account(account, organization) -> bool:
    return (
        account.organization_id == organization.pk
        or OrganizationMembership.all_objects.filter(
            user=account, organization=organization
        ).exists()
    )


def _invite_target(address, organization, inviter, *, for_update=False):
    account = resolve_invite_account(
        address, allow_new=True, for_update=for_update, repeat_in=organization
    )
    if account is None:
        return _pending_target_email(organization, address.lower(), None), None
    if account.is_deactivated:
        if _is_org_account(account, organization):
            raise InviteAddressRefused
        return account.email, account
    if account.pk == inviter.pk:
        raise _SelfInviteRefused
    if (
        account.email not in (address, address.lower())
        and OrganizationMembership.all_objects.filter(
            user=account, organization=organization, is_active=True, deleted=False
        ).exists()
    ):
        raise InviteAddressRefused
    return _pending_target_email(organization, account.email, account.pk), account


def _prepare_for_account(account, organization, inviter, *, offer=None):
    message = send_invite_email(
        account.email, organization, inviter, prepare_only=True, offer=offer
    )
    if not message or message.account != account:
        raise InviteAddressRefused
    return message


def _check_overwrite(actor, organization, level, workspace_access, offer, recipient):
    if offer.accepted_by_id is not None and (
        recipient is None or offer.accepted_by_id != recipient.pk
    ):
        raise InviteAddressRefused
    check_pending_invite_grant(
        actor,
        organization,
        operation=INVITE_OVERWRITE,
        org_level=level,
        workspace_levels={
            entry["workspace_id"]: entry["level"] for entry in workspace_access
        },
        existing_invite=offer,
    )


def _pending_offers_for_account(queryset, organization, key, account):
    """Return pending invites for ``key`` that do not belong to another account."""
    qs = queryset.filter(
        organization=organization,
        target_email__iexact=key,
        status=InviteStatus.PENDING,
    )
    other_users = User.objects.using("default").filter(email__iexact=key)
    if account is not None:
        other_users = other_users.exclude(pk=account.pk)
        qs = qs.exclude(
            accepted_by__isnull=False,
        ) | qs.filter(accepted_by=account)
    other_emails = list(other_users.values_list("email", flat=True))
    if other_emails:
        qs = qs.exclude(target_email__in=other_emails)
    return qs.order_by("pk")


def _select_pending_offer(queryset, organization, key, account):
    """Prefer an exact-case pending invite before falling back to a case-twin."""
    scoped = _pending_offers_for_account(queryset, organization, key, account)
    exact = scoped.filter(target_email=key).first()
    if exact is not None:
        return exact
    return scoped.first()


def _pending_target_email(organization, email, account_id):
    """Locate the exact offer or the sole legacy spelling for this recipient."""
    if not email.isascii():
        return email
    key = email.lower()
    pending = set(
        OrganizationInvite.objects.using("default")
        .filter(organization=organization, status=InviteStatus.PENDING)
        .alias(mailbox=Lower(Collate("target_email", "C")))
        .filter(mailbox=key)
        .values_list("target_email", flat=True)
    )
    if not pending or email in pending:
        return email
    # Another spelling can name this account only while it is the sole match.
    if (
        User.objects.using("default")
        .alias(mailbox=Lower(Collate("email", "C")))
        .filter(mailbox=key)
        .exclude(pk=account_id)
        .exists()
    ):
        return email
    if len(pending) == 1:
        return pending.pop()
    logger.info("invite_multiple_pending_for_account", user_id=str(account_id))
    raise InviteAddressRefused


def _membership_removed(
    account, organization, email, *, has_pending_invite: bool | None = None
):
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
    if has_pending_invite is not None:
        return not has_pending_invite
    return (
        not OrganizationInvite.pending_for(account)
        .filter(organization=organization)
        .exists()
    )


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

        refusal = _workspace_access_refusal(
            request, organization, actor_level, workspace_access
        )
        if refusal is not None:
            return refusal

        targets: dict[str, tuple[str, User | None]] = {}
        outcomes = {}
        try:
            for address in dict.fromkeys(e.strip() for e in data["emails"]):
                key, account = _invite_target(address, organization, user)
                if key in targets:
                    other_address, other_account = targets[key]
                    if other_account != account or (
                        account is None
                        and not (address.isascii() and other_address.isascii())
                    ):
                        raise InviteAddressRefused
                    continue
                # Below org Admin, an address whose membership here was removed
                # or turned off is refused: it comes back only through
                # Reactivate or an organization Admin's invite. The whole
                # request is refused before any write, and each address is
                # checked again under its account lock.
                if (
                    account is not None
                    and actor_level < Level.ADMIN
                    and _membership_removed(account, organization, account.email)
                ):
                    logger.info(
                        "invite_refused_removed_membership",
                        user_id=str(account.pk),
                    )
                    raise _RemovedMembershipRefused
                offer = _select_pending_offer(
                    OrganizationInvite.objects.using("default"),
                    organization,
                    key,
                    account,
                )
                if offer:
                    _check_overwrite(
                        user,
                        organization,
                        target_org_level,
                        workspace_access,
                        offer,
                        account,
                    )
                targets[key] = (address, account)

            with transaction.atomic():
                if invite_grants_builder(target_org_level, workspace_access):
                    enforce_new_builder_seats(
                        organization,
                        [
                            acc.pk if acc is not None else None
                            for _, acc in targets.values()
                        ],
                    )
                for key in sorted(targets, key=lambda k: (k.lower(), k)):
                    address, account = targets[key]
                    try:
                        outcome = self._invite_one(
                            organization,
                            user,
                            target_org_level,
                            workspace_access,
                            key,
                            address,
                            account,
                            actor_level < Level.ADMIN,
                        )
                        if outcome is not None:
                            outcomes[key] = outcome
                    except (
                        InviteAddressRefused,
                        _SelfInviteRefused,
                        InviteGrantRefused,
                    ):
                        raise
                    except Exception as exc:  # noqa: BLE001 - isolate each address
                        logger.error(
                            "invite_unexpected_error", error_type=type(exc).__name__
                        )
        except InviteAddressRefused as exc:
            return gm.bad_request(exc)
        except _SelfInviteRefused:
            return gm.bad_request(get_error_message("CANNOT_INVITE_SELF"))
        except _RemovedMembershipRefused:
            return gm.forbidden_response(get_error_message("INVITE_MEMBERSHIP_REMOVED"))
        except InviteGrantRefused as exc:
            if actor_level < Level.ADMIN:
                return gm.forbidden_response(
                    get_error_message("INVITE_WS_ACCESS_FORBIDDEN")
                )
            return gm.forbidden_response(exc.message)

        result: dict[str, list[str | dict[str, str]]] = {"invited": []}
        for key in targets:
            if key not in outcomes:
                continue
            message, already_member = outcomes[key]
            # The answer names the submitted address, lowercased, whatever
            # spelling the account stores.
            email = targets[key][0].lower()
            if already_member:
                result.setdefault("already_members", []).append(email)
            else:
                result["invited"].append(email)
                if (
                    message is not None
                    and message.link
                    and message.account.organization_id == organization.pk
                    and ee_gating.is_oss()
                ):
                    result.setdefault("invites", []).append(
                        {"email": email, "invite_link": message.link}
                    )
        return gm.success_response(result)

    @transaction.atomic
    def _invite_one(
        self,
        organization,
        inviter,
        level,
        workspace_access,
        target_email,
        address,
        expected_account,
        below_admin,
    ):
        """Invite one address. Returns ``(message, already_member)``, or None
        when the address is skipped: below org Admin, its account's membership
        here was removed or turned off since the check before the transaction,
        and nothing is written for it."""
        key, recipient = _invite_target(address, organization, inviter, for_update=True)
        if key != target_email or (expected_account and recipient != expected_account):
            raise InviteAddressRefused
        if recipient is not None and recipient.is_deactivated:
            return None, False
        new_account = recipient is None
        if recipient is None:
            email = address.lower()
            recipient = User(
                email=email,
                name=email.split("@")[0],
                invited_by=inviter,
                is_active=False,
                organization=organization,
            )
            if not address.isascii() and address != email:
                recipient.config["original_invite_address"] = address
            recipient.set_unusable_password()
            recipient.save(force_insert=True, using="default")
        allow_active_grant = recipient.email in (address, address.lower())
        offers = OrganizationInvite.objects.select_for_update()
        offer_lookup = _pending_offers_for_account(
            offers, organization, target_email, recipient
        )
        if (
            not new_account
            and not address.isascii()
            and address != recipient.email
            and not offer_lookup.filter(accepted_by=recipient).exists()
        ):
            raise InviteAddressRefused
        if (
            recipient.is_active
            and OrganizationMembership.all_objects.filter(
                user=recipient, organization=organization, is_active=True, deleted=False
            ).exists()
        ):
            if not allow_active_grant:
                raise InviteAddressRefused
            if below_admin and not _still_a_member(organization, recipient):
                # Removed since the check before the transaction: below org
                # Admin, nothing brings the membership back.
                logger.info(
                    "invite_skipped_removed_membership", user_id=str(recipient.pk)
                )
                return None
            if below_admin:
                existing_org_mem = (
                    OrganizationMembership.no_workspace_objects.select_for_update()
                    .filter(
                        user=recipient,
                        organization=organization,
                        is_active=True,
                    )
                    .first()
                )
                if (
                    existing_org_mem is not None
                    and (existing_org_mem.level_or_legacy or 0) >= Level.ADMIN
                ):
                    raise InviteGrantRefused
                requested_ws_ids = [
                    ws_entry.get("workspace_id")
                    for ws_entry in workspace_access
                    if ws_entry.get("workspace_id")
                ]
                if requested_ws_ids:
                    peer_ws_seats = list(
                        WorkspaceMembership.no_workspace_objects.select_for_update()
                        .filter(
                            user=recipient,
                            workspace_id__in=requested_ws_ids,
                            is_active=True,
                        )
                        .order_by("pk")
                    )
                    if any(
                        (seat.level_or_legacy or 0) >= Level.WORKSPACE_ADMIN
                        for seat in peer_ws_seats
                    ):
                        raise InviteGrantRefused
            offer = offer_lookup.first()
            if offer:
                _check_overwrite(
                    inviter, organization, level, workspace_access, offer, recipient
                )
            changed = existing_member_access_will_change(
                recipient, organization, workspace_access
            )
            self._dual_write_legacy(
                recipient,
                organization,
                inviter,
                level,
                workspace_access,
                allow_active_grant=True,
            )
            message = _prepare_for_account(recipient, organization, inviter)
            if changed:
                transaction.on_commit(message.deliver)
            return message, True

        if not new_account:
            # Lock the account and membership before deciding whether an invite
            # is already pending, so removal checks and awaiting_accept share
            # one consistent decision under the lock.
            lock_account_and_membership(organization, recipient)

        # A legacy-only active account (active user on this organization's FK
        # with no OrganizationMembership row yet) must not have its pending
        # invite overwritten or an inactive membership row written by an actor
        # below org Admin.
        if (
            below_admin
            and not new_account
            and recipient.is_active
            and recipient.organization_id == organization.pk
            and not OrganizationMembership.all_objects.filter(
                user=recipient, organization=organization
            ).exists()
        ):
            raise InviteGrantRefused

        existing_offer = (
            offer_lookup.filter(target_email=target_email).first()
            or offer_lookup.first()
        )
        awaiting_accept = existing_offer is not None

        if below_admin and not new_account:
            if _membership_removed(
                recipient,
                organization,
                recipient.email,
                has_pending_invite=awaiting_accept,
            ):
                logger.info(
                    "invite_skipped_removed_membership", user_id=str(recipient.pk)
                )
                return None

        if existing_offer is None:
            if target_email != recipient.email:
                raise InviteAddressRefused
            invite = OrganizationInvite.objects.create(
                organization=organization,
                target_email=target_email,
                status=InviteStatus.PENDING,
                level=level,
                workspace_access=workspace_access,
                invited_by=inviter,
                accepted_by=recipient,
            )
        else:
            invite = existing_offer
            _check_overwrite(
                inviter, organization, level, workspace_access, invite, recipient
            )
            invite.accepted_by = recipient
            invite.target_email = recipient.email
            invite.level = level
            invite.workspace_access = workspace_access
            invite.invited_by = inviter
            invite.save(
                update_fields=[
                    "accepted_by",
                    "target_email",
                    "level",
                    "workspace_access",
                    "invited_by",
                    "updated_at",
                ]
            )
            # Re-invite: the new email gets a full validity period.
            invite.refresh_expiration()

        account = self._dual_write_legacy(
            recipient,
            organization,
            inviter,
            level,
            workspace_access,
            new_account=new_account,
            awaiting_accept=awaiting_accept,
            allow_active_grant=allow_active_grant,
        )
        if (
            account.is_active
            and OrganizationMembership.all_objects.filter(
                user=account, organization=organization, is_active=True, deleted=False
            ).exists()
        ):
            invite.status = InviteStatus.ACCEPTED
            invite.accepted_by = account
            invite.save(update_fields=["status", "accepted_by"])
        elif invite.status == InviteStatus.PENDING and account.is_active:
            # Ensure invite.created_at is at or after _dual_write_legacy's
            # OrganizationMembership.updated_at for active accounts being
            # re-invited (without adding extra writes for new-account batches).
            invite.refresh_expiration()

        message = _prepare_for_account(account, organization, inviter, offer=invite)
        transaction.on_commit(message.deliver)
        log_audit(
            organization=organization,
            action="member.invited",
            scope="organization",
            target_id=invite.pk,
            changes={
                "email": account.email,
                "level": level,
                "workspace_access": workspace_access,
            },
        )
        return message, False

    def _dual_write_legacy(
        self,
        target_user,
        organization,
        inviter,
        org_level,
        workspace_access,
        *,
        allow_active_grant,
        awaiting_accept=False,
        new_account=False,
    ):
        """
        Create/update User + OrganizationMembership + WorkspaceMembership
        using old fields so old endpoints still work during transition.
        """
        org_role_string = Level.to_org_string(org_level)
        was_active_member = False

        if not new_account:
            # Multi-org support: users can belong to multiple organizations
            # OrganizationMembership table handles multi-org relationships

            # Use all_objects to include soft-deleted rows — BaseModel soft-delete
            # leaves the DB row (and unique constraint) intact, so objects.update_or_create
            # would hit an IntegrityError for previously-removed members.
            # E1: For first-time invites of inactive users (no existing membership),
            # keep is_active=False so they go through the invite-accept flow.
            # Re-invites of an existing membership follow the rules in the
            # else-branch below.
            existing_membership = (
                OrganizationMembership.all_objects.filter(
                    user=target_user, organization=organization
                )
                .order_by("deleted", "-deleted_at", "-updated_at")
                .first()
            )

            if (
                existing_membership
                and existing_membership.is_active
                and not existing_membership.deleted
            ):
                if not allow_active_grant:
                    logger.info(
                        "invite_requires_exact_grant_account",
                        user_id=str(target_user.pk),
                    )
                    raise InviteAddressRefused
                # Already active member: an invite never changes their org role,
                # up or down. One request carries one role for every address in
                # it, so the role meant for a new person would otherwise reach
                # a colleague on the same list. Edit role changes it.
                # A soft-deleted row is not a current member, so it takes the
                # branch below instead of being restored here.
                OrganizationMembership.all_objects.filter(
                    pk=existing_membership.pk
                ).update(
                    invited_by=inviter,
                    deleted=False,
                    deleted_at=None,
                    removed_at=None,
                )
                was_active_member = True
            else:
                # A user who has never had a membership here stays inactive,
                # even if their account is active in another org. Their
                # membership becomes active when they accept the invite. A
                # membership still waiting on an earlier invite, or one whose
                # invite was cancelled (soft-deleted), also waits for accept
                # for every account regardless of whether it is active elsewhere.
                membership_active = (
                    allow_active_grant
                    and existing_membership is not None
                    and not existing_membership.deleted
                    and not awaiting_accept
                )
                defaults = {
                    "role": org_role_string,
                    "level": org_level,
                    "invited_by": inviter,
                    "is_active": membership_active,
                    "deleted": False,
                    "deleted_at": None,
                    "removed_at": None,
                }
                if existing_membership is not None:
                    OrganizationMembership.all_objects.filter(
                        pk=existing_membership.pk
                    ).update(**defaults)
                else:
                    OrganizationMembership.all_objects.create(
                        user=target_user,
                        organization=organization,
                        **defaults,
                    )
        else:
            target_user.invited_organizations.add(organization)
            existing_new_membership = (
                OrganizationMembership.all_objects.filter(
                    user=target_user, organization=organization
                )
                .order_by("deleted", "-deleted_at", "-updated_at")
                .first()
            )
            new_defaults = {
                "role": org_role_string,
                "level": org_level,
                "invited_by": inviter,
                "is_active": False,  # Stays False until invite is accepted
                "deleted": False,
                "deleted_at": None,
                "removed_at": None,
            }
            if existing_new_membership is not None:
                OrganizationMembership.all_objects.filter(
                    pk=existing_new_membership.pk
                ).update(**new_defaults)
            else:
                OrganizationMembership.all_objects.create(
                    user=target_user,
                    organization=organization,
                    **new_defaults,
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
        is_existing_active = not new_account and org_membership.is_active
        in_every_workspace = (
            was_active_member and target_user.has_global_workspace_access(organization)
        )
        unfiltered_ws_qs = WorkspaceMembership._base_manager
        for ws_entry in workspace_access:
            ws_id = ws_entry.get("workspace_id")
            ws_level = ws_entry.get("level", Level.WORKSPACE_VIEWER)
            try:
                workspace = Workspace.objects.get(id=ws_id, organization=organization)
                ws_role = Level.to_ws_role(ws_level)
                # Not for a removed member this invite brings back: a seat an
                # older removal left on gets the invited role.
                if was_active_member:
                    seat = (
                        unfiltered_ws_qs.select_for_update()
                        .filter(
                            workspace=workspace,
                            user=target_user,
                            is_active=True,
                            deleted=False,
                        )
                        .first()
                    )
                    if seat is not None:
                        # An invite never changes the role a member already
                        # holds in a workspace, up or down. Edit role does that.
                        if seat.organization_membership_id != org_membership.pk:
                            unfiltered_ws_qs.filter(pk=seat.pk).update(
                                organization_membership=org_membership
                            )
                        continue
                    if in_every_workspace:
                        # An organization Admin or Owner has access through that
                        # role. A seat would only outlast it, at the invited role.
                        continue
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
                if was_active_member:
                    # An invite that waits for its accept, or that brings a
                    # removed member back, is audited as "member.invited" with
                    # its workspaces. A current member gets no such entry.
                    log_audit(
                        organization=organization,
                        action=AuditAction.WS_MEMBER_ADDED,
                        scope=AuditScope.WORKSPACE,
                        target_id=target_user.pk,
                        changes={
                            "workspace_id": str(workspace.pk),
                            "role": ws_role,
                            "level": ws_level,
                        },
                        actor=inviter,
                    )
            except Workspace.DoesNotExist:
                continue
        return target_user


def invite_account_from_another_org(
    organization, inviter, address, org_level, workspace_access, *, below_admin
):
    """Offer ``organization`` to an address whose account is in another one.

    For the legacy workspace invite paths: the address gets the same invite as
    on POST /accounts/organization/invite/, a pending OrganizationInvite,
    memberships here that wait for its accept, and the invite email after
    commit. The account's own organization and its memberships there are not
    changed. Returns True when the account was already a member here, False
    when it was invited. Raises InviteAddressRefused when the address cannot be
    offered, with the same message whatever the reason.
    """
    try:
        key, account = _invite_target(address, organization, inviter)
        outcome = InviteCreateAPIView()._invite_one(
            organization,
            inviter,
            org_level,
            workspace_access,
            key,
            address,
            account,
            below_admin,
        )
    except (_SelfInviteRefused, InviteGrantRefused) as exc:
        raise InviteAddressRefused from exc
    if outcome is None:
        # Below org Admin, a membership removed here is not restored.
        raise InviteAddressRefused
    _message, already_member = outcome
    return already_member


def _renewed_without_email(message, organization):
    """What an organization Admin or Owner is told after a renewal that sent no
    email: where the new link is, or how the person gets in without one.

    It says no more about the person than their first invite did, which came
    with a link or without one.
    """
    if message is not None and message.link:
        return {
            "message": (
                "Invitation renewed. Copy the new link from the members list. No "
                "email was sent."
            )
        }
    if message is not None and email_delivery_configured():
        return {
            "message": (
                "Invitation renewed, but there is no link to copy for this person. "
                "Send them the email."
            ),
            "can_send_email": True,
        }
    # Inviting again gives a link only to an account that this organization's
    # invite makes, or made and that was never used.
    if message is None or (
        message.account.organization_id == organization.pk
        and not message.account.is_active
    ):
        return {
            "message": (
                "Invitation renewed, but there is no link to copy for this person. "
                "Cancel the invitation and invite them again."
            )
        }
    return {
        "message": (
            "Invitation renewed, but this person can join only by email, and this "
            "server does not send email. Set up email, then renew the invitation."
        )
    }


class InviteResendAPIView(APIView):
    """
    POST /accounts/organization/invite/resend/
    Resets expiration and resends the invite email. With ``send_email`` false
    no email goes out, and an invite link the members list shows is replaced.
    """

    permission_classes = [
        IsAuthenticated,
        RefuseOrgApiKeyChanges,
        IsOrganizationAdminOrWorkspaceAdmin,
    ]

    @validated_request(
        request_serializer=InviteResendSerializer,
        responses={200: InviteResendResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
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
            actor_membership is None or actor_membership.level_or_legacy < Level.ADMIN
        )
        if actor_membership and actor_membership.level_or_legacy < Level.ADMIN:
            if not _actor_manages_invite_workspaces(request.user, invite):
                return gm.forbidden_response(
                    get_error_message("INVITE_RESEND_WS_FORBIDDEN")
                )

        # Before any write, the expiry included: the level the invite will
        # offer, and its workspaces, must be ones this actor may offer.
        new_org_level = request.validated_data.get("org_level")
        new_access = request.validated_data.get("workspace_access")
        send_email = request.validated_data.get("send_email", True)
        if new_access is not None:
            refusal = _workspace_access_refusal(
                request,
                organization,
                actor_membership.level_or_legacy if actor_membership else 0,
                new_access,
            )
            if refusal is not None:
                return refusal

        def check_grant(offered):
            # Other workspaces are a new offer over the earlier one, so the rule
            # for inviting the same person once more holds as well.
            for operation in (
                (INVITE_RESEND,)
                if new_access is None
                else (INVITE_RESEND, INVITE_OVERWRITE)
            ):
                check_pending_invite_grant(
                    request.user,
                    organization,
                    operation=operation,
                    org_level=offered.level if new_org_level is None else new_org_level,
                    workspace_levels=(
                        invite_workspace_levels(offered)
                        if new_access is None
                        else {
                            entry["workspace_id"]: entry["level"]
                            for entry in new_access
                        }
                    ),
                    existing_invite=offered,
                )

        try:
            check_grant(invite)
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

        answer = {"message": "Invite resent successfully."}
        if not send_email:
            # Below org Admin the words are the same whatever the account is:
            # they tell nothing about it.
            answer = {
                "message": (
                    "Invitation renewed. Copy the new link from the members list, if "
                    "it shows one. No email was sent."
                )
            }
        changes = {}

        try:
            # An offer bound to one account is never resent to another.
            recipient = resolve_invite_account(invite.target_email)
            if invite.accepted_by_id is not None and (
                recipient is None or recipient.pk != invite.accepted_by_id
            ):
                raise InviteAddressRefused
            with transaction.atomic():
                org_membership = None
                if recipient is not None:
                    recipient = (
                        User.objects.select_for_update(no_key=True)
                        .filter(pk=recipient.pk)
                        .first()
                    )
                    if recipient is None:
                        raise InviteAddressRefused
                    # Canonical lock order: account -> memberships -> invite.
                    org_membership = (
                        OrganizationMembership.all_objects.select_for_update()
                        .filter(user=recipient, organization=organization)
                        .order_by("deleted", "-deleted_at", "-updated_at")
                        .first()
                    )
                locked_invite = (
                    OrganizationInvite.objects.select_for_update()
                    .filter(pk=invite.pk, status=InviteStatus.PENDING)
                    .first()
                )
                if locked_invite is None:
                    return gm.bad_request(get_error_message("INVITE_NOT_FOUND"))
                invite = locked_invite
                if (
                    recipient is not None
                    and not recipient.is_deactivated
                    and invite.is_for_removed_membership(recipient, org_membership)
                ):
                    OrganizationInvite.cancel_pending_for(recipient, organization)
                    if below_admin:
                        return gm.success_response(answer)
                    return gm.forbidden_response(
                        get_error_message("INVITE_MEMBERSHIP_REMOVED")
                    )
                # The offer may have changed since the check above.
                check_grant(invite)
                if new_org_level is not None:
                    if invite.level != new_org_level:
                        changes["level"] = new_org_level
                    invite.level = new_org_level
                    invite.save(update_fields=["level"])
                if new_access is not None:
                    changes["workspace_access"] = new_access
                    invite.workspace_access = new_access
                    invite.save(update_fields=["workspace_access"])
                invite.refresh_expiration()
                message = send_invite_email(
                    invite.target_email,
                    organization,
                    request.user,
                    offer=invite,
                    prepare_only=not send_email,
                )
                if (
                    not send_email
                    and recipient is not None
                    and message is not None
                    and message.link
                ):
                    # The members list shows this link, and only for an account
                    # that has never been in use. A new random value in place of
                    # its password ends the links made before.
                    recipient.set_unusable_password()
                    recipient.save(update_fields=["password"])
                if not send_email and not below_admin:
                    answer = _renewed_without_email(message, organization)
        except InviteAddressRefused as exc:
            return gm.bad_request(exc)
        except InviteGrantRefused as exc:
            return gm.forbidden_response(exc.message)

        log_audit(
            organization=organization,
            action="invite.resent",
            scope="organization",
            target_id=invite.id,
            changes={"email": invite.target_email, **changes},
        )

        return gm.success_response(answer)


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

        candidate_user = _account_of_offer(invite)
        with transaction.atomic():
            # Canonical lock order (matching OrganizationInvite.accept and
            # InviteResendAPIView): account row -> invite row -> memberships.
            locked_user = None
            if candidate_user is not None:
                locked_user = (
                    User.objects.select_for_update(no_key=True)
                    .filter(pk=candidate_user.pk)
                    .first()
                )
            locked_invite = (
                OrganizationInvite.objects.select_for_update()
                .filter(pk=invite.pk, organization=organization)
                .first()
            )
            if locked_invite is None or locked_invite.status != InviteStatus.PENDING:
                return gm.custom_error_response(
                    409, "This invite is no longer pending."
                )
            invite = locked_invite
            invite.status = InviteStatus.CANCELLED
            invite.save(update_fields=["status"])

            # Clean up dual-write artifacts: soft-delete the OrganizationMembership
            # and WorkspaceMembership records created during invite for users who
            # never activated their account.
            # A deactivated account (inactive after having been active) keeps its
            # memberships here when this organization turned it off or is its own
            # organization, so Reactivate can still restore them. Otherwise its
            # membership here was still waiting on this invite and goes with it.
            user = locked_user if locked_user is not None else _account_of_offer(invite)
            if user is not None:
                if not user.is_active and not user.ever_activated:
                    now = timezone.now()
                    # Use _base_manager to bypass soft-delete and workspace filtering
                    OrganizationMembership._base_manager.filter(
                        user=user,
                        organization=organization,
                    ).update(is_active=False, deleted=True, deleted_at=now)
                    from mcp_server.oauth_revocation import revoke_mcp_oauth_grants

                    revoke_mcp_oauth_grants(
                        user_id=user.id, organization_id=organization.id
                    )
                    cancelled_ws_ids = list(
                        WorkspaceMembership._base_manager.filter(
                            user=user,
                            workspace__organization=organization,
                            is_active=True,
                            deleted=False,
                        ).values_list("workspace_id", flat=True)
                    )
                    WorkspaceMembership._base_manager.filter(
                        user=user,
                        workspace__organization=organization,
                    ).update(is_active=False, deleted=True, deleted_at=now)
                    if cancelled_ws_ids:
                        schedule_virtual_bundle_group_resync(
                            organization.id, workspace_ids=cancelled_ws_ids
                        )
                elif user.is_active:
                    # An account active in another org that never accepted this
                    # invite: its waiting membership goes too, so a later invite
                    # asks again instead of restoring it.
                    now = timezone.now()
                    OrganizationMembership._base_manager.filter(
                        user=user,
                        organization=organization,
                        is_active=False,
                        deleted=False,
                    ).update(deleted=True, deleted_at=now)
                    _drop_workspace_memberships_unless_member(user, organization, now)
                elif user.deactivation_source != str(organization.id):
                    _drop_waiting_membership(user, organization)
                    if user.organization_id != organization.id:
                        _drop_workspace_memberships_unless_member(
                            user, organization, timezone.now()
                        )
                else:
                    # Kept inactive membership for a deactivated member: do not
                    # leave an elevated level stamped by this cancelled invite
                    # for a later Reactivate to restore.
                    kept_org = (
                        OrganizationMembership._base_manager.select_for_update()
                        .filter(
                            user=user,
                            organization=organization,
                            is_active=False,
                            deleted=False,
                        )
                        .first()
                    )
                    if (
                        kept_org is not None
                        and invite.level is not None
                        and invite.level > Level.MEMBER
                        and kept_org.level_or_legacy >= invite.level
                    ):
                        kept_org.level = Level.MEMBER
                        kept_org.role = Level.to_org_string(Level.MEMBER)
                        kept_org.save(update_fields=["level", "role"])

            invite_id = invite.id
            target_email = invite.target_email
            transaction.on_commit(
                lambda: log_audit(
                    organization=organization,
                    action="invite.cancelled",
                    scope="organization",
                    target_id=invite_id,
                    changes={"email": target_email},
                )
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

    permission_classes = [
        IsAuthenticated,
        IsOrganizationAdmin,
        RefusesWorkspaceBoundKey,
        RefusesSupportSession,
    ]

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
        memberships = (
            OrganizationMembership.all_objects.filter(organization=organization)
            .filter(Q(deleted=False) | Q(removed_at__isnull=False))
            .select_related("user")
            .order_by("user_id", "deleted", "-created_at", "-pk")
        )
        if limit_workspace_id:
            in_workspace = WorkspaceMembership.no_workspace_objects.filter(
                workspace_id=limit_workspace_id, is_active=True
            ).values("user_id")
            memberships = memberships.filter(
                Q(user_id__in=in_workspace)
                | (
                    org_admin_q()
                    & Q(is_active=True, deleted=False, removed_at__isnull=True)
                )
            )

        if exclude_emails:
            exclude_lower = {email.strip().lower() for email in exclude_emails if email}
            if exclude_lower:
                memberships = memberships.alias(
                    _user_email_lower=Lower("user__email")
                ).exclude(_user_email_lower__in=exclude_lower)

        # Historical tombstones can coexist with a live membership. Prefer
        # that live row, otherwise the newest retained removal, once per user.
        members_by_user: dict[object, OrganizationMembership] = {}
        for membership in memberships:
            members_by_user.setdefault(membership.user_id, membership)
        deduped_memberships = list(members_by_user.values())

        # Prefetch workspace memberships to avoid N+1 queries
        user_ids = [m.user_id for m in deduped_memberships]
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
        for mem in deduped_memberships:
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
                seat_levels = [
                    listed_seat_level(ws_mem, mem.level_or_legacy)
                    for ws_mem in ws_memberships
                ]

                workspaces_list = [
                    {
                        "workspace_id": str(ws_mem.workspace_id),
                        "workspace_name": ws_mem.workspace.display_name
                        or ws_mem.workspace.name,
                        "ws_level": seat_level,
                        "ws_role": Level.to_ws_string(seat_level),
                    }
                    for ws_mem, seat_level in zip(
                        ws_memberships, seat_levels, strict=True
                    )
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
                if seat_levels:
                    row["ws_level"] = max(seat_levels)
                    row["ws_role"] = Level.to_ws_string(max(seat_levels))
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

        invite_links = build_invite_links(invites)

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
                invite_link = invite_links.get(inv.pk)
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
        "operator",
        "viewer",
        "workspace_admin",
        "workspace_member",
        "workspace_operator",
        "workspace_viewer",
        "workspace admin",
        "workspace member",
        "workspace operator",
        "workspace viewer",
    }
)


def _is_custom_role_assignment(validated_data, raw_data=None) -> bool:
    """Return True only when a role update assigns a custom (non-built-in) role.

    Built-in organization roles (Owner=15, Admin=8, Member=3, Viewer=1) and
    built-in workspace roles (Workspace Admin=8, Workspace Member=3, Workspace
    Viewer=1) are available on every plan without the Security Pack.
    """
    payload = dict(validated_data) if isinstance(validated_data, Mapping) else {}
    if isinstance(raw_data, Mapping):
        for key in (
            "custom_role_id",
            "custom_role",
            "role_id",
            "org_level_role",
            "org_role",
            "ws_role",
            "role",
        ):
            if key in raw_data and key not in payload:
                payload[key] = raw_data[key]

    if (
        payload.get("custom_role_id")
        or payload.get("custom_role")
        or payload.get("role_id")
    ):
        return True
    org_level = payload.get("org_level")
    if org_level is not None and org_level not in _BUILTIN_ORG_LEVELS:
        return True
    ws_level = payload.get("ws_level")
    if ws_level is not None and ws_level not in _BUILTIN_WS_LEVELS:
        return True
    workspace_access = payload.get("workspace_access")
    if isinstance(workspace_access, (list, tuple)):
        for entry in workspace_access:
            if not isinstance(entry, Mapping):
                continue
            if entry.get("custom_role_id") or entry.get("custom_role"):
                return True
            entry_level = entry.get("level", entry.get("ws_level"))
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
            target_membership = None
            has_tombstone = OrganizationMembership._base_manager.filter(
                user_id=user_id, organization=organization
            ).exists()
            if (
                has_tombstone
                or not User.objects.filter(
                    id=user_id, organization=organization
                ).exists()
            ):
                return gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))

        from accounts.services.organization_access import (
            can_manage_member,
            membership_level,
            target_membership_level,
        )

        target_for_check = User.objects.filter(id=user_id).only("id", "email").first()
        managed_ws_ids = _revocable_workspace_ids(organization, request.user)
        if managed_ws_ids is not None:
            # Workspace Admins may hold an org level below Admin (e.g. Member)
            # and remove lower-ranked members (e.g. Viewer) from their managed
            # workspaces, still honoring pending-invite levels.
            if target_for_check is not None:
                actor_org_level = membership_level(request.user, organization)
                target_org_level = target_membership_level(
                    target_for_check, organization, include_pending_invites=True
                )
                if (
                    actor_org_level < Level.OWNER
                    and actor_org_level <= target_org_level
                ):
                    return gm.forbidden_response(
                        "You cannot manage a user at or above your own level."
                    )
            return self._remove_from_managed_workspaces(
                gm,
                organization,
                user_id,
                managed_ws_ids,
                actor=request.user,
                allow_legacy_only=target_membership is None,
            )

        if target_for_check is not None and not can_manage_member(
            request.user,
            target_for_check,
            organization,
            include_pending_invites=True,
        ):
            return gm.forbidden_response(
                "You cannot manage a user at or above your own level."
            )

        from accounts.views.workspace_management import (
            SessionCacheUnavailableError,
            clear_user_redis_cache,
            is_last_active_owner,
            revoke_user_sessions_in_atomic,
        )

        created_gateway_keys: list[dict[str, str]] = []
        try:
            with transaction.atomic():
                # Last owner guard: the target's account and the legacy Owner
                # accounts, then the Owner membership rows, locked; whether the
                # target is an Owner is read under those locks.
                target_account = User.objects.filter(id=user_id).first()
                if target_account is not None and is_last_active_owner(
                    target_account, organization
                ):
                    return gm.bad_request(get_error_message("LAST_OWNER_REMOVE"))

                if target_membership is None:
                    # Legacy FK-only member with no OrganizationMembership row.
                    if target_account is None:
                        return gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))
                    target_account.lock_row()
                    if (
                        target_account.organization_id != organization.id
                        or OrganizationMembership._base_manager.filter(
                            user_id=target_account.id, organization=organization
                        ).exists()
                    ):
                        return gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))
                    actor_membership = get_org_membership(request.user)
                    actor_level = (
                        actor_membership.level_or_legacy
                        if actor_membership is not None
                        else (request.user.get_membership_level(organization) or 0)
                    )
                    legacy_target_level = Level.ORG_STRING_TO_LEVEL.get(
                        target_account.organization_role or "", Level.VIEWER
                    )
                    if not can_manage_member(
                        request.user,
                        target_account,
                        organization,
                        actor_level=actor_level,
                        target_level=legacy_target_level,
                    ):
                        return gm.forbidden_response(
                            "You cannot manage a user at or above your own level."
                        )
                    revoke_user_sessions_in_atomic(
                        target_account.id,
                        organization_id=organization.id,
                        include_unscoped=True,
                    )
                    transaction.on_commit(
                        partial(
                            clear_user_redis_cache,
                            target_account.id,
                            organization_id=organization.id,
                            include_unscoped=True,
                        )
                    )
                    target_account.organization = None
                    target_account.save(update_fields=["organization"])
                    legacy_removed_ws_ids = list(
                        WorkspaceMembership.no_workspace_objects.filter(
                            user_id=target_account.id,
                            workspace__organization=organization,
                            is_active=True,
                        ).values_list("workspace_id", flat=True)
                    )
                    WorkspaceMembership.no_workspace_objects.filter(
                        user_id=target_account.id,
                        workspace__organization=organization,
                        is_active=True,
                    ).update(is_active=False)
                    if legacy_removed_ws_ids:
                        schedule_virtual_bundle_group_resync(
                            organization.id, workspace_ids=legacy_removed_ws_ids
                        )
                    _offers_for_account(target_account, organization).update(
                        status=InviteStatus.CANCELLED
                    )
                    from accounts.key_cache import publish_key_revocation
                    from accounts.models.user import OrgApiKey

                    for api_key, secret_key in OrgApiKey.no_workspace_objects.filter(
                        user_id=target_account.id,
                        organization=organization,
                    ).values_list("api_key", "secret_key"):
                        if api_key:
                            transaction.on_commit(
                                partial(publish_key_revocation, api_key, secret_key)
                            )
                    from accounts.services.gateway_key_refs import (
                        revoke_member_gateway_keys_in_atomic,
                        revoke_member_mcp_oauth_grants,
                    )

                    created_gateway_keys = revoke_member_gateway_keys_in_atomic(
                        organization, target_account.id, actor=request.user
                    )
                    revoke_member_mcp_oauth_grants(
                        target_account.id, organization_id=organization.id
                    )
                    from accounts.services.service_grants import revoke_person_grants

                    revoke_person_grants(target_account.id, organization.id)
                    audit_role = target_account.organization_role or "Member"
                    audit_level: int | None = legacy_target_level
                else:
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
                        _offers_for_account(target_user, organization)
                        if target_user
                        else OrganizationInvite.objects.none()
                    )

                    if target_user and was_active:
                        # Fail closed inside the transaction if session cache is
                        # unavailable, and re-clear on commit so any concurrent
                        # refill sees the committed membership changes.
                        revoke_user_sessions_in_atomic(
                            target_user.id,
                            organization_id=organization.id,
                            include_unscoped=True,
                        )
                        transaction.on_commit(
                            partial(
                                clear_user_redis_cache,
                                target_user.id,
                                organization_id=organization.id,
                                include_unscoped=True,
                            )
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
                        waiting_removed_ws_ids = list(
                            WorkspaceMembership._base_manager.filter(
                                user=target_user,
                                workspace__organization=organization,
                                is_active=True,
                                deleted=False,
                            ).values_list("workspace_id", flat=True)
                        )
                        WorkspaceMembership._base_manager.filter(
                            user=target_user,
                            workspace__organization=organization,
                        ).update(is_active=False, deleted=True, deleted_at=now)
                        if waiting_removed_ws_ids:
                            schedule_virtual_bundle_group_resync(
                                organization.id, workspace_ids=waiting_removed_ws_ids
                            )
                    else:
                        # Soft-deactivate org membership (row preserved for audit trail
                        # and future re-invite via update_or_create).
                        target_membership.is_active = False
                        target_membership.removed_at = timezone.now()
                        target_membership.save(
                            update_fields=["is_active", "removed_at", "updated_at"]
                        )
                        removal_ts = target_membership.updated_at

                        # Removal covers the member's seats in this organization,
                        # including legacy seats without an organization_membership FK.
                        # Stamp the exact post-save removal timestamp (after auto_now)
                        # so reactivation restores only seats switched off by this
                        # removal (leaving seats deactivated earlier off).
                        removed_org_ws_ids = list(
                            WorkspaceMembership.no_workspace_objects.filter(
                                user_id=target_membership.user_id,
                                workspace__organization=organization,
                                is_active=True,
                            ).values_list("workspace_id", flat=True)
                        )
                        WorkspaceMembership.no_workspace_objects.filter(
                            user_id=target_membership.user_id,
                            workspace__organization=organization,
                            is_active=True,
                        ).update(is_active=False, updated_at=removal_ts)
                        if removed_org_ws_ids:
                            schedule_virtual_bundle_group_resync(
                                organization.id, workspace_ids=removed_org_ws_ids
                            )

                        # Removal ends any invite still open for this person here, so
                        # a later invite starts fresh and brings a removed member back.
                        pending_invites.update(status=InviteStatus.CANCELLED)

                        # Evict cached collector snapshots for this member's personal
                        # keys in this organization on commit without affecting keys
                        # held in other organizations.
                        from accounts.key_cache import publish_key_revocation
                        from accounts.models.user import OrgApiKey

                        for (
                            api_key,
                            secret_key,
                        ) in OrgApiKey.no_workspace_objects.filter(
                            user_id=target_membership.user_id,
                            organization=organization,
                        ).values_list("api_key", "secret_key"):
                            if api_key:
                                transaction.on_commit(
                                    partial(publish_key_revocation, api_key, secret_key)
                                )

                    from accounts.services.gateway_key_refs import (
                        revoke_member_gateway_keys_in_atomic,
                        revoke_member_mcp_oauth_grants,
                    )

                    created_gateway_keys = revoke_member_gateway_keys_in_atomic(
                        organization, target_membership.user_id, actor=request.user
                    )
                    revoke_member_mcp_oauth_grants(
                        target_membership.user_id, organization_id=organization.id
                    )
                    from accounts.services.service_grants import revoke_person_grants

                    revoke_person_grants(target_membership.user_id, organization.id)

                    audit_role = target_membership.role
                    audit_level = target_membership.level
        except SessionCacheUnavailableError:
            return Response(
                {
                    "status": False,
                    "result": {
                        "error": "Session cache unavailable; please try again.",
                        "error_code": "SERVICE_UNAVAILABLE",
                    },
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Audit log (inline, since delete signals won't fire for soft-deactivate)
        log_audit(
            organization=organization,
            action="member.removed",
            scope="organization",
            target_id=user_id,
            changes={
                "role": audit_role,
                "level": audit_level,
            },
        )

        return gm.success_response(
            {
                "message": "Member removed from organization.",
                "user_id": str(user_id),
                "created_gateway_keys": created_gateway_keys,
            }
        )

    def _remove_from_managed_workspaces(
        self,
        gm,
        organization,
        user_id,
        managed_ws_ids,
        *,
        actor,
        allow_legacy_only=False,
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

        from accounts.key_cache import revoke_keys_on_commit
        from accounts.models.user import OrgApiKey
        from accounts.views.workspace_management import (
            SessionCacheUnavailableError,
            revalidate_user_sockets_best_effort,
            revoke_user_sessions_in_atomic,
        )

        try:
            with transaction.atomic():
                # The account rows, then the membership rows, then the seats,
                # in the order every member-changing path takes them. The
                # actor's authority and the target's org membership are read
                # under those locks, so an org Admin's removal or a demotion
                # of the actor running alongside is seen.
                locked = lock_member_role_rows(
                    organization=organization,
                    actor_id=actor.pk,
                    target_user_id=target_user.pk,
                    lock_seats=True,
                    include_owner_rows=False,
                )
                actor_rows = [
                    row for row in locked.org_memberships if row.user_id == actor.pk
                ]
                actor_still_here = (
                    any(row.is_active and not row.deleted for row in actor_rows)
                    if actor_rows
                    # A legacy account with no membership row in its own
                    # organization, as _revocable_workspace_ids admits it.
                    else actor.organization_id == organization.id
                )
                if not locked.active_by_id.get(actor.pk) or not actor_still_here:
                    return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))
                # Only workspaces the actor still administers under the locks,
                # and never more than were checked before the transaction.
                still_managed = {
                    seat.workspace_id
                    for seat in locked.workspace_seats
                    if seat.user_id == actor.pk
                    and seat.is_active
                    and not seat.deleted
                    and seat_admits_workspace_admin(seat)
                }
                managed_ws_ids = set(managed_ws_ids) & still_managed
                target_membership = next(
                    (
                        row
                        for row in locked.org_memberships
                        if row.user_id == target_user.pk and not row.deleted
                    ),
                    None,
                )
                if target_membership is None:
                    if not (
                        allow_legacy_only
                        and target_user.organization_id == organization.id
                    ):
                        return gm.bad_request(get_error_message("MEMBER_NOT_IN_ORG"))
                elif not target_membership.is_active:
                    return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

                active_rows = list(
                    WorkspaceMembership._base_manager.select_for_update(of=("self",))
                    .filter(
                        user_id=user_id,
                        workspace__organization=organization,
                        workspace__is_active=True,
                        is_active=True,
                        deleted=False,
                    )
                    .order_by("pk")
                    .only("workspace_id", "level", "role")
                )
                active_ws_ids = {row.workspace_id for row in active_rows}
                managed = set(managed_ws_ids)
                removed_rows = [
                    row for row in active_rows if row.workspace_id in managed
                ]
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
                schedule_virtual_bundle_group_resync(
                    organization.id, workspace_ids=removed_ws_ids
                )
                revoke_keys_on_commit(
                    OrgApiKey.no_workspace_objects.filter(
                        user_id=user_id, workspace_id__in=removed_ws_ids
                    ),
                    disable=True,
                )

                revoke_user_sessions_in_atomic(
                    target_user.id, organization_id=organization.id
                )
                transaction.on_commit(
                    partial(revalidate_user_sockets_best_effort, target_user.id)
                )
        except SessionCacheUnavailableError:
            return Response(
                {
                    "status": False,
                    "result": {
                        "error": "Session cache unavailable; please try again.",
                        "error_code": "SERVICE_UNAVAILABLE",
                    },
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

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
                gm, organization, user_id, managed_ws_ids, actor=request.user
            )

        # A current deactivated membership or an explicitly removed tombstone
        # can be reactivated unless a live membership already exists. A
        # cancelled invite soft-deletes its waiting membership with
        # removed_at=None; that user joins through a new invite and accept.
        target_membership = (
            OrganizationMembership.all_objects.filter(
                user_id=user_id,
                organization=organization,
                is_active=False,
            )
            .filter(Q(deleted=False) | Q(removed_at__isnull=False))
            .order_by("deleted", "-created_at", "-pk")
            .first()
        )
        if (
            target_membership is None
            or OrganizationMembership.all_objects.filter(
                user_id=user_id,
                organization=organization,
                is_active=True,
                deleted=False,
            ).exists()
        ):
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
            # Canonical lock order: accounts in pk order -> pending invites ->
            # organization memberships in pk order. Re-check caller rank under
            # lock so a demotion landing before the transaction is refused.
            locked_user_map = {
                u.pk: u
                for u in User.objects.select_for_update(no_key=True)
                .filter(pk__in=[request.user.id, user_id])
                .order_by("pk")
            }
            target_user = locked_user_map.get(user_id)
            locked_actor_user = locked_user_map.get(request.user.id)
            if locked_actor_user is None or not locked_actor_user.is_active:
                return gm.forbidden_response(get_error_message("NOT_ORG_MEMBER"))
            restores_account = False
            if target_user:
                pending_invites = _offers_for_account(target_user, organization)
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
                            if target_user.organization_id != organization.id:
                                _drop_workspace_memberships_unless_member(
                                    target_user, organization, timezone.now()
                                )
                        return gm.bad_request(
                            get_error_message("NO_DEACTIVATED_MEMBERSHIP")
                        )
                    restores_account = True

            # Lock both organization memberships in pk order and re-verify
            # caller authority and target state under the lock.
            locked_org_rows = list(
                OrganizationMembership.all_objects.select_for_update()
                .filter(
                    organization=organization,
                    user_id__in=[request.user.id, user_id],
                )
                .order_by("pk")
            )
            locked_actor_membership = next(
                (
                    row
                    for row in locked_org_rows
                    if row.user_id == request.user.id
                    and row.is_active
                    and not row.deleted
                ),
                None,
            )
            if locked_actor_membership is None:
                return gm.forbidden_response(get_error_message("NOT_ORG_MEMBER"))
            has_live_target = any(
                row.user_id == user_id and row.is_active and not row.deleted
                for row in locked_org_rows
            )
            locked_target_membership = (
                None
                if has_live_target
                else next(
                    (
                        row
                        for row in sorted(
                            locked_org_rows,
                            key=lambda r: (
                                r.deleted,
                                -(r.created_at.timestamp() if r.created_at else 0.0),
                            ),
                        )
                        if row.user_id == user_id
                        and not row.is_active
                        and (not row.deleted or row.removed_at is not None)
                    ),
                    None,
                )
            )
            if locked_target_membership is None:
                return gm.bad_request(get_error_message("NO_DEACTIVATED_MEMBERSHIP"))
            locked_actor_level = locked_actor_membership.level_or_legacy
            locked_target_level = locked_target_membership.level_or_legacy
            if locked_actor_level < Level.ADMIN or (
                locked_actor_level < Level.OWNER
                and locked_actor_level <= locked_target_level
            ):
                return gm.forbidden_response(
                    get_error_message("REACTIVATE_LEVEL_FORBIDDEN")
                )
            target_membership = locked_target_membership

            # Capture the removal timestamp before reactivating so we restore
            # only the workspace seats switched off by that removal.
            deactivated_at = target_membership.updated_at
            ws_restore_qs = WorkspaceMembership._base_manager.filter(
                user_id=user_id,
                workspace__organization=organization,
                is_active=False,
                deleted=False,
            )
            if deactivated_at is not None:
                ws_restore_qs = ws_restore_qs.filter(updated_at=deactivated_at)

            # Only the roles this restore brings back count: an older builder
            # seat that stays off does not make a Viewer a builder.
            if is_builder_level(locked_target_level) or any(
                is_builder_level(seat.level_or_legacy)
                for seat in ws_restore_qs.filter(workspace__is_active=True)
            ):
                enforce_new_builder_seats(organization, [user_id])

            # Re-activate org membership
            target_membership.is_active = True
            target_membership.deleted = False
            target_membership.deleted_at = None
            target_membership.removed_at = None
            target_membership.save(
                update_fields=["is_active", "deleted", "deleted_at", "removed_at"]
            )

            # Re-activate only workspace memberships deactivated by this removal.
            restored_ws_ids = list(ws_restore_qs.values_list("workspace_id", flat=True))
            ws_restored = ws_restore_qs.update(
                is_active=True,
                granted_by=request.user,
                updated_at=timezone.now(),
            )
            if ws_restored and restored_ws_ids:
                schedule_virtual_bundle_group_resync(
                    organization.id, workspace_ids=restored_ws_ids
                )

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

                # Invalidate session cache for this organization only so sessions
                # in other organizations remain active.
                from accounts.views.workspace_management import clear_user_redis_cache

                transaction.on_commit(
                    partial(
                        clear_user_redis_cache,
                        target_user.id,
                        organization_id=organization.id,
                    )
                )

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

    def _restore_in_managed_workspaces(
        self, gm, organization, user_id, managed_ws_ids, *, actor=None
    ):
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
                ).only("id", "workspace_id", "level", "role")
            )
            # A Workspace Admin row stays off: only an org Admin or Owner
            # brings back a peer Workspace Admin.
            restorable_rows = [
                row
                for row in inactive_rows
                if row.level_or_legacy < Level.WORKSPACE_ADMIN
            ]
            restorable_ids = [row.id for row in restorable_rows]
            restorable_ws_ids = {row.workspace_id for row in restorable_rows}
            if not restorable_ids:
                if inactive_rows:
                    return gm.forbidden_response(
                        get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                    )
                return gm.bad_request(get_error_message("NO_DEACTIVATED_MEMBERSHIP"))
            restored = WorkspaceMembership._base_manager.filter(
                id__in=restorable_ids
            ).update(
                is_active=True,
                granted_by=actor,
                updated_at=timezone.now(),
            )
            if restored and restorable_ws_ids:
                schedule_virtual_bundle_group_resync(
                    organization.id, workspace_ids=restorable_ws_ids
                )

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

        user_id = data["user_id"]
        new_ws_level = data["ws_level"]

        target_user = User.objects.filter(pk=user_id).first()
        if target_user is None:
            return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

        with transaction.atomic():
            # Lock actor and target accounts, organization memberships, and
            # workspace seats in canonical pk order so every authorization and
            # role decision reads consistent locked rows.
            locked = member_role_service.lock_member_role_rows(
                organization=organization,
                actor_id=request.user.pk,
                target_user_id=target_user.pk,
                lock_invites=False,
                lock_seats=True,
                include_owner_rows=False,
            )
            if not locked.active_by_id.get(request.user.pk):
                return gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

            org_level = member_role_service.locked_org_level(
                request.user, organization, locked.org_memberships
            )
            if org_level <= 0:
                return gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

            actor_ws_seat = next(
                (
                    seat
                    for seat in locked.workspace_seats
                    if seat.user_id == request.user.pk
                    and seat.workspace_id == workspace.id
                    and seat.is_active
                    and not seat.deleted
                ),
                None,
            )
            actor_ws_level = (
                actor_ws_seat.level_or_legacy if actor_ws_seat is not None else None
            )
            if org_level < Level.ADMIN and (
                actor_ws_level is None or actor_ws_level < Level.WORKSPACE_ADMIN
            ):
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

            target_org_membership = next(
                (
                    row
                    for row in locked.org_memberships
                    if row.user_id == target_user.pk
                    and row.is_active
                    and not row.deleted
                ),
                None,
            )

            # Cannot modify Org Admin+ workspace roles (they auto-have WS Admin)
            if (
                target_org_membership is not None
                and target_org_membership.level_or_legacy >= Level.ADMIN
            ):
                return gm.bad_request(get_error_message("WS_ROLE_MODIFY_ORG_ADMIN"))

            ws_membership = next(
                (
                    seat
                    for seat in locked.workspace_seats
                    if seat.user_id == target_user.pk
                    and seat.workspace_id == workspace.id
                    and seat.is_active
                    and not seat.deleted
                ),
                None,
            )
            if ws_membership is None:
                return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

            # The actor's workspace level must be strictly above the target's.
            target_ws_level = ws_membership.level_or_legacy
            if org_level < Level.ADMIN:
                if actor_ws_level is None or actor_ws_level <= target_ws_level:
                    return gm.forbidden_response(
                        get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                    )
                # Below org Admin, no role at or above the actor's own.
                if new_ws_level >= actor_ws_level:
                    return gm.forbidden_response(
                        get_error_message("WS_ROLE_ASSIGN_FORBIDDEN")
                    )

            if is_builder_level(new_ws_level):
                enforce_new_builder_seats(organization, [target_user.pk])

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

        user_id = request.validated_data["user_id"]

        # Cannot remove yourself
        if str(request.user.id) == str(user_id):
            return gm.bad_request(get_error_message("CANNOT_REMOVE_SELF_FROM_WS"))

        target_user = User.objects.filter(pk=user_id).first()
        if target_user is None:
            # Preserve 403 for unauthorized callers when target does not exist.
            org_membership = get_org_membership(request.user)
            org_level = org_membership.level_or_legacy if org_membership else 0
            if org_level < Level.ADMIN:
                actor_ws_level = get_effective_workspace_level(
                    request.user, workspace_id
                )
                if actor_ws_level is None or actor_ws_level < Level.WORKSPACE_ADMIN:
                    return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))
            return gm.bad_request(get_error_message("WS_MEMBER_NOT_FOUND"))

        with transaction.atomic():
            # Acquire locks in canonical order (accounts -> pending invites ->
            # organization memberships -> workspace seats) before deciding
            # caller authority or target rank, so a concurrent demotion or
            # removal of either actor or target cannot race past the check.
            locked = lock_member_role_rows(
                organization=organization,
                actor_id=request.user.pk,
                target_user_id=target_user.pk,
                lock_invites=True,
                lock_seats=True,
            )
            if not locked.active_by_id.get(request.user.pk):
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

            actor_org_level = locked_org_level(
                request.user, organization, locked.org_memberships
            )
            actor_ws_seat = next(
                (
                    seat
                    for seat in locked.workspace_seats
                    if seat.user_id == request.user.pk
                    and seat.workspace_id == workspace.pk
                    and seat.is_active
                    and not seat.deleted
                ),
                None,
            )
            actor_ws_level = (
                actor_ws_seat.level_or_legacy if actor_ws_seat is not None else 0
            )
            if actor_org_level < Level.ADMIN and actor_ws_level < Level.WORKSPACE_ADMIN:
                return gm.forbidden_response(get_error_message("WS_ADMIN_REQUIRED"))

            target_org_level = locked_org_level(
                target_user, organization, locked.org_memberships
            )
            active_rows = [
                row
                for row in locked.workspace_seats
                if row.user_id == target_user.pk and row.is_active and not row.deleted
            ]

            # Cannot remove Org Admin+ (they auto-access all workspaces)
            if target_org_level >= Level.ADMIN:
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
                actor_org_level < Level.ADMIN
                and ws_membership.level_or_legacy >= Level.WORKSPACE_ADMIN
            ):
                return gm.forbidden_response(
                    get_error_message("WS_ROLE_MODIFY_FORBIDDEN")
                )

            # Every org member keeps at least one workspace, counted across all
            # of them under the locks above.
            if len(active_rows) <= 1:
                return gm.bad_request(get_error_message("CANNOT_REMOVE_LAST_WS"))

            from accounts.key_cache import revoke_keys_on_commit
            from accounts.models.user import OrgApiKey

            ws_membership.delete()
            revoke_keys_on_commit(
                OrgApiKey.no_workspace_objects.filter(
                    user_id=user_id, workspace=workspace
                ),
                disable=True,
            )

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
