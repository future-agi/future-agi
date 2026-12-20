"""Regression tests for InviteResendAPIView canonical lock ordering."""

from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

INVITE_RESEND_URL = "/accounts/organization/invite/resend/"


@pytest.mark.django_db
def test_invite_resend_locks_account_then_membership_then_invite(api_client):
    """InviteResendAPIView acquires locks in account -> membership -> invite order."""
    org = Organization.objects.create(name="Resend Lock Order Org")
    owner = User.objects.create_user(
        email="owner-lock-order@example.com",
        password="TestPassword123!",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Default Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=workspace,
        role="Admin",
        level=Level.ADMIN,
        is_active=True,
    )

    invitee = User.objects.create_user(
        email="invitee-lock-order@example.com",
        password="TestPassword123!",
        name="Invitee",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
    )
    OrganizationMembership.objects.create(
        user=invitee,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=invitee.email,
        level=Level.MEMBER,
        status=InviteStatus.PENDING,
        invited_by=owner,
    )

    api_client.force_authenticate(user=owner)

    with (
        patch("accounts.views.rbac_views.send_invite_email"),
        CaptureQueriesContext(connection) as ctx,
    ):
        response = api_client.post(
            INVITE_RESEND_URL,
            {"invite_id": str(invite.id)},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.json()

    user_table = User._meta.db_table
    membership_table = OrganizationMembership._meta.db_table
    invite_table = OrganizationInvite._meta.db_table
    locked_tables = []
    for query in ctx.captured_queries:
        sql = query["sql"]
        upper = sql.upper()
        if "FOR UPDATE" not in upper and "FOR NO KEY UPDATE" not in upper:
            continue
        if f'"{user_table}"' in sql:
            locked_tables.append("user")
        elif f'"{membership_table}"' in sql:
            locked_tables.append("membership")
        elif f'"{invite_table}"' in sql:
            locked_tables.append("invite")

    assert locked_tables == ["user", "membership", "invite"], (
        f"Expected canonical lock order ['user', 'membership', 'invite'], "
        f"got {locked_tables}"
    )


@pytest.mark.django_db
def test_invite_resend_returns_400_if_invite_no_longer_pending_under_lock(api_client):
    """InviteResendAPIView refuses to resend if status leaves PENDING before lock."""
    org = Organization.objects.create(name="Resend Race Org")
    owner = User.objects.create_user(
        email="owner-resend-race@example.com",
        password="TestPassword123!",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email="race-invitee@example.com",
        level=Level.MEMBER,
        status=InviteStatus.PENDING,
        invited_by=owner,
    )

    api_client.force_authenticate(user=owner)

    def _accept_before_lock(email, **kwargs):
        OrganizationInvite.objects.filter(pk=invite.pk).update(
            status=InviteStatus.ACCEPTED
        )
        return None

    with (
        patch(
            "accounts.views.rbac_views.resolve_invite_account",
            side_effect=_accept_before_lock,
        ),
        patch("accounts.views.rbac_views.send_invite_email") as mock_send,
    ):
        response = api_client.post(
            INVITE_RESEND_URL,
            {"invite_id": str(invite.id)},
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    mock_send.assert_not_called()
