"""Integration and unit tests for catalog MCP OAuth discovery, app config, and helpers."""

from __future__ import annotations

import json
import uuid
from io import StringIO
from unittest.mock import patch

import pytest
import urllib3
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccMCPCredential, AgentccOrgConfig
from agentcc.services import connector_catalog_oauth as catalog_oauth
from agentcc.services import connector_k2, mcp_safe_fetch
from agentcc.services import connector_oauth_discovery as discovery
from agentcc.services import connector_org_app_oauth as org_app_oauth
from agentcc.services import connector_tool_listing as tool_listing
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.credential_manager import ENCRYPTED_PREFIX, decrypt_token
from agentcc.services.gateway_client import GatewayClientError
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]


def _make_org_and_client(role: str = OrganizationRoles.ADMIN, level: int = Level.ADMIN):
    org = Organization.objects.create(name=f"AppOAuthOrg-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name=f"AppOAuthWS-{uuid.uuid4().hex[:8]}", organization=org
    )
    user = User.objects.create_user(
        email=f"appoauth-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="App OAuth User",
        organization=org,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=role,
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws)
    return org, ws, user, client


def _fake_fetch_response(status: int, payload: dict[str, object]):
    return mcp_safe_fetch.FetchResponse(
        status=status,
        headers=urllib3.HTTPHeaderDict({"content-type": "application/json"}),
        content=json.dumps(payload).encode("utf-8"),
        url="https://example.test",
    )


def test_discovery_uses_safe_fetch_no_redirects_and_refuses_ssrf_or_missing_pkce():
    seen_calls: list[tuple[str, bool, float]] = []

    def fake_fetch(url: str, *, max_bytes: int, timeout: float, allow_redirects: bool):
        del max_bytes
        seen_calls.append((url, allow_redirects, timeout))
        if "oauth-protected-resource" in url:
            return _fake_fetch_response(
                200,
                {
                    "resource": "https://mcp.cal.com/mcp",
                    "authorization_servers": ["https://auth.cal.com"],
                    "scopes_supported": ["bookings:read"],
                },
            )
        return _fake_fetch_response(
            200,
            {
                "issuer": "https://auth.cal.com",
                "authorization_endpoint": "https://auth.cal.com/authorize",
                "token_endpoint": "https://auth.cal.com/token",
                "registration_endpoint": "https://reg.cal.com/register",
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"],
            },
        )

    with patch.object(mcp_safe_fetch, "fetch", side_effect=fake_fetch):
        found = discovery.discover("https://mcp.cal.com/mcp")

    assert found.issuer == "https://auth.cal.com"
    assert found.registration_endpoint == "https://reg.cal.com/register"
    assert discovery.registration_host(found.registration_endpoint) == "reg.cal.com"
    assert all(
        allow_redir is False and timeout > 0 for _, allow_redir, timeout in seen_calls
    )

    # SSRF egress refusal propagates as ConnectRefused 502 discovery_refused
    with patch.object(
        mcp_safe_fetch,
        "fetch",
        side_effect=mcp_safe_fetch.EgressRefused("forbidden"),
    ):
        with pytest.raises(discovery.ConnectRefused) as exc_info:
            discovery.discover("https://mcp.cal.com/mcp")
        assert exc_info.value.code == "discovery_refused"
        assert exc_info.value.status == 502

    # Missing PKCE S256 is refused
    def fake_no_pkce(url: str, **kwargs):
        del kwargs
        if "oauth-protected-resource" in url:
            return _fake_fetch_response(
                200,
                {
                    "resource": "https://mcp.cal.com/mcp",
                    "authorization_servers": ["https://auth.cal.com"],
                },
            )
        return _fake_fetch_response(
            200,
            {
                "issuer": "https://auth.cal.com",
                "authorization_endpoint": "https://auth.cal.com/authorize",
                "token_endpoint": "https://auth.cal.com/token",
                "code_challenge_methods_supported": ["plain"],
            },
        )

    with patch.object(mcp_safe_fetch, "fetch", side_effect=fake_no_pkce):
        with pytest.raises(discovery.ConnectRefused) as exc_info:
            discovery.discover("https://mcp.cal.com/mcp")
        assert exc_info.value.code == "discovery_failed"


def test_mcp_oauth_app_discovery_and_manual_configure_api():
    org, _, _, admin = _make_org_and_client()
    app_url = "/agentcc/connectors/apps/cal/oauth/"
    disc_url = "/agentcc/connectors/apps/cal/oauth/discovery/"

    initial = admin.get(app_url)
    assert initial.status_code == 200
    assert initial.json()["result"]["configured"] is False

    fake_found = discovery.Discovery(
        issuer="https://auth.cal.com",
        authorization_endpoint="https://auth.cal.com/authorize",
        token_endpoint="https://auth.cal.com/token",
        registration_endpoint="https://reg.cal.com/register",
        auth_methods=("client_secret_basic",),
    )
    with patch.object(connect, "discover", return_value=fake_found):
        disc_resp = admin.post(disc_url, {}, format="json")
    assert disc_resp.status_code == 200
    disc_body = disc_resp.json()["result"]
    assert disc_body["issuer"] == "https://auth.cal.com"
    assert disc_body["dcr_supported"] is True
    assert disc_body["pkce_s256"] is True
    assert disc_body["registration_host"] == "reg.cal.com"

    # Configure manual client credentials and verify Fernet encryption + config save
    secret_value = "cal-manual-client-secret-xyz"
    with (
        patch.object(discovery, "discover", return_value=fake_found),
        patch(
            "agentcc.services.config_push.push_org_config",
            return_value=True,
        ),
    ):
        configured = admin.post(
            app_url,
            {
                "mode": "per_user",
                "registration": "manual",
                "client_id": "cal-manual-cid",
                "client_secret": secret_value,
            },
            format="json",
        )
    assert configured.status_code == 201
    assert secret_value not in configured.content.decode("utf-8")
    cfg_result = configured.json()["result"]
    assert cfg_result["configured"] is True
    assert cfg_result["registration"] == "manual"
    assert cfg_result["has_secret"] is True
    assert cfg_result["mcp_enabled"] is True

    # Vault holds Fernet-encrypted OAuth client under server:cal
    row = AgentccMCPCredential.objects.get(
        organization=org,
        server_id="server:cal",
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
    )
    assert row.encrypted_secret.startswith(ENCRYPTED_PREFIX)
    assert decrypt_token(row.encrypted_secret) == secret_value

    # Excluded provider (anthropic) cannot be configured for OAuth
    anthropic_resp = admin.get("/agentcc/connectors/apps/anthropic/oauth/")
    assert anthropic_resp.status_code == 409


def test_catalog_url_rendering_and_k2_org_app_helpers():
    vars_map = catalog_oauth.parse_url_variables(
        "https://{tenant}.example.com/api/{project}",
        {
            "tenant": {"pattern": "^[a-z0-9-]+$", "description": "Tenant slug"},
            "project": {"pattern": "^[a-z0-9_-]+$", "default": "main"},
        },
    )
    rendered, values = catalog_oauth.render_url(
        "https://{tenant}.example.com/api/{project}",
        vars_map,
        {"tenant": "acme"},
    )
    assert rendered == "https://acme.example.com/api/main"
    assert values == {"tenant": "acme", "project": "main"}

    with pytest.raises(catalog_oauth.ConnectorInvalid):
        catalog_oauth.render_url(
            "https://{tenant}.example.com/api/{project}",
            vars_map,
            {"tenant": "acme", "unknown_var": "x"},
        )

    assert connector_k2.is_reachable_endpoint("https://oauth.example.com/token") is True
    assert connector_k2.is_reachable_endpoint("http://127.0.0.1/token") is False
    assert connector_k2.authorize_params({"prompt": "consent"}) == (
        ("prompt", "consent"),
    )
    assert connector_k2.authorize_params({"client_id": "forged"}) is None
    assert org_app_oauth.is_org_app_server({"credential": {"mode": "shared"}}) is False


def test_connector_tool_listing_classifies_read_only_and_handles_gateway_errors():
    fake_probe = {
        "tools": [
            {"name": "list_issues", "annotations": {"readOnlyHint": True}},
            {"name": "delete_issue", "annotations": {"destructiveHint": True}},
            {"name": "get_project"},
            {"name": "create_comment"},
            {"name": "bad tool name with spaces"},
        ]
    }
    with patch(
        "agentcc.services.gateway_admin.mcp_probe.probe", return_value=fake_probe
    ):
        listing = tool_listing.list_tools("org-1", url="https://mcp.example.com/mcp")
    assert listing.names == (
        "list_issues",
        "delete_issue",
        "get_project",
        "create_comment",
    )
    assert listing.read_only_names == ("list_issues", "get_project")
    assert listing.truncated is False

    with patch(
        "agentcc.services.gateway_admin.mcp_probe.probe",
        side_effect=GatewayClientError("gateway unreachable"),
    ):
        with pytest.raises(tool_listing.ToolListingError):
            tool_listing.list_tools("org-1", url="https://mcp.example.com/mcp")


def test_agentcc_check_catalog_refs_command_reports_counts_and_non_catalog_writes():
    org, _, _, _ = _make_org_and_client()
    cfg = AgentccOrgConfig(
        organization=org,
        version=1,
        is_active=True,
        change_description="Manual edit",
        mcp={
            "servers": {
                "cal": {
                    "url": "https://mcp.cal.com/mcp",
                    "catalog_ref": "cal/mcp@1.0.0",
                }
            }
        },
    )
    cfg.disable_auto_workspace_assignment = True  # type: ignore[attr-defined]  # test fixture bypasses workspace middleware
    cfg.save()

    out = StringIO()
    with CaptureQueriesContext(connection) as queries:
        call_command("agentcc_check_catalog_refs", "--counts-only", stdout=out)
    # It also runs before the migrations that add these columns.
    sql = "\n".join(query["sql"] for query in queries)
    assert '"agentcc_org_config"."mcp"' in sql
    for column in ("identity", "managed_models", "tools"):
        assert f'"{column}"' not in sql
    text = out.getvalue()
    assert "orgs_scanned=" in text
    assert "servers_with_catalog_ref=" in text
    assert "servers_ref_introduced_by_non_catalog_write=" in text
    assert "NON-CATALOG" not in text

    verbose = StringIO()
    call_command("agentcc_check_catalog_refs", stdout=verbose)
    assert "server=cal" in verbose.getvalue()
    assert "NON-CATALOG" in verbose.getvalue()


def test_console_oauth_app_check_and_save_request_bodies():
    """Verify the exact MCPOAuthApp console payloads work for Check, Manual Save, and DCR Save."""
    org_manual, _, _, admin_manual = _make_org_and_client()
    app_url = "/agentcc/connectors/apps/cal/oauth/"
    disc_url = "/agentcc/connectors/apps/cal/oauth/discovery/"

    plan = catalog_oauth.resolve_oauth_plan("cal")
    rendered_url, _ = catalog_oauth.render_url(plan.url_template, plan.variables, {})

    fake_found = discovery.Discovery(
        issuer="https://auth.cal.com",
        authorization_endpoint="https://auth.cal.com/authorize",
        token_endpoint="https://auth.cal.com/token",
        registration_endpoint="https://reg.cal.com/register",
        auth_methods=("client_secret_basic",),
    )

    console_target = {
        "provider": plan.provider_id,
        "discovery_url": rendered_url,
        "url_variables": {},
    }

    # Console Check payload succeeds with 200
    with patch.object(connect, "discover", return_value=fake_found) as discover_mock:
        check_resp = admin_manual.post(disc_url, console_target, format="json")
    assert check_resp.status_code == 200
    assert check_resp.json()["result"]["registration_host"] == "reg.cal.com"
    discover_mock.assert_called_once_with(rendered_url)

    # Tampered discovery_url fails closed before any discovery call
    with patch.object(connect, "discover", return_value=fake_found) as tamper_mock:
        tamper_resp = admin_manual.post(
            disc_url,
            {
                "provider": plan.provider_id,
                "discovery_url": "http://169.254.169.254/latest/meta-data/",
                "url_variables": {},
            },
            format="json",
        )
    assert tamper_resp.status_code == 400
    assert tamper_resp.json()["code"] == "discovery_url_mismatch"
    tamper_mock.assert_not_called()

    # Conflicting provider and provider_id rejected with 400
    conflict_resp = admin_manual.post(
        disc_url,
        {"provider": plan.provider_id, "provider_id": "other-provider"},
        format="json",
    )
    assert conflict_resp.status_code == 400

    # Console Manual Save payload succeeds with 201 and encrypts secret at rest
    manual_secret = "console-manual-secret-value-123"
    with (
        patch.object(discovery, "discover", return_value=fake_found),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        manual_resp = admin_manual.post(
            app_url,
            {
                **console_target,
                "mode": "per_user",
                "registration": "manual",
                "client_id": "console-manual-cid",
                "client_secret": manual_secret,
            },
            format="json",
        )
    assert manual_resp.status_code == 201
    assert manual_secret not in manual_resp.content.decode("utf-8")
    assert manual_resp.json()["result"]["configured"] is True
    assert manual_resp.json()["result"]["registration"] == "manual"
    saved_row = AgentccMCPCredential.objects.get(
        organization=org_manual,
        server_id="server:cal",
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
    )
    assert saved_row.encrypted_secret.startswith(ENCRYPTED_PREFIX)
    assert decrypt_token(saved_row.encrypted_secret) == manual_secret

    # Console DCR Save payload (with confirm_registration=True) succeeds on a fresh org
    # where the operator lets apps register by themselves. That needs upstream OAuth,
    # which is on by default only when self-hosted.
    _, _, _, admin_dcr = _make_org_and_client()
    with (
        patch.dict(
            "os.environ",
            {
                "AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED": "true",
                "AGENTCC_MCP_APP_REGISTRATION_ENABLED": "true",
            },
        ),
        patch.object(connect, "discover", return_value=fake_found),
        patch.object(
            connect,
            "_register",
            return_value=connect._Registered(
                connect.connect_clients.Client("registered-client", "dcr")
            ),
        ),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        unconfirmed = admin_dcr.post(
            app_url,
            {
                **console_target,
                "mode": "per_user",
                "registration": "dcr",
                "confirm_registration": False,
                "registration_host": "reg.cal.com",
            },
            format="json",
        )
        assert unconfirmed.status_code == 400

        dcr_resp = admin_dcr.post(
            app_url,
            {
                **console_target,
                "mode": "per_user",
                "registration": "dcr",
                "confirm_registration": True,
                "registration_host": "reg.cal.com",
            },
            format="json",
        )
    assert dcr_resp.status_code == 201
    assert dcr_resp.json()["result"]["configured"] is True
    assert dcr_resp.json()["result"]["registration"] == "dcr"
    assert dcr_resp.json()["result"]["has_secret"] is False
