"""Uniform responses on legacy workspace invites and cancel-then-reinvite dual writes."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization, User, Workspace
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _normalized_invite_result(data):
    result = dict(data["result"])
    result["results"] = [
        {k: v for k, v in row.items() if k != "email"}
        for row in result.get("results", [])
    ]
    return result


def test_legacy_workspace_invite_returns_identical_response_for_other_org_and_unknown_address(
    organization, workspace
):
    other_org = Organization.objects.create(name="Other Invite Org")
    other_user = User.objects.create(
        email="elsewhere@example.com",
        name="Elsewhere User",
        organization=other_org,
        is_active=True,
    )
    ws_admin = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="legacy-ws-admin",
    )
    client = _jwt_client(ws_admin, organization=organization, workspace=workspace)

    with patch("accounts.views.workspace_management.email_helper"):
        other_resp = client.post(
            "/accounts/workspace/invite/",
            {
                "emails": [other_user.email],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
            },
            format="json",
        )
        unknown_resp = client.post(
            "/accounts/workspace/invite/",
            {
                "emails": ["unknown-recipient@example.com"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [str(workspace.id)],
            },
            format="json",
        )

    assert other_resp.status_code == status.HTTP_200_OK, other_resp.data
    assert unknown_resp.status_code == status.HTTP_200_OK, unknown_resp.data
    assert _normalized_invite_result(other_resp.data) == _normalized_invite_result(
        unknown_resp.data
    )

    other_user.refresh_from_db()
    assert other_user.organization_id == other_org.id
    assert not OrganizationMembership.all_objects.filter(
        user=other_user, organization=organization
    ).exists()
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=other_user, workspace=workspace
    ).exists()


def test_admin_reinvite_after_cancel_waits_for_accept_for_never_joined_and_other_org_accounts(
    organization, workspace, user
):
    other_org = Organization.objects.create(name="Active Elsewhere Org")
    other_ws = Workspace.objects.create(
        name="Active Elsewhere WS",
        organization=other_org,
        is_default=True,
        created_by=user,
    )
    active_elsewhere = _make_workspace_user(
        other_org,
        other_ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="active-elsewhere",
    )
    org_admin = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="reinvite-org-admin",
    )
    client = _jwt_client(org_admin, organization=organization, workspace=workspace)

    never_joined_email = "never-joined-reinvite@example.com"
    emails = [never_joined_email, active_elsewhere.email]

    for addr in emails:
        first = client.post(
            "/accounts/organization/invite/",
            {"emails": [addr], "org_level": Level.MEMBER},
            format="json",
        )
        assert first.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ), first.data

    # Cancel both pending invites (soft-deleting their membership rows).
    for addr in emails:
        invite = OrganizationInvite.objects.get(
            organization=organization,
            target_email=addr,
            status=InviteStatus.PENDING,
        )
        cancel = client.delete(
            "/accounts/organization/invite/cancel/",
            {"invite_id": str(invite.id)},
            format="json",
        )
        assert cancel.status_code == status.HTTP_200_OK, cancel.data

    # Re-invite both as an org Admin: both must wait for accept.
    for addr in emails:
        second = client.post(
            "/accounts/organization/invite/",
            {"emails": [addr], "org_level": Level.MEMBER},
            format="json",
        )
        assert second.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ), second.data

    for addr in emails:
        account = User.objects.get(email=addr)
        membership = OrganizationMembership.all_objects.get(
            user=account, organization=organization
        )
        assert membership.is_active is False, (
            f"re-invite after cancel activated membership immediately for {addr}"
        )
        assert OrganizationInvite.objects.filter(
            organization=organization,
            target_email=addr,
            status=InviteStatus.PENDING,
        ).exists()
