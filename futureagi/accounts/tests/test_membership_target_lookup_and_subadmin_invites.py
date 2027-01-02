"""Regression tests for membership-based target lookup and sub-Admin invite edge cases."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _authed_client(user: User, organization: Organization) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_ORGANIZATION_ID=str(organization.id))
    return client


def _create_member(
    organization: Organization,
    email: str,
    level: int,
    *,
    is_active: bool = True,
) -> tuple[User, OrganizationMembership]:
    user = User.objects.create_user(
        email=email,
        password="testpassword123",
        name=email.split("@")[0],
        organization=organization,
        organization_role=Level.to_org_string(level),
        is_active=is_active,
    )
    membership = OrganizationMembership.all_objects.create(
        user=user,
        organization=organization,
        role=Level.to_org_string(level),
        level=level,
        is_active=is_active,
    )
    return user, membership


def _add_workspace_seat(
    user: User,
    workspace: Workspace,
    org_membership: OrganizationMembership,
    level: int,
) -> WorkspaceMembership:
    return WorkspaceMembership._base_manager.create(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(level),
        level=level,
        organization_membership=org_membership,
        is_active=True,
    )


class TestMembershipBasedTargetLookup:
    def test_role_update_refuses_fk_only_user_without_membership(
        self, organization, workspace
    ):
        owner, _ = _create_member(organization, "owner-lu@example.com", Level.OWNER)
        fk_only = User.objects.create_user(
            email="fk-only-role@example.com",
            password="testpassword123",
            name="fkonly",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )

        client = _authed_client(owner, organization)
        resp = client.post(
            reverse("user_role_update"),
            {
                "user_id": str(fk_only.id),
                "new_role": OrganizationRoles.ADMIN,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_404_NOT_FOUND
        assert not OrganizationMembership.all_objects.filter(
            user=fk_only, organization=organization
        ).exists()

    def test_role_update_allows_multi_org_active_member_without_clobbering_primary_org(
        self, organization, workspace
    ):
        owner, _ = _create_member(organization, "owner-mo@example.com", Level.OWNER)
        other_org = Organization.objects.create(name="Primary Other Org")
        target, _ = _create_member(
            other_org, "multi-org-target@example.com", Level.OWNER
        )
        second_org_mem = OrganizationMembership.all_objects.create(
            user=target,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        client = _authed_client(owner, organization)
        resp = client.post(
            reverse("user_role_update"),
            {
                "user_id": str(target.id),
                "new_role": OrganizationRoles.ADMIN,
                "workspace_id": str(workspace.id),
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_200_OK
        second_org_mem.refresh_from_db()
        assert second_org_mem.level == Level.ADMIN
        assert second_org_mem.role == OrganizationRoles.ADMIN
        target.refresh_from_db()
        # Primary org legacy role on User must stay untouched.
        assert target.organization_id == other_org.id
        assert target.organization_role == OrganizationRoles.OWNER

    def test_resend_invite_refuses_fk_only_user_without_membership_or_invite(
        self, organization
    ):
        owner, _ = _create_member(organization, "owner-ri@example.com", Level.OWNER)
        fk_only = User.objects.create_user(
            email="fk-only-resend@example.com",
            password="testpassword123",
            name="fkonly",
            organization=organization,
            is_active=False,
        )
        old_hash = fk_only.password

        client = _authed_client(owner, organization)
        with patch("accounts.views.workspace_management.email_helper") as mock_email:
            resp = client.post(
                reverse("resend_invite"),
                {"user_id": str(fk_only.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_404_NOT_FOUND
        mock_email.assert_not_called()
        fk_only.refresh_from_db()
        assert fk_only.password == old_hash

    def test_resend_invite_allows_multi_org_pending_invitee(self, organization):
        owner, _ = _create_member(organization, "owner-mori@example.com", Level.OWNER)
        other_org = Organization.objects.create(name="Other Primary Org")
        invitee = User.objects.create_user(
            email="multi-org-invitee@example.com",
            password="testpassword123",
            name="moinvitee",
            organization=other_org,
            is_active=False,
        )
        invitee.invited_by = owner
        invitee.save(update_fields=["invited_by"])
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=invitee.email,
            status=InviteStatus.PENDING,
            level=Level.MEMBER,
            invited_by=owner,
            accepted_by=invitee,
        )

        client = _authed_client(owner, organization)
        with patch("accounts.views.workspace_management.email_helper") as mock_email:
            resp = client.post(
                reverse("resend_invite"),
                {"user_id": str(invitee.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK
        mock_email.assert_called_once()

    def test_bulk_resend_refuses_fk_only_user_without_membership_or_invite(
        self, organization
    ):
        owner, _ = _create_member(organization, "owner-br@example.com", Level.OWNER)
        fk_only = User.objects.create_user(
            email="fk-only-bulk@example.com",
            password="testpassword123",
            name="fkonly",
            organization=organization,
            is_active=False,
        )

        client = _authed_client(owner, organization)
        with patch("accounts.views.signup.email_helper") as mock_email:
            resp = client.post(
                reverse("resend-invitation-emails"),
                {"user_ids": [str(fk_only.id)]},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()
        assert body == [{"user_id": str(fk_only.id), "error": "User does not exist."}]
        mock_email.assert_not_called()


class TestSubAdminPendingInviteEdgeCases:
    def _setup_actors(self, organization, workspace):
        owner, _ = _create_member(organization, "sa-owner@example.com", Level.OWNER)
        admin, _ = _create_member(organization, "sa-admin@example.com", Level.ADMIN)
        sub_admin, sub_mem = _create_member(
            organization, "sa-wsadmin@example.com", Level.MEMBER
        )
        _add_workspace_seat(sub_admin, workspace, sub_mem, Level.WORKSPACE_ADMIN)
        return owner, admin, sub_admin

    def test_sub_admin_inviting_legacy_only_active_member_refused_with_no_mutation(
        self, organization, workspace
    ):
        _owner, admin, sub_admin = self._setup_actors(organization, workspace)
        legacy_member = User.objects.create_user(
            email="legacy-active-member@example.com",
            password="testpassword123",
            name="legacy",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        original_ws_access = [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ]
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=legacy_member.email,
            status=InviteStatus.PENDING,
            level=Level.VIEWER,
            workspace_access=original_ws_access,
            invited_by=admin,
            accepted_by=legacy_member,
        )

        client = _authed_client(sub_admin, organization)
        resp = client.post(
            reverse("rbac_invite_create"),
            {
                "emails": [legacy_member.email],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    }
                ],
            },
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        invite.refresh_from_db()
        assert invite.workspace_access == original_ws_access
        assert invite.invited_by_id == admin.id
        assert not OrganizationMembership.all_objects.filter(
            user=legacy_member, organization=organization
        ).exists()

    def test_sub_admin_cannot_merge_into_admin_org_viewer_invite_or_resend_or_cancel(
        self, organization, workspace
    ):
        _owner, admin, sub_admin = self._setup_actors(organization, workspace)
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email="admin-viewer-invitee@example.com",
            status=InviteStatus.PENDING,
            level=Level.VIEWER,
            workspace_access=[],
            invited_by=admin,
        )

        client = _authed_client(sub_admin, organization)
        merge_resp = client.post(
            reverse("rbac_invite_create"),
            {
                "emails": [invite.target_email],
                "org_level": Level.VIEWER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    }
                ],
            },
            format="json",
        )
        assert merge_resp.status_code == status.HTTP_403_FORBIDDEN
        invite.refresh_from_db()
        assert invite.workspace_access == []
        assert invite.invited_by_id == admin.id

        resend_resp = client.post(
            reverse("rbac_invite_resend"),
            {"invite_id": str(invite.id)},
            format="json",
        )
        assert resend_resp.status_code == status.HTTP_403_FORBIDDEN

        cancel_resp = client.delete(
            reverse("rbac_invite_cancel"),
            {"invite_id": str(invite.id)},
            format="json",
        )
        assert cancel_resp.status_code == status.HTTP_403_FORBIDDEN
        assert OrganizationInvite.objects.filter(
            id=invite.id, status=InviteStatus.PENDING
        ).exists()

    @pytest.mark.parametrize("invite_level", [Level.ADMIN, Level.OWNER])
    def test_sub_admin_cannot_resend_expired_admin_or_owner_invite(
        self, organization, workspace, invite_level
    ):
        owner, _admin, sub_admin = self._setup_actors(organization, workspace)
        expired_at = timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS + 2)
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=f"expired-{invite_level}@example.com",
            status=InviteStatus.PENDING,
            level=invite_level,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
            invited_by=owner,
        )
        OrganizationInvite.objects.filter(id=invite.id).update(created_at=expired_at)
        invite.refresh_from_db()
        assert invite.is_expired is True

        client = _authed_client(sub_admin, organization)
        resp = client.post(
            reverse("rbac_invite_resend"),
            {"invite_id": str(invite.id)},
            format="json",
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        invite.refresh_from_db()
        assert invite.is_expired is True
        assert invite.created_at == expired_at
