"""Support sessions may read routing policies, not change or sync them.

Routing policies apply to the whole organization. A change needs the Member role
or above and a caller that is not a session support started for the user.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.user import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.views.routing_policy import AgentccRoutingPolicyViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.integration, pytest.mark.api]

URL = "/agentcc/routing-policies/"
POLICY_NAME = "primary-routing"
POLICY_BODY = {"name": POLICY_NAME, "config": {"strategy": "round_robin"}}

ROLES = {
    "member": {
        "org_role": OrganizationRoles.MEMBER,
        "org_level": Level.MEMBER,
        "ws_role": OrganizationRoles.WORKSPACE_MEMBER,
        "ws_level": Level.WORKSPACE_MEMBER,
    },
    "admin": {
        "org_role": OrganizationRoles.ADMIN,
        "org_level": Level.ADMIN,
        "ws_role": OrganizationRoles.WORKSPACE_ADMIN,
        "ws_level": Level.WORKSPACE_ADMIN,
    },
}


@pytest.fixture(params=sorted(ROLES))
def role_user(request, organization, workspace):
    return _make_workspace_user(
        organization, workspace, prefix="routing-policy", **ROLES[request.param]
    )


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization, workspace, prefix="routing-policy", **ROLES["member"]
    )


@pytest.fixture
def saved(organization, workspace):
    """An active gateway config, and a policy with version 1 of 2 active."""
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True
    )
    active, inactive = (
        AgentccRoutingPolicy.no_workspace_objects.create(
            organization=organization,
            name=POLICY_NAME,
            version=version,
            is_active=is_active,
            config={"strategy": "fastest"},
        )
        for version, is_active in ((1, True), (2, False))
    )
    return SimpleNamespace(active=active, inactive=inactive)


@pytest.fixture
def gateway_sync():
    with patch.object(
        AgentccRoutingPolicyViewSet, "_sync_routing_to_gateway", return_value=True
    ) as sync:
        yield sync


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _send(client, method, path, body, saved):
    url = URL + path.format(active=saved.active.id, inactive=saved.inactive.id)
    return getattr(client, method)(url, body, format="json")


def _saved_rows(organization):
    """Every policy and gateway config version; a deleted row drops out."""
    return [
        sorted(
            model.no_workspace_objects.filter(organization=organization).values_list(
                "id", "version", "is_active", "updated_at"
            )
        )
        for model in (AgentccRoutingPolicy, AgentccOrgConfig)
    ]


def _active_versions(organization):
    return list(
        AgentccRoutingPolicy.no_workspace_objects.filter(
            organization=organization, name=POLICY_NAME, is_active=True
        ).values_list("version", flat=True)
    )


@pytest.mark.parametrize(
    "method,path,body",
    [
        pytest.param("post", "", POLICY_BODY, id="create"),
        pytest.param("post", "{inactive}/activate/", {}, id="activate"),
        pytest.param("delete", "{active}/", None, id="destroy"),
        pytest.param("post", "sync/", {}, id="sync"),
        pytest.param("put", "{active}/", POLICY_BODY, id="update"),
        pytest.param("patch", "{active}/", POLICY_BODY, id="partial-update"),
    ],
)
def test_support_session_cannot_change_or_sync_policies(
    organization, workspace, role_user, saved, gateway_sync, method, path, body
):
    rows = _saved_rows(organization)

    response = _send(_support_client(role_user, workspace), method, path, body, saved)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"
    assert response.json()["detail"] == RefusesSupportSession.message
    assert _saved_rows(organization) == rows
    gateway_sync.assert_not_called()


@pytest.mark.parametrize(
    "method,path,body,active_versions",
    [
        pytest.param("post", "", POLICY_BODY, [3], id="create"),
        pytest.param("post", "{inactive}/activate/", {}, [2], id="activate"),
        pytest.param("delete", "{active}/", None, [], id="destroy"),
        pytest.param("post", "sync/", {}, [1], id="sync"),
    ],
)
def test_signed_in_member_or_admin_changes_and_syncs_policies(
    organization,
    workspace,
    role_user,
    saved,
    gateway_sync,
    method,
    path,
    body,
    active_versions,
):
    client = sign_in(role_user, workspace=workspace)

    response = _send(client, method, path, body, saved)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["gateway_synced"] is True
    assert _active_versions(organization) == active_versions
    gateway_sync.assert_called_once()


@pytest.mark.parametrize("client_for", [_support_client, sign_in])
def test_support_and_signed_in_sessions_read_policies(
    workspace, member, saved, client_for
):
    client = client_for(member, workspace=workspace)

    listed = client.get(URL)
    detail = client.get(f"{URL}{saved.active.id}/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert {row["id"] for row in listed.json()["result"]} == {
        str(saved.active.id),
        str(saved.inactive.id),
    }
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert detail.json()["result"]["id"] == str(saved.active.id)


def test_api_key_of_a_member_creates_a_policy(
    organization, workspace, member, saved, gateway_sync
):
    key = OrgApiKey.no_workspace_objects.create(
        name="routing policy key",
        organization=organization,
        workspace=workspace,
        type="user",
        user=member,
    )
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    response = client.post(URL, POLICY_BODY, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _active_versions(organization) == [3]
    gateway_sync.assert_called_once()
