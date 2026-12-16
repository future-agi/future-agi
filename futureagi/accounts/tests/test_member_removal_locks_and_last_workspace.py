"""Tests for account/membership row locking on full removals and the
last-workspace invariant across workspace-level member removal routes."""

import uuid
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

DELETE_USER_URL = "/accounts/user/delete/"
MEMBER_REMOVE_URL = "/accounts/organization/members/remove/"


def _make_org_and_workspaces():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"RemLockOrg-{suffix}")
    ws1 = Workspace.objects.create(name=f"RemWS1-{suffix}", organization=org)
    ws2 = Workspace.objects.create(name=f"RemWS2-{suffix}", organization=org)
    return org, ws1, ws2


def _make_member(
    org,
    workspaces,
    *,
    org_role=OrganizationRoles.MEMBER,
    org_level=Level.MEMBER,
    ws_role=OrganizationRoles.WORKSPACE_MEMBER,
    ws_level=Level.WORKSPACE_MEMBER,
    home_org=None,
):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"remlock-{suffix}@example.com",
        password="test-password-123!",
        name=f"Member {suffix}",
        organization=home_org or org,
        organization_role=org_role,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    for ws in workspaces:
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=user,
            role=ws_role,
            level=ws_level,
            is_active=True,
        )
    return user


def test_manage_team_full_removal_primary_and_invited_lock_account_and_membership():
    org, ws1, _ = _make_org_and_workspaces()
    other_org = Organization.objects.create(name=f"OtherOrg-{uuid.uuid4().hex[:8]}")
    owner = _make_member(
        org,
        [ws1],
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    primary_member = _make_member(org, [ws1])
    invited_member = _make_member(org, [ws1], home_org=other_org)

    client = APIClient()
    client.force_authenticate(user=owner)

    user_table = User._meta.db_table.upper()
    org_mem_table = OrganizationMembership._meta.db_table.upper()

    with CaptureQueriesContext(connection) as primary_ctx:
        resp_primary = client.delete(f"/accounts/team/users/{primary_member.id}/")
    assert resp_primary.status_code == 200, resp_primary.data
    primary_sql = [q["sql"].upper() for q in primary_ctx.captured_queries]
    assert any("UPDATE" in s and "FOR " in s and user_table in s for s in primary_sql)
    assert any("FOR UPDATE" in s and org_mem_table in s for s in primary_sql)

    with CaptureQueriesContext(connection) as invited_ctx:
        resp_invited = client.delete(f"/accounts/team/users/{invited_member.id}/")
    assert resp_invited.status_code == 200, resp_invited.data
    invited_sql = [q["sql"].upper() for q in invited_ctx.captured_queries]
    assert any("UPDATE" in s and "FOR " in s and user_table in s for s in invited_sql)
    assert any("FOR UPDATE" in s and org_mem_table in s for s in invited_sql)


def test_manage_team_full_removal_rolls_back_on_delete_failure():
    org, ws1, _ = _make_org_and_workspaces()
    owner = _make_member(
        org,
        [ws1],
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    member = _make_member(org, [ws1])

    client = APIClient()
    client.force_authenticate(user=owner)

    with (
        patch.object(User, "delete", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError, match="boom"),
    ):
        client.delete(f"/accounts/team/users/{member.id}/")

    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=ws1, is_active=True
    ).exists()


def test_delete_user_workspace_removal_refuses_removing_last_workspace():
    org, ws1, ws2 = _make_org_and_workspaces()
    owner = _make_member(
        org,
        [ws1, ws2],
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    member = _make_member(org, [ws1])

    client = APIClient()
    client.force_authenticate(user=owner)

    with patch(
        "accounts.views.workspace_management.get_current_workspace", return_value=ws1
    ):
        resp = client.post(DELETE_USER_URL, {"user_id": str(member.id)}, format="json")

    assert resp.status_code == 400, resp.data
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=ws1, is_active=True
    ).exists()

    # Once a second workspace exists, removing ws1 succeeds.
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws2,
        user=member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    with patch(
        "accounts.views.workspace_management.get_current_workspace", return_value=ws1
    ):
        ok_resp = client.post(
            DELETE_USER_URL, {"user_id": str(member.id)}, format="json"
        )
    assert ok_resp.status_code == 200, ok_resp.data


def test_manage_team_workspace_removal_refuses_removing_last_workspace():
    org, ws1, ws2 = _make_org_and_workspaces()
    other_org = Organization.objects.create(name=f"OtherOrg-{uuid.uuid4().hex[:8]}")
    owner = _make_member(
        org,
        [ws1, ws2],
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    primary_member = _make_member(org, [ws1])
    invited_member = _make_member(org, [ws1], home_org=other_org)

    client = APIClient()
    client.force_authenticate(user=owner)

    for target in (primary_member, invited_member):
        resp = client.delete(f"/accounts/team/users/{target.id}/?workspace_id={ws1.id}")
        assert resp.status_code == 400, resp.data
        assert WorkspaceMembership.no_workspace_objects.filter(
            user=target, workspace=ws1, is_active=True
        ).exists()


def test_member_remove_managed_workspaces_locks_workspace_rows_for_last_ws_check():
    org, ws1, ws2 = _make_org_and_workspaces()
    ws_admin = _make_member(
        org,
        [ws1],
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    member = _make_member(
        org,
        [ws1, ws2],
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )

    client = APIClient()
    client.force_authenticate(user=ws_admin)

    ws_mem_table = WorkspaceMembership._meta.db_table.upper()
    with CaptureQueriesContext(connection) as ctx:
        resp = client.delete(
            MEMBER_REMOVE_URL,
            {"user_id": str(member.id)},
            format="json",
            HTTP_X_WORKSPACE_ID=str(ws1.id),
        )

    assert resp.status_code == 200, resp.data
    sql_upper = [q["sql"].upper() for q in ctx.captured_queries]
    assert any("FOR UPDATE OF" in s and ws_mem_table in s for s in sql_upper)
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=ws2, is_active=True
    ).exists()
