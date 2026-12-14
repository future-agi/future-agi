"""Organization Admin/Owner authorization for gateway configuration mutations.

Gateway configuration, budgets, guardrails, MCP settings, reloads, and provider
changes apply across the organization. Workspace-level write access (Member or
Workspace Admin in one workspace) must not grant permission to change
organization-wide gateway settings.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.credential_manager import CredentialManager
from agentcc.views.gateway import AgentccGatewayViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import password_sign_in

GATEWAY_BASE = "/agentcc/gateways/default"
GATEWAY_CONFIG = f"{GATEWAY_BASE}/config/"
REMOVE_BUDGET = f"{GATEWAY_BASE}/remove-budget/"
SET_BUDGET = f"{GATEWAY_BASE}/set-budget/"
UPDATE_CONFIG = f"{GATEWAY_BASE}/update-config/"
TOGGLE_GUARDRAIL = f"{GATEWAY_BASE}/toggle-guardrail/"
UPDATE_GUARDRAIL = f"{GATEWAY_BASE}/update-guardrail/"
UPDATE_MCP_SERVER = f"{GATEWAY_BASE}/update-mcp-server/"
REMOVE_MCP_SERVER = f"{GATEWAY_BASE}/remove-mcp-server/"
UPDATE_MCP_GUARDRAILS = f"{GATEWAY_BASE}/update-mcp-guardrails/"
UPDATE_PROVIDER = f"{GATEWAY_BASE}/update-provider/"
REMOVE_PROVIDER = f"{GATEWAY_BASE}/remove-provider/"
RELOAD_GATEWAY = f"{GATEWAY_BASE}/reload/"

INITIAL_ORG_LIMIT = {"limit": 100, "on_exceed": "block"}
INITIAL_BUDGETS = {"enabled": True, "org_limit": INITIAL_ORG_LIMIT}
INITIAL_GUARDRAILS = {
    "rules": [
        {
            "name": "pii-detection",
            "enabled": True,
            "action": "block",
            "threshold": 0.8,
            "stage": "pre",
            "mode": "sync",
            "config": {},
        }
    ]
}
INITIAL_CACHE = {"enabled": False}
INITIAL_MCP = {
    "servers": {
        "mcp-primary": {
            "url": "https://mcp.example.com/rpc",
            "transport": "http",
        }
    }
}

CONFIG_MUTATIONS = [
    pytest.param(
        UPDATE_CONFIG,
        {"cache": {"enabled": True, "default_ttl": 60}},
        True,
        id="update-config",
    ),
    pytest.param(
        SET_BUDGET,
        {"level": "org_limit", "config": {"limit": 250, "on_exceed": "warn"}},
        True,
        id="set-budget",
    ),
    pytest.param(
        REMOVE_BUDGET,
        {"level": "org_limit"},
        True,
        id="remove-budget",
    ),
    pytest.param(
        TOGGLE_GUARDRAIL,
        {"name": "pii-detection", "enabled": False},
        True,
        id="toggle-guardrail",
    ),
    pytest.param(
        UPDATE_GUARDRAIL,
        {
            "name": "pii-detection",
            "config": {
                "enabled": False,
                "action": "flag",
                "stage": "pre",
                "threshold": 0.42,
                "mode": "sync",
                "config": {},
            },
        },
        True,
        id="update-guardrail",
    ),
    pytest.param(
        UPDATE_MCP_SERVER,
        {
            "server_id": "mcp-secondary",
            "config": {
                "url": "https://mcp-two.example.com/rpc",
                "transport": "http",
            },
        },
        True,
        id="update-mcp-server",
    ),
    pytest.param(
        REMOVE_MCP_SERVER,
        {"server_id": "mcp-primary"},
        True,
        id="remove-mcp-server",
    ),
    pytest.param(
        UPDATE_MCP_GUARDRAILS,
        {"config": {"enabled": True, "blocked_tools": ["shell"]}},
        True,
        id="update-mcp-guardrails",
    ),
    pytest.param(
        RELOAD_GATEWAY,
        {},
        False,
        id="reload",
    ),
]


def _create_member(
    organization,
    *,
    org_role,
    org_level,
    workspace,
    ws_role,
    ws_level,
    primary_org=None,
    primary_org_role=None,
):
    home_org = primary_org or organization
    home_role = primary_org_role or org_role
    account = User.objects.create_user(
        email=f"gw-role-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Gateway Role User",
        organization=home_org,
        organization_role=home_role,
    )
    if primary_org is not None and primary_org.id != organization.id:
        OrganizationMembership.no_workspace_objects.create(
            user=account,
            organization=primary_org,
            role=home_role,
            level=Level.ORG_STRING_TO_LEVEL.get(home_role, Level.OWNER),
            is_active=True,
        )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=account,
        workspace=workspace,
        role=ws_role,
        level=ws_level,
        organization_membership=membership,
        is_active=True,
    )
    return account


def _create_provider(
    organization,
    provider_name,
    *,
    display_name,
    workspace=None,
):
    clear_workspace_context()
    row = AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider_name=provider_name,
        display_name=display_name,
        api_format="openai",
        encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-gw-test"}),
    )
    # Pin workspace explicitly so thread-local context never rewrites workspace=None.
    AgentccProviderCredential.no_workspace_objects.filter(pk=row.pk).update(
        workspace=workspace
    )
    row.refresh_from_db()
    assert row.workspace_id == (workspace.id if workspace is not None else None)
    return row


def _read_config_from_workspace_b(reader_b, workspace_b):
    client_b = password_sign_in(reader_b, workspace_b)
    response = client_b.get(GATEWAY_CONFIG)
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


@pytest.fixture
def gateway_mocks():
    fake_client = MagicMock()
    fake_client.health_check.return_value = {}
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True) as mock_push,
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=fake_client,
        ),
    ):
        yield mock_push


@pytest.fixture
def two_workspace_gateway(organization, user):
    clear_workspace_context()
    workspace_a = Workspace.objects.create(
        name="Gateway Workspace A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    workspace_b = Workspace.objects.create(
        name="Gateway Workspace B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    initial_config = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        budgets=INITIAL_BUDGETS,
        guardrails=INITIAL_GUARDRAILS,
        cache=INITIAL_CACHE,
        mcp=INITIAL_MCP,
    )
    org_provider = _create_provider(
        organization,
        "org-openai",
        display_name="Org OpenAI",
        workspace=None,
    )
    ws_a_provider = _create_provider(
        organization,
        "ws-a-openai",
        display_name="Workspace A OpenAI",
        workspace=workspace_a,
    )
    member_a_writer = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace_a,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    member_a_ws_admin = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace_a,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    legacy_ws_admin_a = _create_member(
        organization,
        org_role=OrganizationRoles.WORKSPACE_ADMIN,
        org_level=Level.ADMIN,
        workspace=workspace_a,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    viewer_a = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        workspace=workspace_a,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )
    reader_b = _create_member(
        organization,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        workspace=workspace_b,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    org_admin = _create_member(
        organization,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        workspace=workspace_a,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    org_owner = _create_member(
        organization,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        workspace=workspace_a,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
    )
    return SimpleNamespace(
        organization=organization,
        workspace_a=workspace_a,
        workspace_b=workspace_b,
        initial_config=initial_config,
        org_provider=org_provider,
        ws_a_provider=ws_a_provider,
        member_a_writer=member_a_writer,
        member_a_ws_admin=member_a_ws_admin,
        legacy_ws_admin_a=legacy_ws_admin_a,
        viewer_a=viewer_a,
        reader_b=reader_b,
        org_admin=org_admin,
        org_owner=org_owner,
    )


@pytest.mark.integration
@pytest.mark.api
class TestGatewayOrgAdminMutations:
    @pytest.mark.parametrize(
        "actor_attr",
        [
            "member_a_writer",
            "member_a_ws_admin",
            "legacy_ws_admin_a",
            "viewer_a",
        ],
    )
    def test_workspace_a_non_admin_cannot_remove_org_budget(
        self, two_workspace_gateway, gateway_mocks, actor_attr
    ):
        env = two_workspace_gateway
        actor = getattr(env, actor_attr)
        client_a = password_sign_in(actor, env.workspace_a)

        response = client_a.post(REMOVE_BUDGET, {"level": "org_limit"}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=env.organization, deleted=False
            ).count()
            == 1
        )
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=env.organization, is_active=True, deleted=False
        )
        assert active.version == 1
        assert active.budgets["org_limit"] == INITIAL_ORG_LIMIT
        gateway_mocks.assert_not_called()

        config_b = _read_config_from_workspace_b(env.reader_b, env.workspace_b)
        assert config_b["version"] == 1
        assert config_b["budgets"]["org_limit"] == INITIAL_ORG_LIMIT

    @pytest.mark.parametrize("actor_attr", ["org_admin", "org_owner"])
    def test_org_admin_and_owner_can_remove_org_budget(
        self, two_workspace_gateway, gateway_mocks, actor_attr
    ):
        env = two_workspace_gateway
        actor = getattr(env, actor_attr)
        client_a = password_sign_in(actor, env.workspace_a)

        response = client_a.post(REMOVE_BUDGET, {"level": "org_limit"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["budget"] == "org_limit"
        assert result["action"] == "removed"
        assert result["version"] == 2
        gateway_mocks.assert_called_once()

        config_b = _read_config_from_workspace_b(env.reader_b, env.workspace_b)
        assert config_b["version"] == 2
        assert "org_limit" not in config_b["budgets"]

    @pytest.mark.parametrize(
        ("path", "payload", "bumps_version"),
        CONFIG_MUTATIONS,
    )
    def test_org_wide_config_mutations_require_org_admin(
        self,
        two_workspace_gateway,
        gateway_mocks,
        path,
        payload,
        bumps_version,
    ):
        env = two_workspace_gateway

        for actor in (env.member_a_writer, env.member_a_ws_admin):
            client_a = password_sign_in(actor, env.workspace_a)
            denied = client_a.post(path, payload, format="json")
            assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.content

        assert (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=env.organization, deleted=False
            ).count()
            == 1
        )
        active_before = AgentccOrgConfig.no_workspace_objects.get(
            organization=env.organization, is_active=True, deleted=False
        )
        assert active_before.version == 1
        assert active_before.budgets == INITIAL_BUDGETS
        assert active_before.guardrails == INITIAL_GUARDRAILS
        assert active_before.cache == INITIAL_CACHE
        assert active_before.mcp == INITIAL_MCP
        gateway_mocks.assert_not_called()

        config_b = _read_config_from_workspace_b(env.reader_b, env.workspace_b)
        assert config_b["version"] == 1
        assert config_b["budgets"]["org_limit"] == INITIAL_ORG_LIMIT

        admin_client = password_sign_in(env.org_admin, env.workspace_a)
        allowed = admin_client.post(path, payload, format="json")

        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        gateway_mocks.assert_called_once()
        active_after = AgentccOrgConfig.no_workspace_objects.get(
            organization=env.organization, is_active=True, deleted=False
        )
        expected_version = 2 if bumps_version else 1
        assert active_after.version == expected_version

    def test_provider_mutations_require_org_admin(
        self, two_workspace_gateway, gateway_mocks
    ):
        env = two_workspace_gateway
        member_requests = [
            (REMOVE_PROVIDER, {"name": "org-openai"}),
            (REMOVE_PROVIDER, {"name": "ws-a-openai"}),
            (
                UPDATE_PROVIDER,
                {"name": "org-openai", "config": {"display_name": "Member Edit"}},
            ),
            (
                UPDATE_PROVIDER,
                {"name": "ws-a-openai", "config": {"display_name": "Member Edit"}},
            ),
            (
                UPDATE_PROVIDER,
                {
                    "name": "member-created-provider",
                    "config": {
                        "api_key": "sk-member-blocked",
                        "api_format": "openai",
                        "display_name": "Unauthorized Provider",
                    },
                },
            ),
        ]

        for actor in (env.member_a_writer, env.member_a_ws_admin):
            client_a = password_sign_in(actor, env.workspace_a)
            for path, payload in member_requests:
                denied = client_a.post(path, payload, format="json")
                assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.content

        env.org_provider.refresh_from_db()
        env.ws_a_provider.refresh_from_db()
        assert env.org_provider.deleted is False
        assert env.org_provider.display_name == "Org OpenAI"
        assert env.ws_a_provider.deleted is False
        assert env.ws_a_provider.display_name == "Workspace A OpenAI"
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=env.organization,
            provider_name="member-created-provider",
        ).exists()
        gateway_mocks.assert_not_called()

        config_b = _read_config_from_workspace_b(env.reader_b, env.workspace_b)
        assert config_b["providers"]["org-openai"]["display_name"] == "Org OpenAI"

        admin_client = password_sign_in(env.org_admin, env.workspace_a)
        updated = admin_client.post(
            UPDATE_PROVIDER,
            {"name": "org-openai", "config": {"display_name": "Admin OpenAI"}},
            format="json",
        )
        assert updated.status_code == status.HTTP_200_OK, updated.content
        env.org_provider.refresh_from_db()
        assert env.org_provider.display_name == "Admin OpenAI"
        config_b = _read_config_from_workspace_b(env.reader_b, env.workspace_b)
        assert config_b["providers"]["org-openai"]["display_name"] == "Admin OpenAI"

        removed = admin_client.post(
            REMOVE_PROVIDER, {"name": "org-openai"}, format="json"
        )
        assert removed.status_code == status.HTTP_200_OK, removed.content
        env.org_provider.refresh_from_db()
        assert env.org_provider.deleted is True
        config_b = _read_config_from_workspace_b(env.reader_b, env.workspace_b)
        assert "org-openai" not in config_b["providers"]
        assert gateway_mocks.call_count == 2

    def test_owner_of_other_org_cannot_mutate_resolved_org_as_member(
        self, two_workspace_gateway, gateway_mocks
    ):
        env = two_workspace_gateway
        other_org = Organization.objects.create(name="Gateway Other Org")
        cross_org_member = _create_member(
            env.organization,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            workspace=env.workspace_a,
            ws_role=OrganizationRoles.WORKSPACE_ADMIN,
            ws_level=Level.WORKSPACE_ADMIN,
            primary_org=other_org,
            primary_org_role=OrganizationRoles.OWNER,
        )
        client_a = password_sign_in(cross_org_member, env.workspace_a)

        for path, payload in (
            (REMOVE_BUDGET, {"level": "org_limit"}),
            (UPDATE_CONFIG, {"cache": {"enabled": True}}),
            (REMOVE_PROVIDER, {"name": "org-openai"}),
        ):
            denied = client_a.post(path, payload, format="json")
            assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.content

        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=env.organization, is_active=True, deleted=False
        )
        assert active.version == 1
        assert active.budgets["org_limit"] == INITIAL_ORG_LIMIT
        env.org_provider.refresh_from_db()
        assert env.org_provider.deleted is False
        gateway_mocks.assert_not_called()

        config_b = _read_config_from_workspace_b(env.reader_b, env.workspace_b)
        assert config_b["version"] == 1
        assert config_b["budgets"]["org_limit"] == INITIAL_ORG_LIMIT

    @pytest.mark.parametrize(
        ("action_name", "path", "payload"),
        [
            ("remove_budget", REMOVE_BUDGET, {"level": "org_limit"}),
            (
                "set_budget",
                SET_BUDGET,
                {"level": "org_limit", "config": {"limit": 50, "on_exceed": "warn"}},
            ),
            ("update_config", UPDATE_CONFIG, {"cache": {"enabled": True}}),
            ("remove_provider", REMOVE_PROVIDER, {"name": "org-openai"}),
            (
                "update_provider",
                UPDATE_PROVIDER,
                {"name": "org-openai", "config": {"display_name": "No Org"}},
            ),
            ("reload", RELOAD_GATEWAY, {}),
        ],
    )
    def test_missing_resolved_organization_fails_closed(
        self, two_workspace_gateway, gateway_mocks, action_name, path, payload
    ):
        env = two_workspace_gateway
        clear_workspace_context()
        request = APIRequestFactory().post(path, payload, format="json")
        request.organization = None
        request.workspace = None
        force_authenticate(request, user=env.org_owner)

        response = AgentccGatewayViewSet.as_view({"post": action_name})(
            request, pk="default"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
        assert (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=env.organization, deleted=False
            ).count()
            == 1
        )
        env.org_provider.refresh_from_db()
        assert env.org_provider.deleted is False
        gateway_mocks.assert_not_called()


ORG_CONFIGS = "/agentcc/org-configs/"
PROVIDER_CREDENTIALS = "/agentcc/provider-credentials/"
ROUTING_POLICIES = "/agentcc/routing-policies/"


def _viewset_write_requests(env):
    """Every write route of the org-config, provider-credential and
    routing-policy viewsets, keyed to existing rows where one exists."""
    config_id = env.initial_config.id
    provider_id = env.org_provider.id
    policy_id = uuid.uuid4()
    return [
        ("post", ORG_CONFIGS, {"cache": {"enabled": True}}),
        ("put", f"{ORG_CONFIGS}{config_id}/", {"cache": {"enabled": True}}),
        ("patch", f"{ORG_CONFIGS}{config_id}/", {"cache": {"enabled": True}}),
        ("delete", f"{ORG_CONFIGS}{config_id}/", None),
        ("post", f"{ORG_CONFIGS}{config_id}/activate/", {}),
        (
            "post",
            PROVIDER_CREDENTIALS,
            {
                "provider_name": "member-created-provider",
                "credentials": {"api_key": "sk-member-blocked"},
            },
        ),
        ("put", f"{PROVIDER_CREDENTIALS}{provider_id}/", {"display_name": "Member"}),
        ("patch", f"{PROVIDER_CREDENTIALS}{provider_id}/", {"display_name": "Member"}),
        ("delete", f"{PROVIDER_CREDENTIALS}{provider_id}/", None),
        (
            "post",
            f"{PROVIDER_CREDENTIALS}{provider_id}/rotate/",
            {"credentials": {"api_key": "sk-member-rotated"}},
        ),
        ("post", f"{PROVIDER_CREDENTIALS}fetch_models/", {"provider_name": "openai"}),
        ("post", ROUTING_POLICIES, {"name": "member-policy", "config": {}}),
        ("put", f"{ROUTING_POLICIES}{policy_id}/", {"name": "member-policy"}),
        ("patch", f"{ROUTING_POLICIES}{policy_id}/", {"name": "member-policy"}),
        ("delete", f"{ROUTING_POLICIES}{policy_id}/", None),
        ("post", f"{ROUTING_POLICIES}{policy_id}/activate/", {}),
        ("post", f"{ROUTING_POLICIES}sync/", {}),
    ]


@pytest.mark.integration
@pytest.mark.api
class TestGatewayResourceViewSetsRequireOrgAdmin:
    """The org-config, provider-credential and routing-policy viewsets change
    the same organization-wide gateway config, so their writes need the same
    organization Admin or Owner role as the gateway actions."""

    @pytest.mark.parametrize(
        "actor_attr",
        ["member_a_writer", "member_a_ws_admin", "legacy_ws_admin_a", "viewer_a"],
    )
    def test_non_admin_writes_are_refused_and_change_nothing(
        self, two_workspace_gateway, gateway_mocks, actor_attr
    ):
        env = two_workspace_gateway
        client_a = password_sign_in(getattr(env, actor_attr), env.workspace_a)

        for method, path, payload in _viewset_write_requests(env):
            send = getattr(client_a, method)
            response = (
                send(path) if payload is None else send(path, payload, format="json")
            )
            assert response.status_code == status.HTTP_403_FORBIDDEN, (
                method,
                path,
                response.content,
            )

        configs = AgentccOrgConfig.no_workspace_objects.filter(
            organization=env.organization, deleted=False
        )
        assert configs.count() == 1
        assert configs.get().is_active is True
        env.org_provider.refresh_from_db()
        assert env.org_provider.deleted is False
        assert env.org_provider.display_name == "Org OpenAI"
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=env.organization,
            provider_name="member-created-provider",
        ).exists()
        gateway_mocks.assert_not_called()

    def test_non_admin_can_still_read(self, two_workspace_gateway):
        env = two_workspace_gateway
        client_a = password_sign_in(env.member_a_writer, env.workspace_a)

        for path in (ORG_CONFIGS, PROVIDER_CREDENTIALS, ROUTING_POLICIES):
            response = client_a.get(path)
            assert response.status_code == status.HTTP_200_OK, (path, response.content)

    @pytest.mark.parametrize("actor_attr", ["org_admin", "org_owner"])
    def test_org_admin_and_owner_pass_the_role_check(
        self, two_workspace_gateway, gateway_mocks, actor_attr
    ):
        env = two_workspace_gateway
        client_a = password_sign_in(getattr(env, actor_attr), env.workspace_a)

        response = client_a.post(
            f"{ORG_CONFIGS}{env.initial_config.id}/activate/", {}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content

    def test_non_admin_cannot_probe_provider_names(
        self, two_workspace_gateway, gateway_mocks
    ):
        env = two_workspace_gateway
        client_a = password_sign_in(env.member_a_writer, env.workspace_a)

        for path, payload in (
            (REMOVE_PROVIDER, {"name": "no-such-provider"}),
            (REMOVE_PROVIDER, {"name": "org-openai"}),
            (
                UPDATE_PROVIDER,
                {"name": "no-such-provider", "config": {"display_name": "x"}},
            ),
        ):
            response = client_a.post(path, payload, format="json")
            # The role is checked first, so a missing provider and an existing
            # one answer the same.
            assert response.status_code == status.HTTP_403_FORBIDDEN, (
                path,
                payload,
                response.content,
            )
