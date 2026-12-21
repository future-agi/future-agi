"""Workspace admins below org Admin cannot grant workspace_admin or rewrite admin seats via org invite."""

from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import OrganizationRoles, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from tfc.constants.levels import Level

INVITE_URL = "/accounts/organization/invite/"


def _make_ws_admin_client(organization, workspace, email):
    ws_admin = User.objects.create(
        email=email,
        name="WS Admin",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        is_active=True,
    )
    ws_admin.set_password("StrongPass123!")
    ws_admin.save()
    org_mem = OrganizationMembership.no_workspace_objects.create(
        user=ws_admin,
        organization=organization,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=ws_admin,
        organization_membership=org_mem,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    ws_admin.config = {
        "currentOrganizationId": str(organization.id),
        "currentWorkspaceId": str(workspace.id),
    }
    ws_admin.save(update_fields=["config"])
    tokens = issue_tokens(ws_admin, accept_invites=False)
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client, ws_admin


@pytest.mark.django_db
class TestOrgInviteWorkspaceAdminCap:
    def test_ws_admin_cannot_grant_workspace_admin_level(self, organization, workspace):
        client, _ = _make_ws_admin_client(
            organization, workspace, "ws-admin-cap@example.com"
        )
        target_email = "new-ws-admin@example.com"

        with patch("accounts.utils.email_helper") as send_mail:
            response = client.post(
                INVITE_URL,
                {
                    "emails": [target_email],
                    "org_level": Level.VIEWER,
                    "workspace_access": [
                        {
                            "workspace_id": str(workspace.id),
                            "level": Level.WORKSPACE_ADMIN,
                        }
                    ],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not User.objects.filter(email=target_email).exists()
        assert not OrganizationInvite.objects.filter(
            organization=organization, target_email=target_email
        ).exists()
        send_mail.assert_not_called()

    def test_ws_admin_cannot_rewrite_org_admin_workspace_role(
        self, organization, workspace
    ):
        client, _ = _make_ws_admin_client(
            organization, workspace, "ws-admin-orgadm@example.com"
        )
        org_admin = User.objects.create(
            email="existing-org-admin@example.com",
            name="Org Admin",
            organization=organization,
            organization_role=OrganizationRoles.ADMIN,
            is_active=True,
        )
        org_mem = OrganizationMembership.no_workspace_objects.create(
            user=org_admin,
            organization=organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=True,
        )
        seat = WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=org_admin,
            organization_membership=org_mem,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
        )

        with patch("accounts.utils.email_helper") as send_mail:
            response = client.post(
                INVITE_URL,
                {
                    "emails": ["fresh-bystander@example.com", org_admin.email],
                    "org_level": Level.VIEWER,
                    "workspace_access": [
                        {
                            "workspace_id": str(workspace.id),
                            "level": Level.WORKSPACE_VIEWER,
                        }
                    ],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        seat.refresh_from_db()
        assert seat.level == Level.WORKSPACE_ADMIN
        assert not User.objects.filter(email="fresh-bystander@example.com").exists()
        send_mail.assert_not_called()

    def test_ws_admin_cannot_rewrite_peer_ws_admin_workspace_role(
        self, organization, workspace
    ):
        client, _ = _make_ws_admin_client(
            organization, workspace, "ws-admin-peer1@example.com"
        )
        peer = User.objects.create(
            email="peer-ws-admin@example.com",
            name="Peer WS Admin",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
            is_active=True,
        )
        peer_org_mem = OrganizationMembership.no_workspace_objects.create(
            user=peer,
            organization=organization,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
            is_active=True,
        )
        peer_seat = WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=peer,
            organization_membership=peer_org_mem,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
        )

        with patch("accounts.utils.email_helper") as send_mail:
            response = client.post(
                INVITE_URL,
                {
                    "emails": ["fresh-bystander2@example.com", peer.email],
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

        assert response.status_code == status.HTTP_403_FORBIDDEN
        peer_seat.refresh_from_db()
        assert peer_seat.level == Level.WORKSPACE_ADMIN
        assert not User.objects.filter(email="fresh-bystander2@example.com").exists()
        send_mail.assert_not_called()

    def test_ws_admin_can_still_invite_below_workspace_admin(
        self, organization, workspace
    ):
        client, _ = _make_ws_admin_client(
            organization, workspace, "ws-admin-ok@example.com"
        )
        target_email = "allowed-member@example.com"

        with patch("accounts.utils.email_helper"):
            response = client.post(
                INVITE_URL,
                {
                    "emails": [target_email],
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

        assert response.status_code == status.HTTP_200_OK
        assert OrganizationInvite.objects.filter(
            organization=organization, target_email=target_email
        ).exists()
