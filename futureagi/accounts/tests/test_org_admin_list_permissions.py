import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import (
    _jwt_client,
    _make_workspace_user,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

ORG_ADMIN_LIST_ENDPOINTS = [
    "/accounts/organization/members/",
    "/mcp/sessions/",
]


def _make_org_admin(organization, workspace, prefix="org-admin-list"):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix=prefix,
    )


def _api_key_client(key, organization):
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )
    return client


@pytest.mark.parametrize("endpoint", ORG_ADMIN_LIST_ENDPOINTS)
def test_workspace_bound_key_is_refused(organization, workspace, endpoint):
    admin = _make_org_admin(organization, workspace, prefix="bound-key-admin")
    bound_key = OrgApiKey.objects.create(
        name="workspace-bound key",
        organization=organization,
        workspace=workspace,
        type="user",
        user=admin,
    )

    response = _api_key_client(bound_key, organization).get(endpoint)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data


@pytest.mark.parametrize("endpoint", ORG_ADMIN_LIST_ENDPOINTS)
def test_support_session_is_refused(organization, workspace, endpoint):
    admin = _make_org_admin(organization, workspace, prefix="sos-admin")
    tokens = start_sos_session(admin, source="test")
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )

    response = client.get(endpoint)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data


@pytest.mark.parametrize("endpoint", ORG_ADMIN_LIST_ENDPOINTS)
def test_unbound_admin_key_system_key_and_signed_in_admin_keep_access(
    organization, workspace, endpoint
):
    admin = _make_org_admin(organization, workspace, prefix="allowed-admin")
    unbound_key = OrgApiKey.objects.create(
        name="unbound admin key",
        organization=organization,
        type="user",
        user=admin,
    )
    OrgApiKey.objects.filter(pk=unbound_key.pk).update(workspace=None)
    system_key = OrgApiKey.objects.create(
        name="system key",
        organization=organization,
        type="system",
    )

    jwt_resp = _jwt_client(admin, organization, workspace).get(endpoint)
    unbound_resp = _api_key_client(unbound_key, organization).get(endpoint)
    system_resp = _api_key_client(system_key, organization).get(endpoint)

    assert jwt_resp.status_code == status.HTTP_200_OK, jwt_resp.data
    assert unbound_resp.status_code == status.HTTP_200_OK, unbound_resp.data
    assert system_resp.status_code == status.HTTP_200_OK, system_resp.data
