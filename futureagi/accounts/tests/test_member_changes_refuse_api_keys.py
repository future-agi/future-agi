"""Members, invitations and roles are changed from a person's own sign-in.

An organization API key may read the member routes but not invite, change a
role, remove, reactivate, deactivate or delete anyone.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.exceptions import PermissionDenied

from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import RefuseOrgApiKeyChanges
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

REFUSAL_CODE = "api_key_session"


def _key(organization, workspace, user, key_type):
    return OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type=key_type,
        user=user if key_type in {"user", "mcp"} else None,
    )


def _with_key(client, key):
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _changes(workspace):
    member = uuid.uuid4()
    return [
        ("post", "/accounts/organization/invite/"),
        ("post", "/accounts/organization/invite/resend/"),
        ("delete", "/accounts/organization/invite/cancel/"),
        ("post", "/accounts/organization/invite/accept/"),
        ("post", "/accounts/organization/members/role/"),
        ("delete", "/accounts/organization/members/remove/"),
        ("post", "/accounts/organization/members/reactivate/"),
        ("post", f"/accounts/workspace/{workspace.id}/members/role/"),
        ("delete", f"/accounts/workspace/{workspace.id}/members/remove/"),
        ("post", f"/accounts/workspaces/{workspace.id}/members/"),
        ("delete", f"/accounts/workspaces/{workspace.id}/members/{member}/"),
        ("delete", f"/accounts/workspaces/{workspace.id}/"),
        ("post", "/accounts/workspace/invite/"),
        ("post", "/accounts/team/users/"),
        ("delete", f"/accounts/team/users/{member}/"),
        ("post", "/accounts/user/role/update/"),
        ("post", "/accounts/user/resend-invite/"),
        ("post", "/accounts/user/delete/"),
        ("post", "/accounts/user/deactivate/"),
        ("delete", "/accounts/delete-users/"),
        ("post", "/accounts/update-user/"),
        ("post", "/accounts/resend-invitation-emails/"),
    ]


def test_permission_refuses_a_change_made_with_an_api_key():
    request = SimpleNamespace(method="POST", org_api_key=object())

    with pytest.raises(PermissionDenied) as refused:
        RefuseOrgApiKeyChanges().has_permission(request, view=None)

    assert refused.value.get_codes() == REFUSAL_CODE


def test_permission_lets_an_api_key_read():
    request = SimpleNamespace(method="GET", org_api_key=object())

    assert RefuseOrgApiKeyChanges().has_permission(request, view=None) is True


def test_permission_lets_a_person_change():
    request = SimpleNamespace(method="POST")

    assert RefuseOrgApiKeyChanges().has_permission(request, view=None) is True


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("key_type", ["system", "user"])
def test_api_key_cannot_invite_an_owner(
    api_client, user, organization, workspace, key_type
):
    key = _key(organization, workspace, user, key_type)

    response = _with_key(api_client, key).post(
        "/accounts/organization/invite/",
        {
            "emails": ["invited-by-key@futureagi.com"],
            "org_level": Level.OWNER,
            "workspace_access": [
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
            ],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()
    assert not OrganizationInvite.objects.filter(
        target_email="invited-by-key@futureagi.com"
    ).exists()
    assert not User.objects.filter(email="invited-by-key@futureagi.com").exists()


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("key_type", ["user", "mcp", "system"])
def test_api_key_cannot_change_members_roles_or_invitations(
    api_client, user, organization, workspace, key_type
):
    key = _key(organization, workspace, user, key_type)
    client = _with_key(api_client, key)

    for method, path in _changes(workspace):
        response = getattr(client, method)(path, {}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN, path
        assert REFUSAL_CODE in response.content.decode(), path

    user.refresh_from_db()
    assert user.is_active is True


@pytest.mark.integration
@pytest.mark.django_db
def test_api_key_cannot_create_a_workspace_with_members(
    api_client, user, organization, workspace, monkeypatch
):
    # The plan's workspace limit is checked before the invite; this test is
    # about the invite, so the organization has room for another workspace.
    monkeypatch.setattr(
        "accounts.views.workspace.enforce_workspace_plan_limit", lambda org: None
    )
    key = _key(organization, workspace, None, "system")

    response = _with_key(api_client, key).post(
        "/accounts/workspaces/",
        {
            "name": "Created by a key",
            "emails": ["joins-by-key@futureagi.com"],
            "role": "Workspace Member",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()
    assert not Workspace.objects.filter(name="Created by a key").exists()
    assert not User.objects.filter(email="joins-by-key@futureagi.com").exists()


@pytest.mark.integration
@pytest.mark.django_db
def test_api_key_cannot_delete_a_workspace(api_client, user, organization, workspace):
    other = Workspace.objects.create(
        name="Kept", organization=organization, is_active=True, created_by=user
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=other,
        role="Workspace Owner",
        level=Level.OWNER,
        is_active=True,
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=user, organization=organization
        ),
    )
    key = _key(organization, workspace, None, "system")

    response = _with_key(api_client, key).delete(f"/accounts/workspaces/{other.id}/")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()
    other.refresh_from_db()
    assert other.is_active is True
    assert WorkspaceMembership.no_workspace_objects.filter(
        workspace=other, is_active=True
    ).exists()


@pytest.mark.integration
@pytest.mark.django_db
def test_api_key_cannot_change_a_role_through_update_user(
    api_client, user, organization, workspace
):
    member = User.objects.create_user(
        email="stays-member@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    key = _key(organization, workspace, None, "system")

    response = _with_key(api_client, key).post(
        "/accounts/update-user/",
        {"user_id": str(member.id), "organization_role": OrganizationRoles.OWNER},
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSAL_CODE in response.content.decode()
    member.refresh_from_db()
    assert member.organization_role == OrganizationRoles.MEMBER
    membership = OrganizationMembership.no_workspace_objects.get(
        user=member, organization=organization
    )
    assert membership.level == Level.MEMBER


@pytest.mark.integration
@pytest.mark.django_db
def test_api_key_still_reads_members(api_client, user, organization, workspace):
    key = _key(organization, workspace, None, "system")
    client = _with_key(api_client, key)

    members = client.get("/accounts/organization/members/")
    workspace_members = client.get(f"/accounts/workspaces/{workspace.id}/members/")

    assert members.status_code == status.HTTP_200_OK
    assert user.email in members.content.decode()
    assert workspace_members.status_code == status.HTTP_200_OK
    assert user.email in workspace_members.content.decode()
