"""Organization updates require a person's own interactive sign-in."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import bearer_is_support_session
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.personal_keys import session_client_for
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient

UPDATE_URL = "/accounts/organizations/update/"


def _api_key_client(key):
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )
    return client


def _key(organization, user, workspace, key_type):
    return OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type=key_type,
        user=user if key_type in {"user", "mcp"} else None,
    )


def _assert_unchanged(response, organization, original_name, original_display_name):
    assert response.status_code == status.HTTP_403_FORBIDDEN
    organization.refresh_from_db()
    assert organization.name == original_name
    assert organization.display_name == original_display_name


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("role", "level", "key_type", "workspace_bound"),
    [
        (OrganizationRoles.OWNER, Level.OWNER, "user", False),
        (OrganizationRoles.OWNER, Level.OWNER, "user", True),
        (OrganizationRoles.OWNER, Level.OWNER, "system", False),
        (OrganizationRoles.OWNER, Level.OWNER, "mcp", False),
        (OrganizationRoles.ADMIN, Level.ADMIN, "user", False),
        (OrganizationRoles.ADMIN, Level.ADMIN, "user", True),
        (OrganizationRoles.ADMIN, Level.ADMIN, "system", False),
        (OrganizationRoles.ADMIN, Level.ADMIN, "mcp", False),
    ],
    ids=[
        "owner-personal-key",
        "owner-workspace-bound-key",
        "owner-system-key",
        "owner-mcp-key",
        "admin-personal-key",
        "admin-workspace-bound-key",
        "admin-system-key",
        "admin-mcp-key",
    ],
)
def test_api_keys_cannot_rename_an_organization(
    user, organization, workspace, role, level, key_type, workspace_bound
):
    user.organization_role = role
    user.save(update_fields=["organization_role"])
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=role, level=level)
    key_workspace = workspace if workspace_bound or key_type == "system" else None
    key = _key(organization, user, key_workspace, key_type)
    original_name = organization.name
    original_display_name = organization.display_name

    response = _api_key_client(key).patch(
        UPDATE_URL,
        {"name": "Changed by a key", "display_name": "Changed by a key"},
        format="json",
    )

    _assert_unchanged(response, organization, original_name, original_display_name)
    assert response.json()["code"] == "api_key_not_allowed"


@pytest.mark.django_db
def test_support_session_cannot_rename_an_organization(user, organization):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    original_name = organization.name
    original_display_name = organization.display_name

    response = client.patch(
        UPDATE_URL,
        {"name": "Changed by support", "display_name": "Changed by support"},
        format="json",
    )

    _assert_unchanged(response, organization, original_name, original_display_name)
    assert response.json()["code"] == "support_session"
    assert response.data["detail"] == RefusesSupportSession.message


@pytest.mark.django_db
def test_connected_app_session_cannot_rename_an_organization(auth_client, organization):
    original_name = organization.name
    original_display_name = organization.display_name

    response = auth_client.patch(
        UPDATE_URL,
        {
            "name": "Changed by connected app",
            "display_name": "Changed by connected app",
        },
        format="json",
    )

    _assert_unchanged(response, organization, original_name, original_display_name)
    assert response.json()["code"] == "api_key_not_allowed"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("role", "level"),
    [
        (OrganizationRoles.OWNER, Level.OWNER),
        (OrganizationRoles.ADMIN, Level.ADMIN),
    ],
    ids=["owner", "admin"],
)
def test_signed_in_owner_and_admin_can_rename_an_organization(
    user, organization, workspace, role, level
):
    user.organization_role = role
    user.save(update_fields=["organization_role"])
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=role, level=level)
    client = session_client_for(user, organization, workspace)

    response = client.patch(
        UPDATE_URL,
        {"name": f"Renamed by {role}", "display_name": f"Display {role}"},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    organization.refresh_from_db()
    assert organization.name == f"Renamed by {role}"
    assert organization.display_name == f"Display {role}"
