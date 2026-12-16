"""Regression tests for invite membership selection, mixed-case recovery, bound-offer role updates, bulk resend, and workspace invite resolution."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.member_role_service import (
    MemberRoleUpdateError,
    _has_pending_invite,
    _pending_invites,
    update_member_role,
)
from accounts.utils import refresh_pending_invite_expiration
from accounts.views.rbac_views import InviteCreateAPIView
from accounts.views.signup import resend_invitation_emails
from accounts.views.workspace_management import WorkspaceInviteAPIView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


@pytest.mark.django_db
class TestInviteMembershipAndOfferBinding:
    def test_invite_create_preserves_live_membership_beside_tombstone(
        self, organization, workspace, user
    ):
        member = User.objects.create(
            email="live-plus-tombstone@example.com",
            name="Live Member",
            organization=organization,
            organization_role=OrganizationRoles.ADMIN,
            is_active=True,
        )
        # Create a soft-deleted tombstone beside a live active Admin row.
        tombstone = OrganizationMembership.all_objects.create(
            user=member,
            organization=organization,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
            is_active=False,
            deleted=True,
            deleted_at=timezone.now() - timedelta(days=2),
        )
        live_row = OrganizationMembership.all_objects.create(
            user=member,
            organization=organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=True,
            deleted=False,
        )

        view = InviteCreateAPIView()
        view._dual_write_legacy(
            organization=organization,
            inviter=user,
            target_user=member,
            org_level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
            new_account=False,
            allow_active_grant=True,
            awaiting_accept=False,
        )

        live_row.refresh_from_db()
        tombstone.refresh_from_db()
        assert live_row.deleted is False
        assert live_row.is_active is True
        assert live_row.level == Level.ADMIN
        assert tombstone.deleted is True
        assert tombstone.is_active is False

        # Even on the new_account=True branch, coexisting rows must not raise
        # MultipleObjectsReturned.
        view._dual_write_legacy(
            organization=organization,
            inviter=user,
            target_user=member,
            org_level=Level.MEMBER,
            workspace_access=[],
            new_account=True,
            allow_active_grant=False,
            awaiting_accept=True,
        )
        tombstone.refresh_from_db()
        assert tombstone.deleted is True

    def test_mixed_case_legacy_account_resolves_for_signin_and_reset_in_any_case(
        self, organization
    ):
        legacy = User.objects.create(
            email="Reader@Example.com",
            name="Legacy Reader",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        legacy.set_password("StrongPass123!")
        legacy.save()

        # Resolves regardless of submitted letter case.
        from accounts.services.invite_identity import resolve_account_by_email

        assert resolve_account_by_email("reader@example.com").pk == legacy.pk
        assert resolve_account_by_email("Reader@Example.com").pk == legacy.pk
        assert resolve_account_by_email("READER@EXAMPLE.COM").pk == legacy.pk

        # Ambiguous siblings still match exact spellings and refuse non-exact guesses.
        sibling = User.objects.create(
            email="reader@example.com",
            name="Lower Reader",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
            is_active=True,
        )
        assert resolve_account_by_email("Reader@Example.com").pk == legacy.pk
        assert resolve_account_by_email("reader@example.com").pk == sibling.pk

    def test_member_role_update_acts_only_on_target_account_bound_offer(
        self, organization, user
    ):
        OrganizationMembership.all_objects.update_or_create(
            user=user,
            organization=organization,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
                "deleted": False,
            },
        )
        user_a = User.objects.create(
            email="Reader@example.com",
            name="Reader Upper",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=False,
        )
        user_b = User.objects.create(
            email="reader@example.com",
            name="Reader Lower",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
            is_active=False,
        )
        OrganizationMembership.all_objects.create(
            user=user_a,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
            deleted=False,
        )
        OrganizationMembership.all_objects.create(
            user=user_b,
            organization=organization,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
            is_active=False,
            deleted=False,
        )
        invite_a = OrganizationInvite.objects.create(
            organization=organization,
            target_email="Reader@example.com",
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
            invited_by=user,
            accepted_by=user_a,
        )
        invite_b = OrganizationInvite.objects.create(
            organization=organization,
            target_email="reader@example.com",
            level=Level.VIEWER,
            status=InviteStatus.PENDING,
            invited_by=user,
            accepted_by=user_b,
        )

        assert list(
            _pending_invites(organization, user_a.id).values_list("id", flat=True)
        ) == [invite_a.id]
        assert list(
            _pending_invites(organization, user_b.id).values_list("id", flat=True)
        ) == [invite_b.id]

        update_member_role(
            organization=organization,
            actor=user,
            target_user_id=user_a.id,
            org_level=Level.ADMIN,
        )
        invite_a.refresh_from_db()
        invite_b.refresh_from_db()
        assert invite_a.level == Level.ADMIN
        assert invite_b.level == Level.VIEWER

        # Removing A's invite means A has no pending invite of its own even though
        # case-variant sibling B still has one.
        invite_a.status = InviteStatus.CANCELLED
        invite_a.save(update_fields=["status"])
        assert _has_pending_invite(organization, user_a.id) is False
        with pytest.raises(MemberRoleUpdateError) as exc_info:
            update_member_role(
                organization=organization,
                actor=user,
                target_user_id=user_a.id,
                org_level=Level.VIEWER,
            )
        assert exc_info.value.code == "MEMBER_DEACTIVATED_ROLE_UPDATE"

    def test_bulk_resend_refreshes_only_target_offer_and_sends_bound_link(
        self, organization, user
    ):
        OrganizationMembership.all_objects.update_or_create(
            user=user,
            organization=organization,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
                "deleted": False,
            },
        )
        user_a = User.objects.create(
            email="CaseTwin@example.com",
            name="Case Twin Upper",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            invited_by=user,
            is_active=False,
        )
        user_b = User.objects.create(
            email="casetwin@example.com",
            name="Case Twin Lower",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            invited_by=user,
            is_active=False,
        )
        old_created = timezone.now() - timedelta(days=10)
        invite_a = OrganizationInvite.objects.create(
            organization=organization,
            target_email="CaseTwin@example.com",
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
            invited_by=user,
            accepted_by=user_a,
        )
        invite_b = OrganizationInvite.objects.create(
            organization=organization,
            target_email="casetwin@example.com",
            level=Level.MEMBER,
            status=InviteStatus.PENDING,
            invited_by=user,
            accepted_by=user_b,
        )
        OrganizationInvite.objects.filter(pk__in=[invite_a.pk, invite_b.pk]).update(
            created_at=old_created
        )
        invite_a.refresh_from_db()
        invite_b.refresh_from_db()

        # Email-only refresh refuses ambiguous address without touching either offer.
        assert (
            refresh_pending_invite_expiration(
                organization, "CASETWIN@example.com", actor=user
            )
            is None
        )
        invite_a.refresh_from_db()
        invite_b.refresh_from_db()
        assert invite_a.created_at == old_created
        assert invite_b.created_at == old_created

        factory = APIRequestFactory()
        req = factory.post(
            "/accounts/resend-invitations/",
            {"user_ids": [str(user_a.id)]},
            format="json",
        )
        force_authenticate(req, user=user)
        req.organization = organization

        sent_contexts = []
        with patch(
            "accounts.views.signup.email_helper",
            side_effect=lambda subj, tpl, ctx, recipients: sent_contexts.append(
                (ctx, recipients)
            ),
        ):
            resp = resend_invitation_emails(req)

        assert resp.status_code == 200
        invite_a.refresh_from_db()
        invite_b.refresh_from_db()
        assert invite_a.created_at > old_created
        assert invite_b.created_at == old_created
        assert len(sent_contexts) == 1
        ctx, recipients = sent_contexts[0]
        assert recipients == ["CaseTwin@example.com"]
        assert ctx["token"].startswith("offer-")
        assert "/auth/jwt/invitation/accept/" in ctx["invite_link"]

    def test_workspace_invite_resolves_mixed_case_account_and_binds_offer(
        self, organization, workspace, user
    ):
        OrganizationMembership.all_objects.update_or_create(
            user=user,
            organization=organization,
            defaults={
                "role": OrganizationRoles.OWNER,
                "level": Level.OWNER,
                "is_active": True,
                "deleted": False,
            },
        )
        # Existing mixed-case account in this org (no lowercase duplicate).
        existing_mixed = User.objects.create(
            email="MixedCase@example.com",
            name="Mixed Case",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        OrganizationMembership.all_objects.create(
            user=existing_mixed,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
            deleted=False,
        )
        # Ambiguous case-variant pair must be refused.
        User.objects.create(
            email="Twin@example.com",
            name="Twin Upper",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        User.objects.create(
            email="twin@example.com",
            name="Twin Lower",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )

        factory = APIRequestFactory()
        req = factory.post(
            "/accounts/workspace/invite/",
            {
                "emails": [
                    "mixedcase@example.com",
                    "brandnew@example.com",
                    "TWIN@example.com",
                ],
                "role": OrganizationRoles.MEMBER,
                "workspace_ids": [str(workspace.id)],
            },
            format="json",
        )
        force_authenticate(req, user=user)
        req.organization = organization
        req.workspace = workspace

        with patch("accounts.views.workspace_management.email_helper"):
            resp = WorkspaceInviteAPIView.as_view()(req)

        assert resp.status_code == 400
        # All-or-nothing preflight rejects the batch before creating any accounts.
        assert User.objects.filter(email__iexact="mixedcase@example.com").count() == 1
        assert not User.objects.filter(email__iexact="brandnew@example.com").exists()
        # Ambiguous case-variant spelling was refused in errors.
        assert "twin@example.com" in str(resp.data)

        # Clean batch without the ambiguous spelling succeeds, keeps MixedCase
        # unique, and gives brandnew@example.com 1 account + a bound offer.
        clean_req = factory.post(
            "/accounts/workspace/invite/",
            {
                "emails": [
                    "mixedcase@example.com",
                    "brandnew@example.com",
                ],
                "role": OrganizationRoles.MEMBER,
                "workspace_ids": [str(workspace.id)],
            },
            format="json",
        )
        force_authenticate(clean_req, user=user)
        clean_req.organization = organization
        clean_req.workspace = workspace

        with patch("accounts.views.workspace_management.email_helper"):
            clean_resp = WorkspaceInviteAPIView.as_view()(clean_req)

        assert clean_resp.status_code == 200
        assert User.objects.filter(email__iexact="mixedcase@example.com").count() == 1
        new_user = User.objects.get(email="brandnew@example.com")
        bound_new = OrganizationInvite.objects.get(
            organization=organization,
            target_email="brandnew@example.com",
            status=InviteStatus.PENDING,
        )
        assert bound_new.accepted_by_id == new_user.pk
