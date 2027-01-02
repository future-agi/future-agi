"""Support sessions may read MCP credentials and OAuth clients, not write them.

An organization Admin's own sign-in and organization-wide API key write them.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.permissions import SAFE_METHODS
from rest_framework.views import APIView

from accounts.models import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.models import AgentccMCPCredential, AgentccOrgConfig
from agentcc.services import connector_oauth_discovery as discovery
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.credential_manager import decrypt_token
from agentcc.views.connector_mcp_oauth_app import (
    MCPOAuthAppView,
    MCPOAuthDiscoveryView,
)
from agentcc.views.connector_oauth_clients import (
    OAuthClientDetailView,
    OAuthClientListView,
    OAuthClientRotateView,
)
from agentcc.views.mcp_credentials import (
    MCPCredentialDetailView,
    MCPCredentialListView,
    MCPCredentialRotateView,
    MCPCredentialUseManagedView,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

CREDENTIALS_URL = "/agentcc/mcp/credentials/"
OAUTH_CLIENTS_URL = "/agentcc/connectors/oauth-clients/"
OAUTH_APP_URL = "/agentcc/connectors/apps/cal/oauth/"
OAUTH_DISCOVERY_URL = "/agentcc/connectors/apps/cal/oauth/discovery/"

CREDENTIAL_BODY = {"server_id": "github", "kind": "bearer", "value": "synthetic-v1"}
OAUTH_CLIENT_BODY = {
    "client_group": "github",
    "client_id": "synthetic-client",
    "client_secret": "synthetic-secret-v1",
}
OAUTH_APP_BODY = {
    "mode": "per_user",
    "registration": "manual",
    "client_id": "synthetic-app-client",
    "client_secret": "synthetic-app-secret",
}

VIEWS = [
    MCPCredentialListView,
    MCPCredentialDetailView,
    MCPCredentialRotateView,
    MCPCredentialUseManagedView,
    OAuthClientListView,
    OAuthClientDetailView,
    OAuthClientRotateView,
    MCPOAuthAppView,
    MCPOAuthDiscoveryView,
]


@pytest.fixture
def admin(organization, workspace):
    """An Admin of the organization, the lowest role that may write these."""
    return _make_workspace_user(
        organization,
        workspace,
        prefix="mcp-admin",
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )


@pytest.fixture
def gateway():
    """Stand in for the gateway: the config push and the credential purge."""
    with (
        patch(
            "agentcc.services.config_push.push_org_config", return_value=True
        ) as push,
        patch(
            "agentcc.services.gateway_admin.mcp_credentials.purge", return_value=True
        ) as purge,
    ):
        yield SimpleNamespace(push=push, purge=purge)


@pytest.fixture
def provider_discovery():
    """Stand in for the OAuth provider's published metadata."""
    found = discovery.Discovery(
        issuer="https://auth.cal.com",
        authorization_endpoint="https://auth.cal.com/authorize",
        token_endpoint="https://auth.cal.com/token",
        registration_endpoint="https://reg.cal.com/register",
        auth_methods=("client_secret_basic",),
    )
    with (
        patch.object(discovery, "discover", return_value=found) as configure,
        patch.object(connect, "discover", return_value=found) as check,
    ):
        yield SimpleNamespace(configure=configure, check=check)


@pytest.fixture
def mcp_config(organization):
    return AgentccOrgConfig.no_workspace_objects.create(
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


def _support_client(user, workspace) -> SignedInClient:
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _key_client(user, workspace, *, organization_wide: bool) -> SignedInClient:
    """Select the same workspace for both bound and organization-wide keys."""
    key = OrgApiKey.no_workspace_objects.create(
        name="synthetic-user-key",
        organization=user.organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    if organization_wide:
        # Clear the binding after save so workspace assignment cannot restore it.
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    client = SignedInClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _stored(organization):
    """Every credential and config version of the organization, as stored."""
    credentials = AgentccMCPCredential.objects.filter(organization=organization)
    configs = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    return (
        list(
            credentials.order_by("id").values_list(
                "id", "status", "version", "encrypted_secret", "rotated_at"
            )
        ),
        list(configs.order_by("version").values_list("version", "is_active", "mcp")),
    )


def _assert_support_refused(user, workspace, gateway, method, path, body=None):
    """A support session's request answers 403 and changes nothing."""
    client = _support_client(user, workspace)
    stored = _stored(user.organization)
    gateway.push.reset_mock()
    gateway.purge.reset_mock()

    response = getattr(client, method)(path, body, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"
    assert response.json()["detail"] == RefusesSupportSession.message
    assert _stored(user.organization) == stored
    gateway.push.assert_not_called()
    gateway.purge.assert_not_called()


def _create(client, path, body) -> str:
    response = client.post(path, body, format="json")
    assert response.status_code == status.HTTP_201_CREATED, response.content
    credential_id = response.json()["result"]["id"]
    assert isinstance(credential_id, str)
    return credential_id


def _secret(credential_id) -> str:
    row = AgentccMCPCredential.objects.get(pk=credential_id)
    return decrypt_token(row.encrypted_secret)


def _status(credential_id) -> str:
    return AgentccMCPCredential.objects.get(pk=credential_id).status


@pytest.mark.parametrize("view_class", VIEWS)
def test_only_changing_methods_refuse_support_sessions(view_class):
    refused = set()
    for method in APIView.http_method_names:
        view = view_class()
        view.request = SimpleNamespace(method=method.upper())
        if any(isinstance(p, RefusesSupportSession) for p in view.get_permissions()):
            refused.add(view.request.method)

    every_method = {method.upper() for method in APIView.http_method_names}
    assert refused == every_method - set(SAFE_METHODS)


class TestMCPCredentialSupportSession:
    def test_support_session_lists_credentials(
        self, admin, workspace, mcp_config, gateway
    ):
        own = sign_in(admin, workspace=workspace)
        credential_id = _create(own, CREDENTIALS_URL, CREDENTIAL_BODY)

        listed = _support_client(admin, workspace).get(CREDENTIALS_URL)

        assert listed.status_code == status.HTTP_200_OK, listed.content
        assert [row["id"] for row in listed.json()["results"]] == [credential_id]

    def test_support_session_cannot_create_credential(
        self, admin, workspace, mcp_config, gateway
    ):
        _assert_support_refused(
            admin, workspace, gateway, "post", CREDENTIALS_URL, CREDENTIAL_BODY
        )

        own = sign_in(admin, workspace=workspace)
        credential_id = _create(own, CREDENTIALS_URL, CREDENTIAL_BODY)
        assert _secret(credential_id) == "synthetic-v1"

    def test_support_session_cannot_rotate_credential(
        self, admin, workspace, mcp_config, gateway
    ):
        own = sign_in(admin, workspace=workspace)
        credential_id = _create(own, CREDENTIALS_URL, CREDENTIAL_BODY)
        path = f"{CREDENTIALS_URL}{credential_id}/rotate/"
        body = {"value": "synthetic-v2"}

        _assert_support_refused(admin, workspace, gateway, "post", path, body)
        assert _secret(credential_id) == "synthetic-v1"

        allowed = own.post(path, body, format="json")
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert _secret(credential_id) == "synthetic-v2"

    def test_support_session_cannot_revoke_credential(
        self, admin, workspace, mcp_config, gateway
    ):
        own = sign_in(admin, workspace=workspace)
        credential_id = _create(own, CREDENTIALS_URL, CREDENTIAL_BODY)
        path = f"{CREDENTIALS_URL}{credential_id}/"

        _assert_support_refused(admin, workspace, gateway, "delete", path)
        assert _status(credential_id) == AgentccMCPCredential.Status.ACTIVE

        allowed = own.delete(path)
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert _status(credential_id) == AgentccMCPCredential.Status.REVOKED

    def test_support_session_cannot_move_server_to_managed_billing(
        self, admin, workspace, mcp_config, gateway
    ):
        own = sign_in(admin, workspace=workspace)
        body = {**CREDENTIAL_BODY, "server_id": "fagi.web"}
        credential_id = _create(own, CREDENTIALS_URL, body)
        path = f"{CREDENTIALS_URL}fagi.web/use-managed/"

        _assert_support_refused(admin, workspace, gateway, "post", path, {})
        assert _status(credential_id) == AgentccMCPCredential.Status.ACTIVE

        allowed = own.post(path, {}, format="json")
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert credential_id in allowed.json()["result"]["revoked"]
        assert _status(credential_id) == AgentccMCPCredential.Status.REVOKED

    def test_admin_api_key_writes_credentials(
        self, admin, workspace, mcp_config, gateway
    ):
        client = _key_client(admin, workspace, organization_wide=True)
        credential_id = _create(client, CREDENTIALS_URL, CREDENTIAL_BODY)

        rotated = client.post(
            f"{CREDENTIALS_URL}{credential_id}/rotate/",
            {"value": "synthetic-v2"},
            format="json",
        )
        assert rotated.status_code == status.HTTP_200_OK, rotated.content
        assert _secret(credential_id) == "synthetic-v2"

        revoked = client.delete(f"{CREDENTIALS_URL}{credential_id}/")
        assert revoked.status_code == status.HTTP_200_OK, revoked.content
        assert _status(credential_id) == AgentccMCPCredential.Status.REVOKED


class TestOAuthClientSupportSession:
    def test_support_session_reads_oauth_clients(self, admin, workspace, gateway):
        own = sign_in(admin, workspace=workspace)
        client_id = _create(own, OAUTH_CLIENTS_URL, OAUTH_CLIENT_BODY)
        support = _support_client(admin, workspace)

        listed = support.get(OAUTH_CLIENTS_URL)
        detail = support.get(f"{OAUTH_CLIENTS_URL}{client_id}/")

        assert listed.status_code == status.HTTP_200_OK, listed.content
        assert [row["id"] for row in listed.json()["results"]] == [client_id]
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert detail.json()["result"]["id"] == client_id

    def test_support_session_cannot_create_oauth_client(
        self, admin, workspace, gateway
    ):
        _assert_support_refused(
            admin, workspace, gateway, "post", OAUTH_CLIENTS_URL, OAUTH_CLIENT_BODY
        )

        own = sign_in(admin, workspace=workspace)
        client_id = _create(own, OAUTH_CLIENTS_URL, OAUTH_CLIENT_BODY)
        assert _secret(client_id) == "synthetic-secret-v1"

    def test_support_session_cannot_rotate_oauth_client(
        self, admin, workspace, gateway
    ):
        own = sign_in(admin, workspace=workspace)
        client_id = _create(own, OAUTH_CLIENTS_URL, OAUTH_CLIENT_BODY)
        path = f"{OAUTH_CLIENTS_URL}{client_id}/rotate/"
        body = {"client_secret": "synthetic-secret-v2"}

        _assert_support_refused(admin, workspace, gateway, "post", path, body)
        assert _secret(client_id) == "synthetic-secret-v1"

        allowed = own.post(path, body, format="json")
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert _secret(client_id) == "synthetic-secret-v2"

    def test_support_session_cannot_revoke_oauth_client(
        self, admin, workspace, gateway
    ):
        own = sign_in(admin, workspace=workspace)
        client_id = _create(own, OAUTH_CLIENTS_URL, OAUTH_CLIENT_BODY)
        path = f"{OAUTH_CLIENTS_URL}{client_id}/"

        _assert_support_refused(admin, workspace, gateway, "delete", path)
        assert _status(client_id) == AgentccMCPCredential.Status.ACTIVE

        allowed = own.delete(path)
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert _status(client_id) == AgentccMCPCredential.Status.REVOKED

    def test_admin_api_key_creates_oauth_client(self, admin, workspace, gateway):
        client = _key_client(admin, workspace, organization_wide=True)

        client_id = _create(client, OAUTH_CLIENTS_URL, OAUTH_CLIENT_BODY)

        assert _secret(client_id) == "synthetic-secret-v1"


class TestCatalogOAuthAppSupportSession:
    def test_support_session_reads_oauth_app(self, admin, workspace):
        response = _support_client(admin, workspace).get(OAUTH_APP_URL)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["configured"] is False

    def test_support_session_cannot_configure_oauth_app(
        self, admin, workspace, gateway, provider_discovery
    ):
        _assert_support_refused(
            admin, workspace, gateway, "post", OAUTH_APP_URL, OAUTH_APP_BODY
        )
        provider_discovery.configure.assert_not_called()

        allowed = sign_in(admin, workspace=workspace).post(
            OAUTH_APP_URL, OAUTH_APP_BODY, format="json"
        )
        assert allowed.status_code == status.HTTP_201_CREATED, allowed.content
        assert allowed.json()["result"]["configured"] is True
        row = AgentccMCPCredential.objects.get(
            organization=admin.organization, server_id="server:cal"
        )
        assert decrypt_token(row.encrypted_secret) == "synthetic-app-secret"

    def test_support_session_cannot_run_oauth_discovery(
        self, admin, workspace, gateway, provider_discovery
    ):
        _assert_support_refused(
            admin, workspace, gateway, "post", OAUTH_DISCOVERY_URL, {}
        )
        provider_discovery.check.assert_not_called()

        allowed = sign_in(admin, workspace=workspace).post(
            OAUTH_DISCOVERY_URL, {}, format="json"
        )
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        provider_discovery.check.assert_called_once()

    def test_admin_api_key_configures_oauth_app(
        self, admin, workspace, gateway, provider_discovery
    ):
        client = _key_client(admin, workspace, organization_wide=True)
        response = client.post(OAUTH_APP_URL, OAUTH_APP_BODY, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["result"]["configured"] is True
