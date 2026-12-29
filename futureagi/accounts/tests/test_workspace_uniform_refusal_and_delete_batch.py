"""Regression tests for uniform workspace refusal responses and bulk delete mid-batch authority."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from accounts.views import signup as signup_views
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.error_codes import get_error_message

pytestmark = pytest.mark.django_db


def _make_org_user(org, email, org_level):
    org_role = Level.to_org_string(org_level)
    user = User.objects.create_user(
        email=email,
        password="testpassword123",
        name=email.split("@")[0],
        organization=org,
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
    return user


def _auth_client(user, ws):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws)
    return client


def test_workspace_create_uses_uniform_refusal_for_other_org_address():
    """Workspace creation uses the uniform cannot-invite message instead of disclosing another org."""
    org_a = Organization.objects.create(name="WS Create Org A")
    org_b = Organization.objects.create(name="WS Create Org B")
    admin_a = _make_org_user(org_a, "admin-ws-create@example.com", Level.ADMIN)
    ws_a = Workspace.objects.create(
        name="Initial WS A",
        display_name="Initial WS A",
        organization=org_a,
        created_by=admin_a,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a,
        user=admin_a,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    other_user = _make_org_user(org_b, "external-create@example.com", Level.MEMBER)
    client = _auth_client(admin_a, ws_a)

    with patch("accounts.views.workspace.email_helper"):
        resp = client.post(
            "/accounts/workspaces/",
            {
                "name": "Uniform Create WS",
                "emails": ["external-create@example.com"],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
            },
            format="json",
        )

    assert resp.status_code == status.HTTP_201_CREATED
    body = resp.json()
    result = body["result"]
    assert result["other_org_users"] == []
    assert result["failed_users"] == [
        {
            "email": "external-create@example.com",
            "error": get_error_message("CANNOT_INVITE_ADDRESS"),
        }
    ]
    assert "another organization" not in str(body).lower()
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=other_user, workspace__organization=org_a
    ).exists()


def test_workspace_members_add_uses_uniform_refusal_for_other_org_address():
    """Adding a member from another org returns the uniform cannot-invite error case-insensitively."""
    org_a = Organization.objects.create(name="WS Add Org A")
    org_b = Organization.objects.create(name="WS Add Org B")
    admin_a = _make_org_user(org_a, "admin-ws-add@example.com", Level.ADMIN)
    ws_a = Workspace.objects.create(
        name="Target WS A",
        display_name="Target WS A",
        organization=org_a,
        created_by=admin_a,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a,
        user=admin_a,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    other_user = _make_org_user(org_b, "external-add@example.com", Level.MEMBER)
    other_user.is_active = False
    other_user.save(update_fields=["is_active"])

    client = _auth_client(admin_a, ws_a)
    resp = client.post(
        f"/accounts/workspaces/{ws_a.id}/members/",
        {
            "users": [
                {
                    "email": "External-Add@Example.com",
                    "role": OrganizationRoles.WORKSPACE_MEMBER,
                }
            ]
        },
        format="json",
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    body = resp.json()
    assert get_error_message("CANNOT_INVITE_ADDRESS") in str(body)
    assert "another organization" not in str(body).lower()


def test_bulk_delete_users_stops_after_actor_demoted_mid_batch():
    """A caller demoted mid-batch during /accounts/delete-users/ cannot remove subsequent targets."""
    org = Organization.objects.create(name="Bulk Delete Mid-Batch Org")
    owner = _make_org_user(org, "owner-batch@example.com", Level.OWNER)
    admin = _make_org_user(org, "admin-batch@example.com", Level.ADMIN)
    target_1 = _make_org_user(org, "target-1@example.com", Level.MEMBER)
    target_2 = _make_org_user(org, "target-2@example.com", Level.MEMBER)
    ws = Workspace.objects.create(
        name="Bulk Delete WS",
        display_name="Bulk Delete WS",
        organization=org,
        created_by=owner,
    )
    for member, ws_level in (
        (owner, Level.WORKSPACE_ADMIN),
        (admin, Level.WORKSPACE_ADMIN),
        (target_1, Level.WORKSPACE_MEMBER),
        (target_2, Level.WORKSPACE_MEMBER),
    ):
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=member,
            role=Level.to_ws_role(ws_level),
            level=ws_level,
            is_active=True,
        )

    real_delete = signup_views._delete_organization_user
    calls = {"count": 0}

    def demote_after_first(actor_id, target_user_id, organization):
        result = real_delete(actor_id, target_user_id, organization)
        calls["count"] += 1
        if calls["count"] == 1:
            OrganizationMembership.no_workspace_objects.filter(
                user=admin, organization=org, is_active=True
            ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
            User.objects.filter(pk=admin.pk).update(
                organization_role=OrganizationRoles.MEMBER
            )
        return result

    client = _auth_client(admin, ws)
    with patch.object(
        signup_views, "_delete_organization_user", side_effect=demote_after_first
    ):
        resp = client.delete(
            "/accounts/delete-users/",
            {"user_ids": [str(target_1.id), str(target_2.id)]},
            format="json",
        )

    assert resp.status_code == status.HTTP_200_OK
    entries = {entry["user_id"]: entry for entry in resp.json()}
    assert "message" in entries[str(target_1.id)]
    assert "error" in entries[str(target_2.id)]

    assert not OrganizationMembership.no_workspace_objects.filter(
        user=target_1, organization=org, is_active=True
    ).exists()
    assert OrganizationMembership.no_workspace_objects.filter(
        user=target_2, organization=org, is_active=True
    ).exists()
