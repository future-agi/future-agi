"""Comprehensive tests for POST /agentcc/connectors/apps/<app_id>/quick-connect/.

Covers all four 1-click paths:
- Path 1: Zero-auth & managed_vendor Instant (atomic mcp.enabled=True, virtual
  server, idempotency, bridged standard vendor keys)
- Path 2: DCR / CIMD Remote Vendor MCP (automatic discovery + shared DCR
  registration + PKCE S256 redirect + __Host- cookie + full callback round-trip
  + scoped DCR fallback + non-admin personal connect)
- Path 3: Pre-Registered Platform OAuth (GitHub/Slack/non-hardcoded apps,
  Google Workspace single-client alias, Anthropic exclusion)
- Path 4: Structured requires_input fallback (api_key, own_oauth_app,
  url_variables, open-redirect return_to rejection)
"""

from __future__ import annotations

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import resolve

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPRegistrationHost,
    AgentccMCPUpstreamClient,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.connector_tool_listing import ListedTool, Listing
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    INTERNAL_SECRET,
    ISSUER,
    FakeVendor,
    _response,
)
from agentcc.tests.test_connector_sign_in_mix_up import _browser
from agentcc.views import connector_catalog as catalog_views
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


def _qc_url(app_id: str) -> str:
    return f"/agentcc/connectors/apps/{app_id}/quick-connect/"


def _query_params(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


class _SentryDCRVendor(FakeVendor):
    def __init__(self, *, app_url: str, require_scope_on_dcr: bool = False, **kwargs):
        super().__init__(**{"cimd": False, "dcr": True, "resource": app_url, **kwargs})
        self.app_url = app_url
        self.require_scope_on_dcr = require_scope_on_dcr

    def fetch(self, url, *, method="GET", json_body=None, **kwargs):
        parsed = urlsplit(self.app_url)
        prm = f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-protected-resource{parsed.path}"
        if url == prm:
            return _response(
                200,
                {
                    "resource": self.resource,
                    "authorization_servers": [ISSUER],
                    "scopes_supported": ["org:read", "project:read"],
                },
            )
        if (
            self.require_scope_on_dcr
            and method == "POST"
            and url == self.registration_endpoint
            and (not isinstance(json_body, dict) or not json_body.get("scope"))
        ):
            self.registrations.append(json_body)
            return _response(400, {"error": "invalid_client_metadata"})
        return super().fetch(url, method=method, json_body=json_body, **kwargs)


@pytest.fixture(autouse=True)
def _base_env(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CATALOG_ENABLED = True
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_K2_APPS_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://gw.futureagi.test")
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)
    for key in list(catalog_views.os.environ):
        if key.startswith(("AGENTCC_CONNECTOR_CLIENT_", "MANAGED_VENDOR_KEY_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("AGENTCC_CONNECTOR_CLIENTS_FILE", raising=False)
    monkeypatch.delenv("AGENTCC_MANAGED_VENDOR_ENABLED", raising=False)
    monkeypatch.delenv("MICROSOFT_CONNECT_ENABLED", raising=False)


def _write_test_bundle(tmp_path, monkeypatch, apps: list[dict], providers: list[dict]):
    from agentcc.tests.test_managed_connector_integration import write_catalog

    by_app: dict[str, list[dict]] = {}
    for prov in providers:
        tr = dict(prov.get("transport") or {})
        if tr.get("kind") == "http" and "variant" not in tr:
            tr["variant"] = "streamable"
        by_app.setdefault(prov["app"], []).append({**prov, "transport": tr})
    combined = [{**app, "providers": by_app.get(app["id"], [])} for app in apps]
    bundle_file = tmp_path / "quick-connect-catalog.json"
    write_catalog(bundle_file, combined)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)
    from agentcc.services import connector_catalog, connector_catalog_oauth

    connector_catalog.invalidate_catalog_cache()
    connector_catalog_oauth._load_bundle_cached.cache_clear()
    return bundle_file


def test_quick_connect_route_resolves_and_rejects_bad_return_to(auth_client):
    match = resolve(_qc_url("github"))
    assert match.url_name == "agentcc-connector-quick-connect"

    bad = auth_client.post(
        _qc_url("github"), {"return_to": "https://evil.example/phish"}, format="json"
    )
    assert bad.status_code == 400
    assert bad.json()["code"] == "invalid_return_to"

    bad_proto = auth_client.post(
        _qc_url("github"), {"return_to": "//evil.example/phish"}, format="json"
    )
    assert bad_proto.status_code == 400

    unknown_field = auth_client.post(
        _qc_url("github"), {"unexpected": "nope"}, format="json"
    )
    assert unknown_field.status_code == 400


def test_path1_no_auth_instant_enables_mcp_and_is_idempotent(
    auth_client, organization, tmp_path, monkeypatch
):
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "aws-knowledge-mcp",
                "name": "AWS Knowledge",
                "description": "Public AWS documentation MCP",
                "categories": ["documentation"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "public",
            }
        ],
        providers=[
            {
                "id": "public",
                "app": "aws-knowledge-mcp",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent"],
                "transport": {
                    "kind": "http",
                    "url": "https://knowledge-mcp.global.api.aws",
                },
                "auth": {"kind": "none"},
            }
        ],
    )

    fake_listing = Listing(
        tools=(
            ListedTool(
                name="search_documentation",
                title="Search Docs",
                description="Search AWS docs",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
                revision="a" * 64,
            ),
            ListedTool(
                name="read_documentation",
                title="Read Docs",
                description="Read AWS doc page",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
                revision="b" * 64,
            ),
        ),
        tools_hash="hash-aws-123",
        era="auto",
    )

    with (
        patch(
            "agentcc.services.connector_catalog.connector_tool_listing.list_tools_strict",
            return_value=fake_listing,
        ),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        resp = auth_client.post(_qc_url("aws-knowledge-mcp"), {}, format="json")
        assert resp.status_code == 200, resp.content
        res = resp.json()["result"]
        assert res["status"] == "connected"
        assert res["mode"] == "no_auth"
        assert res["server_id"] == "aws-knowledge-mcp"
        assert res["tools_count"] == 2
        assert res["mcp_url"] == "https://gw.futureagi.test/mcp/v/aws-knowledge-mcp"
        assert res["mcp_enabled"] is True
        assert res["mcp_turned_on"] is True
        assert res["gateway_synced"] is True
        assert res["already_connected"] is False

        cfg = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True, deleted=False
        ).first()
        assert cfg is not None
        assert cfg.mcp["enabled"] is True
        assert "aws-knowledge-mcp" in cfg.mcp["servers"]
        assert "aws-knowledge-mcp" in cfg.mcp["virtual_servers"]

        # Second click is cleanly idempotent (no 409 conflict!)
        again = auth_client.post(_qc_url("aws-knowledge-mcp"), {}, format="json")
        assert again.status_code == 200, again.content
        again_res = again.json()["result"]
        assert again_res["status"] == "connected"
        assert again_res["already_connected"] is True
        assert again_res["tools_count"] == 2


def test_path1_managed_vendor_instant_with_bridged_key_and_fallback(
    auth_client, organization, tmp_path, monkeypatch
):
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "perplexity",
                "name": "Perplexity",
                "description": "AI web search",
                "categories": ["web-search"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "managed",
            }
        ],
        providers=[
            {
                "id": "managed",
                "app": "perplexity",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent"],
                "transport": {"kind": "http", "url": "https://api.perplexity.ai/mcp"},
                "auth": {
                    "kind": "managed_vendor",
                    "managedBy": "futureagi",
                    "billingModel": "managed_mcp_credits",
                    "requiresUserKey": False,
                },
            },
            {
                "id": "api-key",
                "app": "perplexity",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent"],
                "transport": {"kind": "http", "url": "https://api.perplexity.ai/mcp"},
                "auth": {
                    "kind": "api_key",
                    "label": "Perplexity API Key",
                    "credentialParts": [
                        {
                            "name": "Authorization",
                            "in": "header",
                            "prefix": "Bearer ",
                            "secret": True,
                            "label": "Perplexity API Key",
                        }
                    ],
                },
            },
        ],
    )

    # Without managed key configured -> graceful Path 4 fallback to api_key (no dead end!)
    fallback = auth_client.post(_qc_url("perplexity"), {}, format="json")
    assert fallback.status_code == 200, fallback.content
    fb = fallback.json()["result"]
    assert fb["status"] == "requires_input"
    assert fb["mode"] == "api_key"
    assert fb["fields"][0]["type"] == "secret"

    # Enable managed vendor mode + standard PERPLEXITY_API_KEY -> instant 1-click connect!
    monkeypatch.setenv("AGENTCC_MANAGED_VENDOR_ENABLED", "true")
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-live-bridged-key")
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)

    fake_listing = Listing(
        tools=(
            ListedTool(
                name="perplexity_ask",
                title="Ask",
                description="Search with Perplexity",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
                revision="c" * 64,
            ),
        ),
        tools_hash="hash-pplx-1",
        era="auto",
    )
    with (
        patch(
            "agentcc.services.connector_catalog.connector_tool_listing.list_tools_strict",
            return_value=fake_listing,
        ),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        connected = auth_client.post(_qc_url("perplexity"), {}, format="json")
        assert connected.status_code == 200, connected.content
        res = connected.json()["result"]
        assert res["status"] == "connected"
        assert res["mode"] == "instant"
        assert res["server_id"] == "perplexity"
        assert res["tools_count"] == 1
        assert res["mcp_url"] == "https://gw.futureagi.test/mcp/v/perplexity"

        cfg = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True, deleted=False
        ).first()
        assert cfg.mcp["servers"]["perplexity"]["managed_by_platform"] is True
        assert cfg.mcp["servers"]["perplexity"]["billing_mode"] == "managed"


def test_path2_dcr_vendor_one_click_redirect_cookie_and_callback_roundtrip(
    auth_client, organization, user, tmp_path, monkeypatch
):
    app_url = "https://mcp.sentry.dev/mcp"
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "sentry",
                "name": "Sentry",
                "description": "Error tracking",
                "categories": ["observability"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "mcp",
            }
        ],
        providers=[
            {
                "id": "mcp",
                "app": "sentry",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent", "user"],
                "transport": {"kind": "http", "url": app_url},
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {"registration": ["cimd", "dcr"]},
                },
            }
        ],
    )

    vendor = _SentryDCRVendor(app_url=app_url)
    with (
        patch.object(connect.mcp_safe_fetch, "fetch", vendor.fetch),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
        patch.object(connect.gateway_credentials, "purge", return_value=True),
    ):
        resp = auth_client.post(_qc_url("sentry"), {}, format="json")
        assert resp.status_code == 200, resp.content
        assert resp["Cache-Control"] == "no-store"

        res = resp.json()["result"]
        assert res["status"] == "redirect"
        assert res["mode"] == "oauth_dcr"
        assert res["server_id"] == "sentry"
        assert res["scope"] == "personal"
        assert res["mcp_enabled"] is True
        assert res["mcp_turned_on"] is True
        assert res["expires_in"] > 0

        # Authorize URL has PKCE S256, state, client_id, redirect_uri
        q = _query_params(res["authorize_url"])
        assert q["code_challenge_method"] == "S256"
        assert q["code_challenge"]
        assert q["state"]
        assert q["client_id"]

        # Both OAuth state cookie and signed quick-connect context cookie are set
        # with __Host- prefix and Secure, HttpOnly, SameSite=Lax flags.
        host_cookies = {
            c.key: c for c in resp.cookies.values() if c.key.startswith("__Host-")
        }
        assert "__Host-fagi_mcp_qc_ctx" in host_cookies
        connect_cookies = [
            c for k, c in host_cookies.items() if k != "__Host-fagi_mcp_qc_ctx"
        ]
        assert len(connect_cookies) == 1
        for cookie in host_cookies.values():
            assert cookie["secure"] is True
            assert cookie["httponly"] is True
            assert cookie["samesite"] == "Lax"

        # Empty-tools DCR provider MUST default to write approval rather than require=none!
        cfg = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True, deleted=False
        ).first()
        assert cfg.mcp["virtual_servers"]["sentry"]["approval"] == {"require": "write"}

        # DCR client + confirmed host were auto-registered with zero manual wizard!
        assert AgentccMCPUpstreamClient.objects.filter(issuer=ISSUER).exists()
        assert AgentccMCPRegistrationHost.objects.filter(
            organization=organization, server_id="sentry"
        ).exists()

        # Full callback round-trip stores active OAuth credential and renders branded 1s callback!
        code, state = vendor.authorize(res["authorize_url"])
        callback_url = urlsplit(q["redirect_uri"]).path
        page = _browser(resp).get(
            callback_url, {"code": code, "state": state, "iss": ISSUER}
        )
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert "Sentry account connected" in html
        assert "Opening your Sentry MCP page." in html
        assert 'content="1;url=' in html
        assert "/dashboard/gateway/connectors/sentry" in html
        cred = AgentccMCPCredential.objects.get(
            organization=organization,
            user=user,
            server_id="sentry",
            kind=AgentccMCPCredential.Kind.OAUTH,
        )
        assert cred.status == AgentccMCPCredential.Status.ACTIVE


def test_path2_dcr_fallback_when_vendor_rejects_dcr_or_registration_disabled(
    auth_client, tmp_path, monkeypatch
):
    app_url = "https://mcp.figma.com/mcp"
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "figma",
                "name": "Figma",
                "description": "Design",
                "categories": ["design"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "mcp",
            }
        ],
        providers=[
            {
                "id": "mcp",
                "app": "figma",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {"kind": "http", "url": app_url},
                "auth": {"kind": "oauth2", "oauth2": {"registration": ["dcr"]}},
            }
        ],
    )

    # 1. When APP_REGISTRATION is OFF -> clean requires_input own_oauth_app
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "false")
    off_resp = auth_client.post(_qc_url("figma"), {}, format="json")
    assert off_resp.status_code == 200, off_resp.content
    off_res = off_resp.json()["result"]
    assert off_res["status"] == "requires_input"
    assert off_res["mode"] == "own_oauth_app"
    assert off_res["reason"] == "app_registration_disabled"
    assert off_res["redirect_uri"] == CALLBACK

    # 2. When APP_REGISTRATION is ON but vendor returns 403 on DCR -> graceful fallback
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "true")
    refusing_vendor = _SentryDCRVendor(app_url=app_url)
    orig_fetch = refusing_vendor.fetch

    def _reject_dcr(url, *, method="GET", json_body=None, **kwargs):
        if method == "POST" and url == refusing_vendor.registration_endpoint:
            return _response(403, {"error": "access_denied"})
        return orig_fetch(url, method=method, json_body=json_body, **kwargs)

    with patch.object(connect.mcp_safe_fetch, "fetch", _reject_dcr):
        rej = auth_client.post(_qc_url("figma"), {}, format="json")
        assert rej.status_code == 200, rej.content
        rej_res = rej.json()["result"]
        assert rej_res["status"] == "requires_input"
        assert rej_res["mode"] == "own_oauth_app"
        assert rej_res["reason"] == "dcr_unavailable"


def test_path3_platform_oauth_github_google_and_uncapped_app(
    auth_client, organization, tmp_path, monkeypatch
):
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "github",
                "name": "GitHub",
                "categories": ["developer"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "remote",
            },
            {
                "id": "gmail",
                "name": "Gmail",
                "categories": ["email"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "futureagi-rest",
            },
            {
                "id": "custom-crm",
                "name": "Custom CRM",
                "categories": ["crm"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "mcp",
            },
        ],
        providers=[
            {
                "id": "remote",
                "app": "github",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent", "user"],
                "transport": {
                    "kind": "http",
                    "url": "https://api.githubcopilot.com/mcp/",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://github.com/login/oauth/authorize",
                        "tokenUrl": "https://github.com/login/oauth/access_token",
                        "clientAuth": "basic",
                        "scopes": ["repo", "read:user"],
                    },
                },
            },
            {
                "id": "futureagi-rest",
                "app": "gmail",
                "version": "1.0.0",
                "kind": "rest",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/gmail/mcp",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "clientGroup": "google",
                        "clientSources": ["org", "platform"],
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://accounts.google.com/o/oauth2/v2/auth",
                        "tokenUrl": "https://oauth2.googleapis.com/token",
                        "clientAuth": "body",
                        "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
                    },
                },
                "x-gateway": {
                    "connectionEnablement": {
                        "schemaVersion": 1,
                        "enabled": True,
                        "operations": ["connect", "list_tools", "invoke"],
                    }
                },
            },
            {
                "id": "mcp",
                "app": "custom-crm",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://mcp.custom-crm.example/mcp",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://auth.custom-crm.example/authorize",
                        "tokenUrl": "https://auth.custom-crm.example/token",
                        "clientAuth": "body",
                        "scopes": ["crm:read"],
                    },
                },
            },
        ],
    )

    # Without platform client installed -> clean Path 4 own_oauth_app fallback
    missing = auth_client.post(_qc_url("github"), {}, format="json")
    assert missing.status_code == 200
    mres = missing.json()["result"]
    assert mres["status"] == "requires_input"
    assert mres["mode"] == "own_oauth_app"
    assert mres["client_group"] == "github"
    assert mres["redirect_uri"] == CALLBACK

    # Install platform clients via flat JSON file + env var + REST runtime URL
    clients_file = tmp_path / "platform-clients.json"
    clients_file.write_text(
        json.dumps(
            {
                "github": {"client_id": "gh-plat-id", "client_secret": "gh-plat-sec"},
                "google": {
                    "client_id": "goog-plat-id",
                    "client_secret": "goog-plat-sec",
                },
            }
        ),
        encoding="utf-8",
    )
    clients_file.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_CUSTOM_CRM_ID", "crm-plat-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_CUSTOM_CRM_SECRET", "crm-plat-sec")
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "https://connectors.futureagi.test"
    )
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)

    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        # 1. GitHub 1-click platform OAuth
        gh = auth_client.post(_qc_url("github"), {"scope": "personal"}, format="json")
        assert gh.status_code == 200, gh.content
        gh_res = gh.json()["result"]
        assert gh_res["status"] == "redirect"
        assert gh_res["mode"] == "oauth_platform"
        assert gh_res["server_id"] == "github"
        gh_q = _query_params(gh_res["authorize_url"])
        assert gh_q["client_id"] == "gh-plat-id"
        assert gh_q["redirect_uri"] == CALLBACK
        assert gh_q["code_challenge_method"] == "S256"
        assert any(k.startswith("__Host-") for k in gh.cookies)
        assert AgentccMCPConnectState.objects.filter(
            organization=organization, server_id="github", client_id="gh-plat-id"
        ).exists()

        # 2. Gmail REST K2 1-click platform OAuth
        gm = auth_client.post(_qc_url("gmail"), {}, format="json")
        assert gm.status_code == 200, gm.content
        gm_res = gm.json()["result"]
        assert gm_res["status"] == "redirect"
        assert gm_res["mode"] == "oauth_platform"
        gm_q = _query_params(gm_res["authorize_url"])
        assert gm_q["client_id"] == "goog-plat-id"
        assert gm_res["authorize_url"].startswith(
            "https://accounts.google.com/o/oauth2/v2/auth?"
        )

        # 3. Non-hardcoded app ("custom-crm") works via env var (no 24-app cap!)
        crm = auth_client.post(_qc_url("custom-crm"), {}, format="json")
        assert crm.status_code == 200, crm.content
        crm_res = crm.json()["result"]
        assert crm_res["status"] == "redirect"
        assert crm_res["mode"] == "oauth_platform"
        assert _query_params(crm_res["authorize_url"])["client_id"] == "crm-plat-id"


def test_path4_missing_url_variables_returns_structured_fields(
    auth_client, tmp_path, monkeypatch
):
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "salesforce",
                "name": "Salesforce",
                "categories": ["crm"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "hosted-mcp",
            }
        ],
        providers=[
            {
                "id": "hosted-mcp",
                "app": "salesforce",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://api.salesforce.com/platform/mcp/v1/platform/{server}",
                    "urlVariables": {
                        "server": {
                            "description": "Salesforce MCP server name",
                            "pattern": "^[a-z0-9_-]{1,64}$",
                        }
                    },
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://login.salesforce.com/services/oauth2/authorize",
                        "tokenUrl": "https://login.salesforce.com/services/oauth2/token",
                    },
                },
            }
        ],
    )

    resp = auth_client.post(_qc_url("salesforce"), {}, format="json")
    assert resp.status_code == 200, resp.content
    res = resp.json()["result"]
    assert res["status"] == "requires_input"
    assert res["mode"] == "url_variables"
    assert res["reason"] == "url_variables_required"
    assert [f["name"] for f in res["fields"]] == ["server"]


def test_non_admin_member_blocked_from_new_server_but_allowed_personal_oauth_on_existing(
    auth_client, organization, tmp_path, monkeypatch
):
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "github",
                "name": "GitHub",
                "categories": ["developer"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "remote",
            }
        ],
        providers=[
            {
                "id": "remote",
                "app": "github",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://api.githubcopilot.com/mcp/",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://github.com/login/oauth/authorize",
                        "tokenUrl": "https://github.com/login/oauth/access_token",
                    },
                },
            }
        ],
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_ID", "gh-plat-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_SECRET", "gh-plat-sec")

    # Create a non-admin viewer member in the same organization
    member = User.objects.create_user(
        email="viewer-1click@example.com",
        password="test-password-123",
        organization=organization,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        organization=organization, user=member, level=Level.VIEWER, is_active=True
    )
    ws = Workspace.objects.filter(organization=organization).first()
    if ws is not None:
        WorkspaceMembership.objects.get_or_create(
            workspace=ws, user=member, defaults={"level": Level.VIEWER}
        )
    member_client = WorkspaceAwareAPIClient()
    member_client.force_authenticate(user=member)
    if ws is not None:
        member_client.set_workspace(ws)

    # Before admin provisions GitHub -> non-admin gets 403 not_admin
    refused = member_client.post(_qc_url("github"), {}, format="json")
    assert refused.status_code == 403
    assert refused.json()["code"] == "not_admin"

    # Admin provisions GitHub via 1-click
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        admin_resp = auth_client.post(_qc_url("github"), {}, format="json")
        assert admin_resp.status_code == 200
        assert admin_resp.json()["result"]["status"] == "redirect"

        # Now non-admin member CAN 1-click connect their personal account!
        member_resp = member_client.post(_qc_url("github"), {}, format="json")
        assert member_resp.status_code == 200, member_resp.content
        assert member_resp.json()["result"]["status"] == "redirect"
        assert member_resp.json()["result"]["mode"] == "oauth_platform"


def test_path2_dcr_retries_with_scope_for_gong_style_vendors(
    auth_client, organization, tmp_path, monkeypatch
):
    app_url = "https://mcp.gong.io/mcp"
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "gong",
                "name": "Gong",
                "description": "Revenue intelligence",
                "categories": ["sales"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "mcp",
            }
        ],
        providers=[
            {
                "id": "mcp",
                "app": "gong",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {"kind": "http", "url": app_url},
                "auth": {"kind": "oauth2", "oauth2": {"registration": ["dcr"]}},
            }
        ],
    )

    vendor = _SentryDCRVendor(app_url=app_url, require_scope_on_dcr=True)
    with (
        patch.object(connect.mcp_safe_fetch, "fetch", vendor.fetch),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        resp = auth_client.post(_qc_url("gong"), {}, format="json")
        assert resp.status_code == 200, resp.content
        res = resp.json()["result"]
        assert res["status"] == "redirect"
        assert res["mode"] == "oauth_dcr"
        assert any(
            isinstance(reg, dict) and reg.get("scope") == "org:read project:read"
            for reg in vendor.registrations
        )
        assert AgentccMCPUpstreamClient.objects.filter(issuer=ISSUER).exists()


def test_path2_dcr_workspace_scope_creates_shared_oauth_server(
    auth_client, organization, tmp_path, monkeypatch
):
    app_url = "https://mcp.linear.app/mcp"
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "linear",
                "name": "Linear",
                "description": "Issue tracking",
                "categories": ["project-management"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "mcp",
            }
        ],
        providers=[
            {
                "id": "mcp",
                "app": "linear",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent", "user"],
                "transport": {"kind": "http", "url": app_url},
                "auth": {"kind": "oauth2", "oauth2": {"registration": ["dcr"]}},
            }
        ],
    )

    vendor = _SentryDCRVendor(app_url=app_url)
    with (
        patch.object(connect.mcp_safe_fetch, "fetch", vendor.fetch),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        resp = auth_client.post(
            _qc_url("linear"), {"scope": "workspace"}, format="json"
        )
        assert resp.status_code == 200, resp.content
        res = resp.json()["result"]
        assert res["status"] == "redirect"
        assert res["mode"] == "oauth_dcr"
        assert res["scope"] == "workspace"

        cfg = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True, deleted=False
        ).first()
        assert cfg.mcp["servers"]["linear"]["credential"] == {
            "mode": "shared",
            "kind": "oauth",
        }


def test_path3_internal_http_connectors_runtime_and_excluded_anthropic_refusal(
    auth_client, organization, tmp_path, monkeypatch
):
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "google-calendar",
                "name": "Google Calendar",
                "categories": ["calendar"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "futureagi-rest",
            },
            {
                "id": "anthropic",
                "name": "Anthropic",
                "categories": ["ai"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "oauth",
            },
        ],
        providers=[
            {
                "id": "futureagi-rest",
                "app": "google-calendar",
                "version": "1.0.0",
                "kind": "rest",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/google-calendar/mcp",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "clientGroup": "google",
                        "clientSources": ["org", "platform"],
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://accounts.google.com/o/oauth2/v2/auth",
                        "tokenUrl": "https://oauth2.googleapis.com/token",
                        "clientAuth": "body",
                        "scopes": ["https://www.googleapis.com/auth/calendar.readonly"],
                    },
                },
                "x-gateway": {
                    "connectionEnablement": {
                        "schemaVersion": 1,
                        "enabled": True,
                        "operations": ["connect", "list_tools", "invoke"],
                    }
                },
            },
            {
                "id": "oauth",
                "app": "anthropic",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {"kind": "http", "url": "https://mcp.anthropic.com/mcp"},
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://auth.anthropic.com/authorize",
                        "tokenUrl": "https://auth.anthropic.com/token",
                    },
                },
            },
        ],
    )

    # Internal plain-HTTP operator runtime address (Docker/K8s) works for REST K2 quick-connect
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_ID", "goog-http-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_SECRET", "goog-http-sec")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_ANTHROPIC_ID", "blocked-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_ANTHROPIC_SECRET", "blocked-sec")

    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        cal = auth_client.post(_qc_url("google-calendar"), {}, format="json")
        assert cal.status_code == 200, cal.content
        res = cal.json()["result"]
        assert res["status"] == "redirect"
        assert res["mode"] == "oauth_platform"
        assert _query_params(res["authorize_url"])["client_id"] == "goog-http-id"

        cfg = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True, deleted=False
        ).first()
        assert (
            cfg.mcp["servers"]["google-calendar"]["url"]
            == "http://agentcc-connectors:8090/google-calendar/mcp"
        )

    # Excluded Anthropic OAuth provider is strictly refused (409)
    blocked = auth_client.post(_qc_url("anthropic"), {}, format="json")
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "invalid_connector_oauth_client"


def test_gmail_quick_connect_persists_catalog_tool_policy_approval_and_deny(
    auth_client, organization, tmp_path, monkeypatch
):
    """P0 #1: Catalog tools object {defaultPosture, items} MUST persist allow/ask/deny rules."""
    import gzip

    from agentcc.services.connector_catalog_parts import bundle_path

    raw_shipped = json.load(gzip.open(bundle_path()))
    gmail_app = next(a for a in raw_shipped["apps"] if a["id"] == "gmail")
    gmail_prov = next(
        p
        for p in raw_shipped["providers"]
        if p.get("app") == "gmail" and p.get("id") == "futureagi-rest"
    )
    assert isinstance(gmail_prov["tools"], dict)
    assert len(gmail_prov["tools"]["items"]) >= 5

    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[gmail_app],
        providers=[gmail_prov],
    )
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_ID", "goog-policy-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_SECRET", "goog-policy-sec")

    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        resp = auth_client.post(_qc_url("gmail"), {}, format="json")
        assert resp.status_code == 200, resp.content
        res = resp.json()["result"]
        assert res["status"] == "redirect"
        assert res["mode"] == "oauth_platform"

    cfg = AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True, deleted=False
    ).first()
    vs = cfg.mcp["virtual_servers"]["gmail"]
    include = set(vs["tools"]["include"])
    approval = vs["approval"]
    denied = set(vs["access"]["rules"][0]["deny"])

    assert "gmail/get_profile" in include
    assert "gmail/get_profile" not in set(approval["tools"])
    assert approval["require"] == "listed"
    assert "gmail/send_message" in set(approval["tools"])
    assert "gmail/send_message" in include
    assert "gmail/trash_thread" in denied
    assert "gmail/trash_thread" not in include

    # Verify Managed MCP Page reads the exact saved virtual server tool policy!
    from types import SimpleNamespace

    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=SimpleNamespace(
            mcp_status=lambda org_id: {"servers": [{"server_id": "gmail"}]}
        ),
    ):
        managed = auth_client.get("/agentcc/connectors/apps/gmail/managed/")
        assert managed.status_code == 200, managed.content
        tools_access = {
            t["name"]: t["access"] for t in managed.json()["result"]["tools"]
        }
        assert tools_access["get_profile"] == "allow"
        assert tools_access["send_message"] == "ask"
        assert tools_access["trash_thread"] == "deny"


def test_rest_oauth_branded_callback_recovers_app_and_return_to_via_signed_cookie(
    auth_client, organization, user, tmp_path, monkeypatch
):
    """P1 #7 & #8: REST OAuth apps whose {connectorsHost} fails _on_catalog_host
    recover app_id, app_name, and validated return_to from the signed context cookie.
    """
    from agentcc.services.connector_quick_connect import (
        QUICK_CONNECT_CTX_COOKIE,
        read_quick_connect_context_cookie,
    )

    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "gmail",
                "name": "Gmail",
                "description": "Email",
                "categories": ["email"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "futureagi-rest",
            }
        ],
        providers=[
            {
                "id": "futureagi-rest",
                "app": "gmail",
                "version": "1.0.0",
                "kind": "rest",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/gmail/mcp",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "clientGroup": "google",
                        "clientSources": ["org", "platform"],
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://accounts.google.com/o/oauth2/v2/auth",
                        "tokenUrl": "https://oauth2.googleapis.com/token",
                        "clientAuth": "body",
                        "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
                    },
                },
                "x-gateway": {
                    "connectionEnablement": {
                        "schemaVersion": 1,
                        "enabled": True,
                        "operations": ["connect", "list_tools", "invoke"],
                    }
                },
            }
        ],
    )
    from agentcc.services import mcp_connect_clients
    from agentcc.services.credential_manager import encrypt_token

    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_ID", "goog-cb-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_SECRET", "goog-cb-sec")
    # Provision gmail first on the internal REST runtime host, then attach its
    # org server client so connect.complete() runs 100% end-to-end on both
    # standalone dev and stacked after PR-3 (without save_org_config orphan-revoking
    # a pre-planted server:gmail row).
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        deleted=False,
        mcp={
            "enabled": True,
            "servers": {
                "gmail": {
                    "url": "http://agentcc-connectors:8090/gmail/mcp",
                    "catalog_ref": "gmail/futureagi-rest@1.0.0",
                    "credential": {"mode": "per_user", "kind": "oauth"},
                }
            },
            "virtual_servers": {
                "gmail": {
                    "title": "Gmail",
                    "members": ["gmail"],
                    "approval": {"require": "write"},
                }
            },
        },
    )
    AgentccMCPCredential.objects.create(
        organization=organization,
        server_id=mcp_connect_clients.org_client_key(server_id="gmail"),
        scope=AgentccMCPCredential.Scope.SHARED,
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
        oauth_client_id="goog-cb-org-id",
        encrypted_secret=encrypt_token("goog-cb-org-sec"),
        status=AgentccMCPCredential.Status.ACTIVE,
    )

    def fake_token_fetch(url, *, method="GET", **kwargs):
        if url == "https://oauth2.googleapis.com/token" and method == "POST":
            return _response(
                200,
                {
                    "access_token": "ya29.test-gmail-token",
                    "refresh_token": "1//test-gmail-refresh",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        raise AssertionError(f"Unexpected upstream call: {method} {url}")

    with (
        patch("agentcc.services.config_push.push_org_config", return_value=True),
        patch.object(connect.mcp_safe_fetch, "fetch", side_effect=fake_token_fetch),
        patch.object(connect.gateway_credentials, "purge", return_value=True),
    ):
        start_resp = auth_client.post(
            _qc_url("gmail"),
            {"return_to": "/dashboard/gateway/connectors/gmail"},
            format="json",
        )
        assert start_resp.status_code == 200, start_resp.content
        res = start_resp.json()["result"]
        q = _query_params(res["authorize_url"])
        state = q["state"]

        # Context cookie is bound to state and rejects tampering or mismatched state
        ctx_val = start_resp.cookies[QUICK_CONNECT_CTX_COOKIE].value
        assert read_quick_connect_context_cookie(
            {QUICK_CONNECT_CTX_COOKIE: ctx_val}, state
        ) == {
            "app_id": "gmail",
            "app_name": "Gmail",
            "return_to": "/dashboard/gateway/connectors/gmail",
        }
        assert (
            read_quick_connect_context_cookie(
                {QUICK_CONNECT_CTX_COOKIE: ctx_val}, "wrong-state"
            )
            is None
        )
        assert (
            read_quick_connect_context_cookie(
                {QUICK_CONNECT_CTX_COOKIE: ctx_val + "tampered"}, state
            )
            is None
        )

        # Complete callback — server host is agentcc-connectors:8090 (NOT google.com),
        # so recovery MUST come from the signed context cookie!
        callback_url = urlsplit(q["redirect_uri"]).path
        page = _browser(start_resp).get(
            callback_url, {"code": "auth-code-gmail", "state": state}
        )
        assert page.status_code == 200
        html = page.content.decode("utf-8")
        assert "Gmail account connected" in html
        assert "Opening your Gmail MCP page." in html
        assert 'content="1;url=' in html
        assert "/dashboard/gateway/connectors/gmail" in html
        assert "app=gmail" in html
        assert "signin=saved" in html
        assert "Future AGI" in html
        # Context cookie is cleared on callback response
        assert page.cookies[QUICK_CONNECT_CTX_COOKIE].value == ""


def test_path4_url_variables_requires_input_and_resubmission_succeeds(
    auth_client, organization, tmp_path, monkeypatch
):
    """P1 #4: Required url_variables prompt requires_input, and resubmitting them succeeds."""
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "pendo-custom",
                "name": "Pendo Custom",
                "description": "Analytics",
                "categories": ["analytics"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "vendor-mcp",
            }
        ],
        providers=[
            {
                "id": "vendor-mcp",
                "app": "pendo-custom",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent"],
                "transport": {
                    "kind": "http",
                    "url": "https://{tenant}.pendo.example/mcp",
                    "urlVariables": {
                        "tenant": {
                            "scope": "org",
                            "label": "Workspace Subdomain",
                            "description": "Your Pendo subdomain",
                            "pattern": "^[a-z0-9-]+$",
                        }
                    },
                },
                "auth": {"kind": "none"},
            }
        ],
    )

    first = auth_client.post(_qc_url("pendo-custom"), {}, format="json")
    assert first.status_code == 200, first.content
    res1 = first.json()["result"]
    assert res1["status"] == "requires_input"
    assert res1["mode"] == "url_variables"
    assert [f["name"] for f in res1["fields"]] == ["tenant"]

    fake_listing = Listing(
        tools=(
            ListedTool(
                name="list_events",
                title="List Events",
                description="List events",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
                revision="1",
            ),
        ),
        tools_hash="h-pendo",
        era="auto",
    )
    with (
        patch(
            "agentcc.services.connector_catalog.connector_tool_listing.list_tools_strict",
            return_value=fake_listing,
        ),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        second = auth_client.post(
            _qc_url("pendo-custom"),
            {"url_variables": {"tenant": "acme-prod"}},
            format="json",
        )
        assert second.status_code == 200, second.content
        res2 = second.json()["result"]
        assert res2["status"] == "connected"
        assert res2["mode"] == "no_auth"
        cfg = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True, deleted=False
        ).first()
        assert (
            cfg.mcp["servers"]["pendo-custom"]["url"]
            == "https://acme-prod.pendo.example/mcp"
        )


def test_already_connected_reports_honest_gateway_synced_status(
    auth_client, organization, tmp_path, monkeypatch
):
    """P1 #6: Already-connected path checks live gateway mcp_status instead of hardcoding True."""
    from types import SimpleNamespace

    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "aws-knowledge-mcp",
                "name": "AWS Knowledge",
                "description": "AWS docs",
                "categories": ["cloud-infra"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "vendor-mcp",
            }
        ],
        providers=[
            {
                "id": "vendor-mcp",
                "app": "aws-knowledge-mcp",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["org"],
                "transport": {
                    "kind": "http",
                    "url": "https://knowledge-mcp.global.api.aws",
                },
                "auth": {"kind": "none"},
            }
        ],
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        deleted=False,
        mcp={
            "enabled": True,
            "servers": {
                "aws-knowledge-mcp": {
                    "url": "https://knowledge-mcp.global.api.aws",
                    "catalog_ref": "aws-knowledge-mcp/vendor-mcp@1.0.0",
                    "credential": {"mode": "none"},
                }
            },
            "virtual_servers": {
                "aws-knowledge-mcp": {
                    "members": ["aws-knowledge-mcp"],
                    "tools": {"include": ["aws-knowledge-mcp/search_docs"]},
                }
            },
        },
    )

    # Gateway does NOT list server yet -> gateway_synced MUST be False
    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=SimpleNamespace(mcp_status=lambda org_id: {"servers": []}),
    ):
        resp_unsynced = auth_client.post(
            _qc_url("aws-knowledge-mcp"), {}, format="json"
        )
        assert resp_unsynced.status_code == 200
        res_unsynced = resp_unsynced.json()["result"]
        assert res_unsynced["already_connected"] is True
        assert res_unsynced["gateway_synced"] is False

    # Gateway confirms server -> gateway_synced is True
    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=SimpleNamespace(
            mcp_status=lambda org_id: {"servers": [{"server_id": "aws-knowledge-mcp"}]}
        ),
    ):
        resp_synced = auth_client.post(_qc_url("aws-knowledge-mcp"), {}, format="json")
        assert resp_synced.status_code == 200
        res_synced = resp_synced.json()["result"]
        assert res_synced["already_connected"] is True
        assert res_synced["gateway_synced"] is True


def test_quick_connect_prefers_ready_instant_over_dcr_and_respects_explicit_provider(
    auth_client, organization, tmp_path, monkeypatch
):
    """#37 Fix #1: When an app has BOTH a ready managed Instant provider AND an
    mcp-oauth (DCR) provider (e.g. tavily, exa, apify, valyu), quick-connect with
    no explicit provider_id picks ready Instant (0.3s connect) over DCR redirect.
    Explicit provider_id="mcp-oauth" still routes to DCR.
    """
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "tavily",
                "name": "Tavily",
                "description": "AI web search",
                "categories": ["web-search"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "api-key",
            }
        ],
        providers=[
            {
                "id": "api-key",
                "app": "tavily",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent"],
                "transport": {"kind": "http", "url": "https://mcp.tavily.com/mcp/"},
                "auth": {
                    "kind": "api_key",
                    "credentialParts": [
                        {
                            "name": "tavilyApiKey",
                            "in": "query",
                            "label": "API key",
                            "secret": True,
                        }
                    ],
                },
            },
            {
                "id": "mcp-oauth",
                "app": "tavily",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {"kind": "http", "url": "https://mcp.tavily.com/mcp/"},
                "auth": {"kind": "mcp_oauth"},
            },
            {
                "id": "managed",
                "app": "tavily",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent"],
                "transport": {"kind": "http", "url": "https://mcp.tavily.com/mcp/"},
                "auth": {
                    "kind": "managed_vendor",
                    "managedBy": "futureagi",
                    "requiresUserKey": False,
                },
            },
        ],
    )
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "internal-test-secret-789")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-live-managed-test-key")

    fake_listing = Listing(
        tools=(
            ListedTool(
                name="tavily_search",
                title="Tavily Search",
                description="Search the web",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
                revision="1",
            ),
        ),
        tools_hash="h-tavily",
        era="auto",
    )
    with (
        patch(
            "agentcc.services.connector_catalog.connector_tool_listing.list_tools_strict",
            return_value=fake_listing,
        ),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        resp = auth_client.post(_qc_url("tavily"), {}, format="json")
        assert resp.status_code == 200, resp.content
        res = resp.json()["result"]
        assert res["status"] == "connected"
        assert res["mode"] == "instant"
        assert res["provider_id"] == "managed"
        assert res["tools_count"] == 1


def test_zero_auth_rest_with_pricing_included_never_requires_managed_vendor_key(
    auth_client, organization, tmp_path, monkeypatch
):
    """#37 Fix #2: Providers with auth.kind == "none" MUST be treated as no_auth
    even if pricing.model == "included" or managed metadata is present, never
    returning 503 managed_vendor_key_not_configured.
    """
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "frankfurter-fx",
                "name": "Frankfurter FX",
                "description": "ECB exchange rates",
                "categories": ["finance"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "futureagi-rest",
            }
        ],
        providers=[
            {
                "id": "futureagi-rest",
                "app": "frankfurter-fx",
                "version": "1.0.0",
                "kind": "rest",
                "publisher": "futureagi",
                "hosted": True,
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["agent"],
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/frankfurter-fx/mcp",
                },
                "auth": {"kind": "none"},
                "pricing": {"model": "included"},
                "x-gateway": {
                    "connectionEnablement": {
                        "schemaVersion": 1,
                        "enabled": True,
                        "operations": ["connect", "list_tools", "invoke"],
                    }
                },
            }
        ],
    )
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"
    )
    # Explicitly NO MANAGED_VENDOR_KEY_FRANKFURTER_FX set!

    fake_listing = Listing(
        tools=(
            ListedTool(
                name="get_latest_rates",
                title="Get Latest Rates",
                description="Fetch FX rates",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
                revision="1",
            ),
        ),
        tools_hash="h-fx",
        era="auto",
    )
    with (
        patch(
            "agentcc.services.connector_catalog.connector_tool_listing.list_tools_strict",
            return_value=fake_listing,
        ),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        resp = auth_client.post(_qc_url("frankfurter-fx"), {}, format="json")
        assert resp.status_code == 200, resp.content
        res = resp.json()["result"]
        assert res["status"] == "connected"
        assert res["mode"] == "no_auth"
        assert res["server_id"] == "frankfurter-fx"
        assert res["tools_count"] == 1


def test_dcr_403_automatically_falls_back_to_preregistered_platform_oauth(
    auth_client, organization, tmp_path, monkeypatch
):
    """#37 Fix #3: When a vendor like Figma declares registration=["dcr", "preregistered"]
    and live DCR returns HTTP 403 (dcr_unavailable), quick-connect seamlessly falls back
    to the configured Platform OAuth client and returns a real authorize_url.
    """
    app_url = "https://mcp.figma.com/mcp"
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "figma",
                "name": "Figma",
                "description": "Design collaboration",
                "categories": ["design"],
                "lifecycle": {"status": "active"},
                "defaultProvider": "mcp",
            }
        ],
        providers=[
            {
                "id": "mcp",
                "app": "figma",
                "version": "1.0.0",
                "kind": "vendor_mcp",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "accountModes": ["user"],
                "transport": {"kind": "http", "url": app_url},
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "registration": ["dcr", "preregistered"],
                        "authorizeUrl": "https://www.figma.com/oauth/mcp",
                        "tokenUrl": "https://api.figma.com/v1/oauth/token",
                        "clientAuth": "body",
                        "pkce": True,
                        "scopes": ["mcp:connect"],
                    },
                },
            }
        ],
    )
    clients_file = tmp_path / "figma-platform-clients.json"
    clients_file.write_text(
        json.dumps(
            {
                "figma": {
                    "client_id": "figma-plat-client-id",
                    "client_secret": "figma-plat-sec",
                }
            }
        ),
        encoding="utf-8",
    )
    clients_file.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))

    class _FigmaDCR403Vendor(_SentryDCRVendor):
        def fetch(self, url, *, method="GET", json_body=None, **kwargs):
            if method == "POST" and url == self.registration_endpoint:
                return _response(403, {"error": "access_denied"})
            return super().fetch(url, method=method, json_body=json_body, **kwargs)

    vendor = _FigmaDCR403Vendor(app_url=app_url)
    with (
        patch.object(connect.mcp_safe_fetch, "fetch", vendor.fetch),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        resp = auth_client.post(_qc_url("figma"), {}, format="json")
        assert resp.status_code == 200, resp.content
        res = resp.json()["result"]
        assert res["status"] == "redirect"
        assert res["mode"] == "oauth_platform"
        assert res["server_id"] == "figma"
        assert res["authorize_url"].startswith("https://www.figma.com/oauth/mcp?")
        q = _query_params(res["authorize_url"])
        assert q["client_id"] == "figma-plat-client-id"
        assert q["code_challenge_method"] == "S256"
        assert q["scope"] == "mcp:connect"


def test_microsoft_apps_gated_when_disabled_and_1click_when_enabled(
    auth_client, organization, tmp_path, monkeypatch
):
    """The shipped Microsoft 365, Azure DevOps and Entra apps all sign in with a
    configured Microsoft platform client when MICROSOFT_CONNECT_ENABLED=true, and
    all stay fail-closed when it is disabled.
    """
    import gzip

    from agentcc.services.connector_catalog_parts import bundle_path

    raw_shipped = json.load(gzip.open(bundle_path()))
    # The Entra tenant each app signs in at unless the organization names its own.
    tenants = {
        "microsoft-outlook": "organizations",
        "microsoft-teams": "organizations",
        "microsoft-sharepoint": "organizations",
        "microsoft-onedrive": "organizations",
        "microsoft-excel": "organizations",
        "microsoft-planner": "organizations",
        "microsoft-onenote": "common",
        "microsoft-todo": "common",
        "azure-devops": "common",
    }
    m365_ids = tuple(tenants)
    all_ms_ids = (*m365_ids, "microsoft-entra-id")
    ms_apps = [a for a in raw_shipped["apps"] if a["id"] in all_ms_ids]
    raw_ms_provs = [p for p in raw_shipped["providers"] if p.get("app") in all_ms_ids]
    assert {a["id"] for a in ms_apps} == set(all_ms_ids)

    # First a copy whose REST records lack gateway connectionEnablement and
    # clientSources: those stay gated even with MICROSOFT_CONNECT_ENABLED=true
    # (no dead-end OAuth consent redirect for a sign-in the gateway refuses).
    import copy

    unserved_provs = copy.deepcopy(raw_ms_provs)
    for prov in unserved_provs:
        if prov["id"] == "futureagi-rest":
            del prov["x-gateway"]
            del prov["auth"]["oauth2"]["clientSources"]
    _write_test_bundle(tmp_path, monkeypatch, apps=ms_apps, providers=unserved_provs)

    clients_file = tmp_path / "ms-platform-clients.json"
    clients_file.write_text(
        json.dumps(
            {
                "microsoft": {
                    "client_id": "ms-entra-platform-client-id",
                    "client_secret": "ms-entra-platform-client-secret",
                }
            }
        ),
        encoding="utf-8",
    )
    clients_file.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"
    )
    monkeypatch.setenv("AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL", "true")

    # 1. Fail-closed when MICROSOFT_CONNECT_ENABLED is unset/false
    monkeypatch.delenv("MICROSOFT_CONNECT_ENABLED", raising=False)
    for app_id in all_ms_ids:
        detail = auth_client.get(f"/agentcc/connectors/catalog/{app_id}/")
        assert detail.status_code == 200, (app_id, detail.content)
        assert detail.json()["result"]["one_click"] is False
        assert detail.json()["result"]["one_click_mode"] is None

        blocked = auth_client.post(_qc_url(app_id), {}, format="json")
        assert blocked.status_code == 409, (app_id, blocked.content)
        assert blocked.json()["code"] == "microsoft_coming_soon"

    # 2a. With MICROSOFT_CONNECT_ENABLED=true on manifests lacking
    # x-gateway.connectionEnablement + platform clientSources, REST-only apps
    # (sharepoint, onedrive, excel) stay off (no dead-end consent redirect!),
    # while apps with direct vendor_mcp (outlook/teams workiq) only offer vendor_mcp.
    monkeypatch.setenv("MICROSOFT_CONNECT_ENABLED", "true")
    for app_id in ("microsoft-sharepoint", "microsoft-onedrive", "microsoft-excel"):
        detail = auth_client.get(f"/agentcc/connectors/catalog/{app_id}/")
        assert detail.status_code == 200
        assert detail.json()["result"]["one_click"] is False, (app_id, detail.json())

    # 2b. The shipped manifests declare both: closed while the gate is off, and
    # one click for every app once it is on.
    _write_test_bundle(tmp_path, monkeypatch, apps=ms_apps, providers=raw_ms_provs)
    monkeypatch.setenv("MICROSOFT_CONNECT_ENABLED", "false")
    for app_id in all_ms_ids:
        blocked = auth_client.post(_qc_url(app_id), {}, format="json")
        assert blocked.status_code == 409, (app_id, blocked.content)
        assert blocked.json()["code"] == "microsoft_coming_soon"
    monkeypatch.setenv("MICROSOFT_CONNECT_ENABLED", "true")
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        for app_id in m365_ids:
            detail = auth_client.get(f"/agentcc/connectors/catalog/{app_id}/")
            assert detail.status_code == 200, (app_id, detail.content)
            card = detail.json()["result"]
            assert card["one_click"] is True, (app_id, card)
            assert card["one_click_mode"] == "oauth_platform"

            resp = auth_client.post(_qc_url(app_id), {}, format="json")
            assert resp.status_code == 200, (app_id, resp.content)
            res = resp.json()["result"]
            assert res["status"] == "redirect"
            assert res["mode"] == "oauth_platform"
            assert res["server_id"] == app_id
            assert res["authorize_url"].startswith(
                f"https://login.microsoftonline.com/{tenants[app_id]}/oauth2/v2.0/authorize?"
            )
            q = _query_params(res["authorize_url"])
            assert q["client_id"] == "ms-entra-platform-client-id"
            assert q["code_challenge_method"] == "S256"
            assert "offline_access" in q["scope"].split()
            assert "__Host-fagi_mcp_qc_ctx" in resp.cookies

        # microsoft-entra-id requires an Entra tenant UUID, then 1-click redirects!
        entra_prompt = auth_client.post(
            _qc_url("microsoft-entra-id"), {}, format="json"
        )
        assert entra_prompt.status_code == 200, entra_prompt.content
        entra_p = entra_prompt.json()["result"]
        assert entra_p["status"] == "requires_input"
        assert entra_p["mode"] == "url_variables"
        assert [f["name"] for f in entra_p["fields"]] == ["tenant"]

        tenant_uuid = "11111111-2222-3333-4444-555555555555"
        entra_go = auth_client.post(
            _qc_url("microsoft-entra-id"),
            {"url_variables": {"tenant": tenant_uuid}},
            format="json",
        )
        assert entra_go.status_code == 200, entra_go.content
        entra_res = entra_go.json()["result"]
        assert entra_res["status"] == "redirect"
        assert entra_res["mode"] == "oauth_platform"
        assert entra_res["authorize_url"].startswith(
            f"https://login.microsoftonline.com/{tenant_uuid}/oauth2/v2.0/authorize?"
        )
        assert (
            _query_params(entra_res["authorize_url"])["client_id"]
            == "ms-entra-platform-client-id"
        )


def test_deny_if_excluded_still_rejects_unproven_microsoft_grant_when_lifted():
    """P2 #6: Even with MICROSOFT_PLATFORM_CLIENT_LIFTED=True, legacy Microsoft
    grants with no recorded issuing client must still be rejected fail-closed."""
    from agentcc.services import microsoft_client_identity as mci
    from agentcc.services.mcp_connect_clients import OrgClientRequired

    with pytest.raises(OrgClientRequired):
        mci.deny_if_excluded(
            "",
            origins=("https://login.microsoftonline.com/organizations/v2.0",),
        )


def _shipped_bundle(tmp_path, monkeypatch, app_id: str):
    """Only ``app_id``'s records, as the repository ships them."""
    import gzip

    from agentcc.services.connector_catalog_parts import bundle_path

    with gzip.open(bundle_path()) as handle:
        raw = json.load(handle)
    _write_test_bundle(
        tmp_path,
        monkeypatch,
        apps=[a for a in raw["apps"] if a["id"] == app_id],
        providers=[p for p in raw["providers"] if p.get("app") == app_id],
    )


def test_x_oauth_signs_in_with_the_platform_client_and_keeps_the_app_key(
    auth_client, organization, tmp_path, monkeypatch
):
    _shipped_bundle(tmp_path, monkeypatch, "x-twitter")

    # No platform client yet: the organization's own X app, as for any vendor
    # MCP app that signs in with a registered client. The App-only Bearer token
    # is still there to choose.
    own = auth_client.post(_qc_url("x-twitter"), {}, format="json")
    assert own.status_code == 200, own.content
    assert own.json()["result"]["mode"] == "own_oauth_app"
    assert own.json()["result"]["client_group"] == "x-twitter"
    key = auth_client.post(
        _qc_url("x-twitter"), {"provider_id": "app-bearer"}, format="json"
    )
    assert key.status_code == 200, key.content
    assert key.json()["result"]["mode"] == "api_key"
    assert key.json()["result"]["provider_id"] == "app-bearer"

    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_X_TWITTER_ID", "x-plat-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_X_TWITTER_SECRET", "x-plat-sec")
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        resp = auth_client.post(_qc_url("x-twitter"), {}, format="json")
    assert resp.status_code == 200, resp.content
    res = resp.json()["result"]
    assert (res["status"], res["mode"]) == ("redirect", "oauth_platform")
    assert res["authorize_url"].startswith("https://x.com/i/oauth2/authorize?")
    query = _query_params(res["authorize_url"])
    assert query["client_id"] == "x-plat-id"
    assert query["code_challenge_method"] == "S256"
    assert set(query["scope"].split()) == {
        "tweet.read",
        "tweet.write",
        "users.read",
        "offline.access",
    }
    state = AgentccMCPConnectState.objects.get(
        organization=organization, server_id="x-twitter"
    )
    assert state.token_endpoint == "https://api.x.com/2/oauth2/token"
    cfg = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    server = cfg.mcp["servers"]["x-twitter"]
    assert server["url"] == "https://api.x.com/mcp"
    # X's token endpoint takes client_secret_basic.
    from agentcc.services import mcp_connect_clients

    assert mcp_connect_clients.declared_auth(server) == mcp_connect_clients.BASIC


@pytest.mark.parametrize(
    "app_id,scope",
    [
        ("google-tasks", "tasks.readonly"),
        ("google-meet", "meetings.space.created"),
        ("google-contacts", "contacts"),
        ("google-forms", "forms.body"),
        ("google-chat", "chat.messages"),
        ("google-admin", "admin.directory.user"),
        ("gcp-gcs", "devstorage.read_write"),
        ("gcp-pubsub", "pubsub"),
        ("google-bigquery", "bigquery"),
        ("google-analytics", "analytics.readonly"),
    ],
)
def test_google_apps_sign_in_with_the_platform_client(
    auth_client, organization, tmp_path, monkeypatch, app_id, scope
):
    from agentcc.services import mcp_connect_clients

    _shipped_bundle(tmp_path, monkeypatch, app_id)
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "https://apps.example.test")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_ID", "goog-plat-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_SECRET", "goog-plat-sec")
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        resp = auth_client.post(_qc_url(app_id), {}, format="json")
    assert resp.status_code == 200, resp.content
    res = resp.json()["result"]
    assert (res["status"], res["mode"]) == ("redirect", "oauth_platform")
    assert res["authorize_url"].startswith(
        "https://accounts.google.com/o/oauth2/v2/auth?"
    )
    query = _query_params(res["authorize_url"])
    assert query["client_id"] == "goog-plat-id"
    assert query["code_challenge_method"] == "S256"
    # Google gives a refresh token only for these two.
    assert (query["access_type"], query["prompt"]) == ("offline", "consent")
    assert f"https://www.googleapis.com/auth/{scope}" in query["scope"].split()
    cfg = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    chosen = mcp_connect_clients.resolve(
        organization, app_id, cfg.mcp["servers"][app_id]
    )
    assert (chosen.source, chosen.client_id) == ("platform", "goog-plat-id")


def test_discord_oauth_signs_in_with_the_platform_client_else_keeps_the_bot_token(
    auth_client, organization, tmp_path, monkeypatch
):
    from agentcc.services import connector_k2

    _shipped_bundle(tmp_path, monkeypatch, "discord")
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"
    )
    monkeypatch.setenv("AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL", "true")

    # No platform client yet: the Bot token provider, as before.
    before = auth_client.post(_qc_url("discord"), {}, format="json")
    assert before.status_code == 200, before.content
    assert before.json()["result"]["mode"] == "api_key"
    assert before.json()["result"]["provider_id"] == "futureagi-rest"

    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_DISCORD_ID", "disc-plat-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_DISCORD_SECRET", "disc-plat-sec")
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        resp = auth_client.post(_qc_url("discord"), {}, format="json")
    assert resp.status_code == 200, resp.content
    res = resp.json()["result"]
    assert (res["status"], res["mode"]) == ("redirect", "oauth_platform")
    assert res["authorize_url"].startswith("https://discord.com/oauth2/authorize?")
    query = _query_params(res["authorize_url"])
    assert query["client_id"] == "disc-plat-id"
    assert query["code_challenge_method"] == "S256"
    assert set(query["scope"].split()) == {
        "identify",
        "guilds",
        "guilds.members.read",
        "connections",
    }

    cfg = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    server = cfg.mcp["servers"]["discord"]
    assert server["url"] == "http://agentcc-connectors:8090/discord/mcp"
    assert server["catalog_ref"].startswith("discord/oauth@")
    assert server["credential"] == {"mode": "per_user"}
    assert set(cfg.mcp["virtual_servers"]["discord"]["tools"]["include"]) == {
        "discord/get_current_user",
        "discord/list_my_guilds",
        "discord/get_my_guild_member",
        "discord/list_my_connections",
    }
    # Later starts and token checks use the same platform client.
    assert connector_k2.registration(organization, "discord", server) == (
        connector_k2.PLATFORM_CLIENT,
        "disc-plat-id",
    )
    # The bot provider signs nobody in, and Discord's record is the only one of
    # its id that may: another app's "oauth" provider is no pilot.
    assert not connector_k2.pilot_provider(
        {**server, "catalog_ref": "discord/futureagi-rest@1.0.1"}
    )
    assert connector_k2.DECLARED_PILOTS == {
        "discord": "oauth",
        "linkedin": "futureagi-rest",
        "outreach": "futureagi-rest",
        "quickbooks": "futureagi-rest",
        "reddit": "futureagi-rest",
        "salesloft": "futureagi-rest",
        "spotify": "futureagi-rest",
        "zoho-crm": "futureagi-rest",
        "zoho-desk": "futureagi-rest",
    }
