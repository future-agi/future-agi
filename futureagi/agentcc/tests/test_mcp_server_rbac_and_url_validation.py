"""Regression tests for MCP server Admin/Owner RBAC and file:///blocked-port validation."""

import uuid
from unittest.mock import patch

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from agentcc.services.outbound_settings import mcp_settings_error
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

BLOCKED_SCHEME_AND_PORT_URLS = [
    "file:///etc/passwd",
    "file://localhost/etc/passwd",
    "https://mcp.example.com:22/mcp",
    "https://mcp.example.com:25/mcp",
    "https://mcp.example.com:2375/mcp",
    "https://mcp.example.com:2376/mcp",
    "https://mcp.example.com:5432/mcp",
    "https://mcp.example.com:6379/mcp",
    "https://mcp.example.com:9000/mcp",
    "https://mcp.example.com:9200/mcp",
    "https://mcp.example.com:3306/mcp",
    "https://mcp.example.com:27017/mcp",
]


@pytest.mark.parametrize("bad_url", BLOCKED_SCHEME_AND_PORT_URLS)
def test_mcp_settings_error_rejects_file_scheme_and_blocked_ports(bad_url):
    reason = mcp_settings_error({"servers": {"bad": {"url": bad_url}}})
    assert reason is not None, f"expected {bad_url} to be rejected"


def _make_role_client(organization, workspace, org_role, level):
    suffix = uuid.uuid4().hex[:8]
    u = User.objects.create_user(
        email=f"mcp-{org_role.value.lower()}-{suffix}@example.com",
        password="testpassword123",
        name="MCP Tester",
        organization=organization,
        organization_role=org_role.value,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=u,
        organization=organization,
        defaults={"role": org_role.value, "level": level, "is_active": True},
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=u)
    client.set_workspace(workspace)
    return client


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestMCPServerRBACAndValidation:
    @pytest.mark.parametrize(
        "org_role,level",
        [
            (OrganizationRoles.MEMBER, Level.MEMBER),
            (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
        ],
    )
    def test_member_and_viewer_forbidden_from_managing_mcp_servers(
        self, organization, workspace, org_role, level
    ):
        client = _make_role_client(organization, workspace, org_role, level)

        resp_update = client.post(
            "/agentcc/gateways/default/update-mcp-server/",
            {
                "server_id": "srv-rbac",
                "config": {"url": "https://mcp.example.com/sse"},
            },
            format="json",
        )
        assert resp_update.status_code == 403

        resp_remove = client.post(
            "/agentcc/gateways/default/remove-mcp-server/",
            {"server_id": "srv-rbac"},
            format="json",
        )
        assert resp_remove.status_code == 403

        resp_guardrails = client.post(
            "/agentcc/gateways/default/update-mcp-guardrails/",
            {"config": {"enabled": True}},
            format="json",
        )
        assert resp_guardrails.status_code == 403

    @pytest.mark.parametrize(
        "org_role,level",
        [
            (OrganizationRoles.OWNER, Level.OWNER),
            (OrganizationRoles.ADMIN, Level.ADMIN),
        ],
    )
    def test_owner_and_admin_can_manage_mcp_servers_and_blocked_urls_rejected(
        self, organization, workspace, org_role, level
    ):
        client = _make_role_client(organization, workspace, org_role, level)

        with patch("agentcc.services.gateway_client.GatewayClient._request"):
            for bad_url in (
                "file:///etc/passwd",
                "https://mcp.example.com:22/mcp",
                "https://mcp.example.com:2375/mcp",
                "https://mcp.example.com:5432/mcp",
                "https://mcp.example.com:6379/mcp",
                "https://mcp.example.com:9000/mcp",
            ):
                bad_resp = client.post(
                    "/agentcc/gateways/default/update-mcp-server/",
                    {"server_id": "srv-bad", "config": {"url": bad_url}},
                    format="json",
                )
                assert bad_resp.status_code == 400, (
                    f"{bad_url} should be 400, got {bad_resp.status_code}: {bad_resp.content}"
                )

            ok_resp = client.post(
                "/agentcc/gateways/default/update-mcp-server/",
                {
                    "server_id": "srv-ok",
                    "config": {"url": "https://mcp.example.com/sse"},
                },
                format="json",
            )
            assert ok_resp.status_code == 200, ok_resp.json()

            rm_resp = client.post(
                "/agentcc/gateways/default/remove-mcp-server/",
                {"server_id": "srv-ok"},
                format="json",
            )
            assert rm_resp.status_code == 200, rm_resp.json()
