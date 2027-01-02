"""Creating an organization needs the user's own sign-in, not a support session."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import bearer_is_support_session
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

CREATE_URL = "/accounts/organizations/create/"
ADDITIONAL_URL = "/accounts/organizations/new/"
VIEWS = "accounts.views.organization_views"

both_routes = pytest.mark.parametrize(
    ("url", "name_field"),
    [(CREATE_URL, "organization_name"), (ADDITIONAL_URL, "name")],
    ids=["create", "new"],
)


@pytest.fixture
def provisioning():
    """Stand-ins for the steps that follow the database writes."""
    with (
        patch(f"{VIEWS}._provision_default_subscription") as subscription,
        patch(f"{VIEWS}._seed_selfhost_mcp_default") as mcp_default,
        patch(f"{VIEWS}.process_post_registration") as onboarding,
    ):
        yield SimpleNamespace(
            subscription=subscription,
            mcp_default=mcp_default,
            onboarding=onboarding,
        )


@pytest.fixture
def orgless_user(user):
    """A user whose only organization membership has ended."""
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(is_active=False)
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        is_active=False
    )
    return user


def _support_client(user, workspace=None):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    headers = {"HTTP_AUTHORIZATION": f"Bearer {access}"}
    if workspace is not None:
        headers["HTTP_X_ORGANIZATION_ID"] = str(workspace.organization_id)
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client = SignedInClient()
    client.credentials(**headers)
    return client


def _tenant_ids():
    """The ids of every row an organization is made of, across all organizations."""
    managers = {
        "organizations": Organization.objects,
        "organization_memberships": OrganizationMembership.no_workspace_objects,
        "workspaces": Workspace.no_workspace_objects,
        "workspace_memberships": WorkspaceMembership.no_workspace_objects,
        "api_keys": OrgApiKey.no_workspace_objects,
    }
    return {
        name: set(manager.values_list("pk", flat=True))
        for name, manager in managers.items()
    }


def _account_state(user):
    user.refresh_from_db()
    return user.organization_id, user.organization_role, user.config


def _assert_nothing_provisioned(provisioning):
    provisioning.subscription.assert_not_called()
    provisioning.mcp_default.assert_not_called()
    provisioning.onboarding.assert_not_called()


def _assert_support_session_creates_nothing(user, client, provisioning, url, body):
    tenant_ids = _tenant_ids()
    account = _account_state(user)

    response = client.post(url, body, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "support_session"
    assert payload["detail"] == RefusesSupportSession.message
    assert _tenant_ids() == tenant_ids
    assert _account_state(user) == account
    _assert_nothing_provisioned(provisioning)


def _assert_owned_organization(user, organization_id, workspace_id):
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization_id=organization_id
    )
    assert membership.is_active is True
    assert membership.role == OrganizationRoles.OWNER
    assert membership.level == Level.OWNER
    workspace = Workspace.no_workspace_objects.get(pk=workspace_id)
    assert str(workspace.organization_id) == organization_id
    assert workspace.is_default is True
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace, is_active=True
    ).exists()
    assert OrgApiKey.no_workspace_objects.filter(
        organization_id=organization_id, type="system"
    ).exists()


@both_routes
def test_support_session_cannot_create_an_organization_for_an_orgless_user(
    orgless_user, provisioning, url, name_field
):
    _assert_support_session_creates_nothing(
        orgless_user,
        _support_client(orgless_user),
        provisioning,
        url,
        {name_field: "Created by support"},
    )


@both_routes
def test_support_session_cannot_create_an_organization_for_a_member(
    user, workspace, provisioning, url, name_field
):
    _assert_support_session_creates_nothing(
        user,
        _support_client(user, workspace),
        provisioning,
        url,
        {name_field: "Created by support"},
    )


def test_signed_in_orgless_user_can_create_an_organization(orgless_user, provisioning):
    response = sign_in(orgless_user).post(
        CREATE_URL, {"organization_name": "Fresh start"}, format="json"
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    result = response.json()["result"]
    assert result["organization_name"] == "Fresh start"
    _assert_owned_organization(
        orgless_user, result["organization_id"], result["workspace_id"]
    )
    provisioning.subscription.assert_called_once()
    provisioning.onboarding.assert_called_once()


def test_signed_in_member_can_create_an_additional_organization(
    user, organization, workspace, provisioning
):
    response = sign_in(user, workspace=workspace).post(
        ADDITIONAL_URL, {"name": "Second team"}, format="json"
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    result = response.json()["result"]
    assert result["organization"]["name"] == "Second team"
    _assert_owned_organization(
        user, result["organization"]["id"], result["workspace"]["id"]
    )
    user.refresh_from_db()
    assert user.organization_id == organization.id
    provisioning.subscription.assert_called_once()


@both_routes
def test_api_key_refusal_asks_for_an_independent_session(
    user, organization, provisioning, url, name_field
):
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization, type="user", user=user
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    organization_ids = set(Organization.objects.values_list("pk", flat=True))

    response = client.post(url, {name_field: "Created by a key"}, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "permission_denied"
    assert payload["detail"] == (
        "An independent user session is required to create an organization."
    )
    assert set(Organization.objects.values_list("pk", flat=True)) == organization_ids
    _assert_nothing_provisioned(provisioning)
