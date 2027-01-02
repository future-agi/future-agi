"""Tests that organization role reads reflect OrganizationMembership consistently."""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.serializers.workspace import UserListSerializer
from ai_tools.base import EmptyInput, ToolContext
from ai_tools.tools.users.list_organizations import ListOrganizationsTool
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from webhooks.notices import recipients

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _make_org_with_owner(prefix: str):
    org = Organization.objects.create(name=f"{prefix}-{uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    owner_om, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=owner,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=owner,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": owner_om,
            "is_active": True,
        },
    )
    return org, ws, owner


def _client_for(user, org, ws) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(org.id),
        HTTP_X_WORKSPACE_ID=str(ws.id),
    )
    return client


def test_user_list_and_manage_team_read_membership_role_not_stale_user_field():
    org, ws, owner = _make_org_with_owner("RoleSSOT")
    other_org, _other_ws, _other_owner = _make_org_with_owner("OtherOrg")

    # Primary member whose membership was promoted to Admin while User.organization_role
    # still holds Member.
    primary_member = User.objects.create_user(
        email=f"primary-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name="Primary Promoted",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    primary_om, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=primary_member,
        organization=org,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=primary_member,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": primary_om,
            "is_active": True,
        },
    )

    # Invited member who is Owner in their primary org, but Member in this org.
    invited_member = User.objects.create_user(
        email=f"invited-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name="Invited Member",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    invited_om, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=invited_member,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=invited_member,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": invited_om,
            "is_active": True,
        },
    )

    client = _client_for(owner, org, ws)

    list_resp = client.get("/accounts/user/list/", {"workspace_id": str(ws.id)})
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
    rows = list_resp.json()["results"]
    by_id = {row["id"]: row for row in rows}
    assert by_id[str(primary_member.id)]["role"] == OrganizationRoles.ADMIN
    assert by_id[str(invited_member.id)]["role"] == OrganizationRoles.MEMBER

    team_resp = client.get(f"/accounts/team/users/?workspace_id={ws.id}")
    assert team_resp.status_code == status.HTTP_200_OK, team_resp.content
    team_rows = team_resp.json()["result"]["results"]
    team_by_id = {row["id"]: row for row in team_rows}
    assert team_by_id[str(primary_member.id)]["role"] == OrganizationRoles.ADMIN
    assert team_by_id[str(invited_member.id)]["role"] == OrganizationRoles.MEMBER

    ser = UserListSerializer(primary_member, context={"organization": org})
    assert ser.data["role"] == OrganizationRoles.ADMIN


def test_user_info_and_list_organizations_reflect_membership_level():
    org, ws, _owner = _make_org_with_owner("ProfileSSOT")
    second_org, _ws2, _owner2 = _make_org_with_owner("SecondSSOT")

    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name="Profile Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=org,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=second_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )

    client = _client_for(member, org, ws)
    info_resp = client.get("/accounts/user-info/")
    assert info_resp.status_code == status.HTTP_200_OK, info_resp.content
    assert info_resp.json()["organization_role"] == OrganizationRoles.ADMIN

    tool = ListOrganizationsTool()
    ctx = ToolContext(user=member, organization=org, workspace=ws)
    tool_result = tool.execute(EmptyInput(), ctx)
    assert tool_result.is_error is False
    assert tool_result.data is not None
    orgs_by_id = {entry["id"]: entry for entry in tool_result.data["organizations"]}
    assert orgs_by_id[str(org.id)]["role"] == OrganizationRoles.ADMIN
    assert orgs_by_id[str(second_org.id)]["role"] == OrganizationRoles.MEMBER_VIEW_ONLY


def test_webhook_notice_recipients_ignore_stale_user_organization_role():
    org, _ws, owner = _make_org_with_owner("WebhookSSOT")
    demoted = User.objects.create_user(
        email=f"demoted-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name="Demoted Former Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=demoted,
        organization=org,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )

    ep = SimpleNamespace(owner_id=None, organization_id=org.id, workspace_id=None)
    emails = recipients(ep)
    assert owner.email in emails
    assert demoted.email not in emails
