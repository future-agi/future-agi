"""Credential scope for reads and writes guarded by IsOrgGatewayAdmin."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework import status

from accounts.models import User, Workspace
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.models import (
    AgentccEEWorkspacePolicy,
    AgentccMCPCredential,
    AgentccOrgConfig,
)
from agentcc.permissions import (
    GATEWAY_ADMIN_MESSAGE,
    GATEWAY_ADMIN_SCOPE_MESSAGE,
    IsOrgGatewayAdmin,
)
from agentcc.services import ee_agent_key_policy as policy
from agentcc.tests.test_mcp_credentials_support_session import (
    CREDENTIAL_BODY,
    CREDENTIALS_URL,
    OAUTH_APP_BODY,
    OAUTH_APP_URL,
    OAUTH_CLIENT_BODY,
    OAUTH_CLIENTS_URL,
    OAUTH_DISCOVERY_URL,
    _key_client,
    _stored,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

PERSON_KEY_TYPES = ["user", "mcp"]
ADMIN_LEVELS = [Level.ADMIN, Level.OWNER]


def _key(key_type, *, workspace_id) -> SimpleNamespace:
    return SimpleNamespace(type=key_type, workspace_id=workspace_id)


def _request(level, **attributes) -> SimpleNamespace:
    """A request of a person who holds ``level`` in the request's organization."""
    user = SimpleNamespace(
        is_authenticated=True, get_membership_level=lambda _organization: level
    )
    return SimpleNamespace(
        user=user, organization=SimpleNamespace(id=uuid4()), **attributes
    )


def _admits(request) -> bool:
    return IsOrgGatewayAdmin().has_permission(request, None)


@pytest.mark.parametrize("level", ADMIN_LEVELS)
@pytest.mark.parametrize("key_type", PERSON_KEY_TYPES)
def test_a_key_of_one_workspace_is_not_an_organization_wide_caller(level, key_type):
    key = _key(key_type, workspace_id=uuid4())

    assert _admits(_request(level, org_api_key=key)) is False


@pytest.mark.parametrize("level", ADMIN_LEVELS)
@pytest.mark.parametrize(
    "attributes",
    [
        {},
        {"org_api_key": None},
        {"org_api_key": _key("user", workspace_id=None)},
        {"org_api_key": _key("system", workspace_id=None)},
        {"org_api_key": _key("system", workspace_id=uuid4())},
    ],
    ids=[
        "signed-in",
        "no-key",
        "organization-wide-key",
        "system-key",
        "system-key-default-workspace",
    ],
)
def test_organization_wide_callers_follow_the_role(level, attributes):
    assert _admits(_request(level, **attributes)) is True


@pytest.mark.parametrize("level", [None, Level.VIEWER, Level.MEMBER])
@pytest.mark.parametrize("workspace_id", [None, uuid4()], ids=["org", "workspace"])
def test_every_caller_needs_the_owner_or_admin_role(level, workspace_id):
    key = _key("user", workspace_id=workspace_id)

    assert _admits(_request(level)) is False
    assert _admits(_request(level, org_api_key=key)) is False


def test_a_member_gets_the_role_message():
    permission = IsOrgGatewayAdmin()

    assert permission.has_permission(_request(Level.MEMBER), None) is False
    assert permission.message == GATEWAY_ADMIN_MESSAGE


def _assert_scope_refused(response) -> None:
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["detail"] == GATEWAY_ADMIN_SCOPE_MESSAGE


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_an_owners_keys_read_credentials_and_an_organization_wide_key_writes_them(
    organization, user, workspace
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={
            "servers": {
                "github": {"url": "https://mcp.github.example/v1", "transport": "http"}
            },
            "managed_tools": {"enabled": True, "credentials": {}},
        },
    )
    of_workspace = _key_client(user, workspace, organization_wide=False)
    of_organization = _key_client(user, workspace, organization_wide=True)
    stored = AgentccMCPCredential.objects.filter(organization=organization)

    for client in (of_workspace, of_organization):
        listed = client.get(CREDENTIALS_URL)
        assert listed.status_code == status.HTTP_200_OK, listed.content

    with (
        patch("agentcc.services.config_push.push_org_config", return_value=True),
        patch(
            "agentcc.services.gateway_admin.mcp_credentials.purge", return_value=True
        ),
    ):
        refused = of_workspace.post(CREDENTIALS_URL, CREDENTIAL_BODY, format="json")
        _assert_scope_refused(refused)
        assert not stored.exists()

        created = of_organization.post(CREDENTIALS_URL, CREDENTIAL_BODY, format="json")
        assert created.status_code == status.HTTP_201_CREATED, created.content

    assert [str(row.pk) for row in stored] == [created.json()["result"]["id"]]


@pytest.fixture(params=ADMIN_LEVELS, ids=["admin", "owner"])
def key_user(request, user: User, workspace) -> User:
    if request.param == Level.OWNER:
        return user
    admin: User = _make_workspace_user(
        user.organization,
        workspace,
        prefix="gateway-admin",
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    return admin


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestAgentKeyPolicy:
    @pytest.fixture(autouse=True)
    def enable_provisioning(self, settings) -> None:
        settings.EE_SERVICE_PROVISIONING_ENABLED = True

    @pytest.mark.parametrize("same_workspace", [True, False], ids=["own", "other"])
    def test_bound_key_cannot_read_or_set_budget(
        self, key_user, workspace, same_workspace
    ):
        target = workspace
        if not same_workspace:
            target = Workspace.no_workspace_objects.create(
                name="Other workspace",
                organization=workspace.organization,
                created_by=key_user,
            )
        url = f"/agentcc/mcp/service/workspaces/{target.id}/agent-key-policy/"
        client = _key_client(key_user, workspace, organization_wide=False)
        body = {"budget_usd": "42.50", "budget_period": "weekly"}

        with patch.object(policy, "set_budget", wraps=policy.set_budget) as write:
            read = client.get(url)
            update = client.put(url, body, format="json")

        for response in (read, update):
            if same_workspace:
                _assert_scope_refused(response)
            else:
                # Authentication can reject a different workspace before the view.
                assert response.status_code == status.HTTP_403_FORBIDDEN
        write.assert_not_called()
        assert not AgentccEEWorkspacePolicy.objects.filter(
            organization=workspace.organization
        ).exists()

    def test_unbound_key_can_read_and_set_budget(self, key_user, workspace):
        url = f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-key-policy/"
        client = _key_client(key_user, workspace, organization_wide=True)
        body = {"budget_usd": "42.50", "budget_period": "weekly"}

        read = client.get(url)
        assert read.status_code == status.HTTP_200_OK, read.content
        assert read.json()["result"]["default"] is True

        update = client.put(url, body, format="json")
        assert update.status_code == status.HTTP_200_OK, update.content
        for response in (read, update):
            result = response.json()["result"]
            assert result["org_cap"] == policy.cap()
            assert result["live_agent_keys"] == 0
        row = AgentccEEWorkspacePolicy.objects.get(workspace=workspace)
        assert row.agent_key_budget_usd == Decimal("42.50")
        assert row.budget_period == "weekly"
        assert row.updated_by_id == key_user.id


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestBoundKeyOAuth:
    def test_cannot_list_or_create_oauth_clients(self, key_user, workspace):
        client = _key_client(key_user, workspace, organization_wide=False)
        before = _stored(key_user.organization)

        _assert_scope_refused(client.get(OAUTH_CLIENTS_URL))
        with patch("agentcc.services.mcp_credentials.create_oauth_client") as create:
            response = client.post(OAUTH_CLIENTS_URL, OAUTH_CLIENT_BODY, format="json")

        _assert_scope_refused(response)
        create.assert_not_called()
        assert _stored(key_user.organization) == before

    def test_cannot_configure_oauth_app_or_run_discovery(self, key_user, workspace):
        client = _key_client(key_user, workspace, organization_wide=False)
        before = _stored(key_user.organization)

        with (
            patch("agentcc.services.connector_mcp_oauth_app.configure") as configure,
            patch("agentcc.services.connector_mcp_oauth_app.test_discovery") as check,
        ):
            configured = client.post(OAUTH_APP_URL, OAUTH_APP_BODY, format="json")
            discovery = client.post(OAUTH_DISCOVERY_URL, {}, format="json")

        _assert_scope_refused(configured)
        _assert_scope_refused(discovery)
        configure.assert_not_called()
        check.assert_not_called()
        assert _stored(key_user.organization) == before
