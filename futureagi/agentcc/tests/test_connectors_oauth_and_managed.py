"""Verification tests for Composio-class OAuth & Future AGI Managed Vendor
connectors across the shipped catalog bundle (catalog.json.gz), backend
services, views, serializers, and Django Admin.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.test import RequestFactory

from agentcc.models import (
    AgentccManagedUpstreamKey,
    AgentccMCPCredential,
    AgentccMCPOAuthClient,
)
from agentcc.services import connector_catalog as catalog
from agentcc.services import managed_connector_catalog as managed
from agentcc.services.connector_tool_listing import ListedTool, Listing
from agentcc.services.credential_manager import ENCRYPTED_PREFIX
from agentcc.views.connector_catalog import (
    ConnectorAddResultSerializer,
    ConnectorAppSerializer,
)
from agentcc.views.mcp_internal_vendor_credentials import vendor_credential

MANAGED_CORE_APPS = (
    "parallel-search",
    "parallel-task",
    "exa",
    "tavily",
    "firecrawl",
    "perplexity",
    "brave-search",
    "jina-ai",
    "serper",
    "serpapi",
    "apify",
    "browserbase",
    "scrapegraphai",
    "spider-cloud",
    "openweather",
    "sec-edgar",
    "kagi",
    "you-com",
    "diffbot",
    "scrapingbee",
    "zenrows",
    "linkup",
    "valyu",
)
# Managed entries whose upstream vendor MCP host is audited NXDOMAIN and
# must therefore be held as coming_soon / ENDPOINT_UNREACHABLE.
MANAGED_UNREACHABLE_APPS = (
    "arxiv-papers-mcp",
    "noaa-weather-mcp",
    "wolfram-alpha",
)

# Apps that offer both an API key and OAuth. The shipped bundle keeps the
# API key provider as their default and the OAuth provider beside it.
DUAL_MODE_APPS = (
    "github",
    "linear",
    "stripe",
    "supabase",
    "airtable",
    "atlassian",
    "intercom",
    "snowflake",
    "algolia",
    "close",
    "incident-io",
)

# SaaS apps whose default provider in the shipped bundle is OAuth.
FLAGSHIP_OAUTH_APPS = (
    "slack",
    "gmail",
    "google-drive",
    "google-calendar",
    "google-docs",
    "google-sheets",
    "notion",
    "hubspot",
    "figma",
    "salesforce",
    "zendesk",
    "asana",
    "dropbox",
    "box",
    "zoom",
    "vercel",
    "sentry",
)
# Of those, the apps a platform client (or DCR/CIMD registration) can connect
# in one click; the others need the organization's own registered client.
PLATFORM_OAUTH_APPS = (
    "gmail",
    "google-drive",
    "google-calendar",
    "google-docs",
    "google-sheets",
    "notion",
    "figma",
    "vercel",
    "sentry",
)

TENANT_HOST_SELECTOR_APPS = (
    ("okta", "X-Okta-Domain-URL", "https://acme.okta.com", "https://evil.test"),
    ("auth0", "X-Auth0-Tenant-URL", "https://acme.us.auth0.com", "https://127.0.0.1"),
    (
        "jira",
        "X-Jira-Site-URL",
        "https://acme.atlassian.net",
        "http://acme.atlassian.net",
    ),
    (
        "confluence",
        "X-Confluence-Site-URL",
        "https://acme.atlassian.net",
        "https://169.254.169.254",
    ),
    (
        "elasticsearch",
        "X-Elasticsearch-URL",
        "https://cluster.es.io",
        "https://evil.test",
    ),
    ("ghost-cms", "X-Ghost-Site-URL", "https://blog.ghost.io", "https://evil.test"),
    ("metabase", "X-Metabase-URL", "https://acme.metabaseapp.com", "https://evil.test"),
    (
        "woocommerce",
        "X-WooCommerce-Store-URL",
        "https://shop.woocommerce.com",
        "https://evil.test",
    ),
)


def _raw_bundle() -> dict:
    path = catalog._resolve_bundle_path(catalog.BUNDLE_PATH)
    payload = path.read_bytes()
    if path.suffix == ".gz":
        payload = gzip.decompress(payload)
    return json.loads(payload)


# --- 1. Bundle integrity & schema --------------------------------------------


def test_catalog_bundle_sha256_integrity_and_loads_cleanly():
    raw = _raw_bundle()
    payload = {
        "apps": raw["apps"],
        "platforms": raw["platforms"],
        "providers": raw["providers"],
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    computed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert raw["sha256"] == computed
    assert len(raw["apps"]) == 2404

    bundle = catalog.load_bundle()
    assert bundle.sha256 == raw["sha256"]
    assert len(bundle.apps) == 2404


# --- 2. Managed by Future AGI (Zero-Key Instant Enable) ----------------------


@pytest.mark.parametrize("app_id", MANAGED_CORE_APPS)
def test_instant_managed_apps_offer_managed_vendor_beside_byo_api_key_default(
    app_id, monkeypatch
):
    # Configure the connectors runtime URL so REST managed providers plan cleanly
    # (without it they must refuse rather than pointing to dead connectors.futureagi.com).
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "https://runtime.test")
    bundle = catalog.load_bundle()
    assert app_id in bundle.apps, app_id
    entry = bundle.apps[app_id]
    # The vendor's own-key provider stays the default; managed sits beside it.
    assert entry.default_provider != "managed", app_id
    default_rec = bundle.providers[(app_id, entry.default_provider)]
    assert default_rec["auth"]["kind"] == "api_key", app_id

    managed_rec = bundle.providers[(app_id, "managed")]
    assert managed_rec["hosted"] is True
    assert managed_rec["pricing"]["model"] == "futureagi_managed"
    auth = managed_rec["auth"]
    assert auth["kind"] == "managed_vendor"
    assert auth["managedBy"] == "futureagi"
    assert auth["billingModel"] == "managed_mcp_credits"
    assert auth["requiresUserKey"] is False

    # Existing BYO api_key provider remains right beside managed
    sibling_kinds = {
        bundle.providers[(app_id, pid)]["auth"]["kind"]
        for pid in entry.plans
        if pid != "managed"
    }
    assert "api_key" in sibling_kinds, (app_id, sibling_kinds)

    # Managed provider plans cleanly with mode="none" and kind="managed_vendor"
    plan = entry.plans["managed"]
    assert isinstance(plan, catalog.Plan), (app_id, plan)
    assert plan.credential.mode == "none"
    assert plan.credential.kind == "managed_vendor"
    assert plan.credential.managed_by == "futureagi"
    assert plan.credential.requires_user_key is False

    # Without a platform key configured, card must NOT advertise
    # "Enable instantly" and must fall back cleanly to BYO api_key.
    monkeypatch.delenv(managed.env_key_name(app_id), raising=False)
    card_unconfigured = catalog._app_record(entry, [], org=None)
    assert card_unconfigured is not None
    assert card_unconfigured["supports_managed_instant"] is False
    assert card_unconfigured["default_provider"] != "managed"
    assert card_unconfigured["default_auth_mode"] == "api_key"
    assert card_unconfigured["supports_api_key"] is True
    managed_card = next(
        (p for p in card_unconfigured["providers"] if p["id"] == "managed"), None
    )
    if managed_card is not None:
        assert managed_card["managed_ready"] is False
        assert managed_card["connect"]["served"] is False

    # Once a real platform key is configured, card advertises
    # managed instant enable beside the BYO api_key default.
    monkeypatch.setenv(managed.env_key_name(app_id), f"fagi-platform-{app_id}-key")
    card = catalog._app_record(entry, [], org=None)
    assert card is not None
    assert card["default_provider"] == entry.default_provider
    assert card["default_auth_mode"] == "api_key"
    assert card["auth_modes"][0] == "api_key"
    assert "managed_vendor" in card["auth_modes"]
    assert card["supports_managed_instant"] is True
    assert card["supports_api_key"] is True


@pytest.mark.parametrize("app_id", MANAGED_UNREACHABLE_APPS)
def test_unreachable_vendor_apps_have_no_managed_provider_and_are_sunset(app_id):
    bundle = catalog.load_bundle()
    entry = bundle.apps[app_id]
    assert "managed" not in entry.plans
    assert (app_id, "managed") not in bundle.providers
    records = [p for p in _raw_bundle()["providers"] if p["app"] == app_id]
    assert records, app_id
    for record in records:
        assert (record.get("lifecycle") or {}).get("status") == "sunset", (
            app_id,
            record["id"],
        )


# --- 3. OAuth-First + Dual-Mode + Platform OAuth -----------------------------


@pytest.mark.parametrize("app_id", DUAL_MODE_APPS)
def test_dual_mode_apps_default_to_api_key_and_keep_oauth2(app_id, monkeypatch):
    bundle = catalog.load_bundle()
    entry = bundle.apps[app_id]
    default_rec = bundle.providers[(app_id, entry.default_provider)]
    assert default_rec["auth"]["kind"] == "api_key", (app_id, entry.default_provider)

    sibling_kinds = {
        bundle.providers[(app_id, pid)]["auth"]["kind"]
        for pid in entry.plans
        if pid != entry.default_provider
    }
    assert "oauth2" in sibling_kinds, (app_id, sibling_kinds)

    # When UPSTREAM_OAUTH is disabled, NO app may claim 1-click OAuth.
    with patch("agentcc.mcp_features.enabled", return_value=False):
        card_oauth_off = catalog._app_record(entry, [], org=None)
    assert card_oauth_off is not None
    assert card_oauth_off["supports_api_key"] is True
    assert card_oauth_off["supports_one_click_oauth"] is False
    assert card_oauth_off["supports_platform_oauth"] is False

    # With UPSTREAM_OAUTH on but NO platform client configured, NO app
    # (including DCR/CIMD or mcp_oauth apps) may claim 1-click OAuth unless
    # AGENTCC_MCP_DCR_ONE_CLICK_ENABLED is explicitly opted in.
    monkeypatch.delenv("AGENTCC_MCP_DCR_ONE_CLICK_ENABLED", raising=False)
    with patch("agentcc.mcp_features.enabled", return_value=True):
        card_no_client = catalog._app_record(entry, [], org=None)
    assert card_no_client is not None
    assert card_no_client["supports_api_key"] is True
    oauth_served = any(
        (p.get("credential") or {}).get("kind") == "oauth"
        for p in card_no_client["providers"]
    )
    if oauth_served:
        assert card_no_client["supports_one_click_oauth"] is False
        assert card_no_client["supports_platform_oauth"] is False
        for p in card_no_client["providers"]:
            if (p.get("credential") or {}).get("kind") == "oauth":
                assert p["connect"]["one_click_ready"] is False
                assert p["connect"]["state"] == "registration_required"

    # When UPSTREAM_OAUTH is on and a real platform OAuth client is configured,
    # live card advertises 1-Click OAuth cleanly and sets connect.state == "ready".
    with (
        patch("agentcc.mcp_features.enabled", return_value=True),
        patch(
            "agentcc.services.managed_connector_catalog.is_platform_oauth_client_configured",
            return_value=True,
        ),
    ):
        ready_card = catalog._app_record(entry, [], org=None)
    assert ready_card is not None
    assert ready_card["supports_api_key"] is True
    if oauth_served:
        assert ready_card["supports_one_click_oauth"] is True
        assert ready_card["supports_platform_oauth"] is True
        assert any(
            (p.get("credential") or {}).get("kind") == "oauth"
            and p["connect"].get("state") == "ready"
            and p["connect"].get("one_click_ready") is True
            for p in ready_card["providers"]
        )


@pytest.mark.parametrize("app_id", FLAGSHIP_OAUTH_APPS)
def test_flagship_saas_apps_default_to_oauth_with_platform_support(app_id):
    bundle = catalog.load_bundle()
    entry = bundle.apps[app_id]
    default_rec = bundle.providers[(app_id, entry.default_provider)]
    assert default_rec["auth"]["kind"] in ("oauth2", "mcp_oauth"), (
        app_id,
        entry.default_provider,
        default_rec["auth"]["kind"],
    )
    caps = managed.app_auth_capabilities(
        [bundle.providers[(app_id, pid)] for pid in entry.plans],
        default_rec,
    )
    assert caps["default_auth_mode"] in ("oauth2", "mcp_oauth")
    assert caps["supports_platform_oauth"] is (app_id in PLATFORM_OAUTH_APPS)
    assert caps["supports_platform_oauth"] or caps["supports_custom_oauth"]


def test_oauth2_providers_name_only_platform_or_org_client_sources():
    raw = _raw_bundle()
    oauth2_providers = [
        p for p in raw["providers"] if p.get("auth", {}).get("kind") == "oauth2"
    ]
    assert len(oauth2_providers) >= 144
    for p in oauth2_providers:
        sources = p["auth"]["oauth2"].get("clientSources")
        if sources is not None:
            assert sources and set(sources) <= {"platform", "org"}, (
                p["app"],
                p["id"],
                sources,
            )


@pytest.mark.parametrize(
    "app_id,header_name,valid_url,bad_url",
    TENANT_HOST_SELECTOR_APPS,
)
def test_tenant_specific_rest_apps_expose_host_selector_and_enforce_ssrf(
    app_id, header_name, valid_url, bad_url, monkeypatch
):
    """All 8 tenant-specific REST connectors expose a customer
    host_selector credential part and validate tenant URLs against SSRF."""
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "https://runtime.test")
    bundle = catalog.load_bundle()
    entry = bundle.apps[app_id]
    plan = entry.plans["futureagi-rest"]
    assert isinstance(plan, catalog.Plan), (app_id, plan)
    cparts = plan.credential.card().get("customer_parts") or []
    host_parts = [p for p in cparts if p.get("kind") == "host_selector"]
    assert len(host_parts) == 1, (app_id, cparts)
    assert host_parts[0]["name"] == header_name

    # Valid tenant URL passes checked_part_values cleanly
    checked = plan.credential.checked_part_values({header_name: valid_url})
    assert checked == {header_name: valid_url}

    # Off-domain / non-HTTPS / IP-literal URL is refused
    with pytest.raises(catalog.ConnectorInvalid) as exc_info:
        plan.credential.checked_part_values({header_name: bad_url})
    assert exc_info.value.code == catalog.PART_VALUE_HOST_REFUSED


# --- 4. Serializer contract validation ---------------------------------------


@pytest.mark.parametrize(
    "app_id",
    [
        "parallel-search",
        "exa",
        "tavily",
        "github",
        "linear",
        "slack",
        "shopify",
        "discord",
    ],
)
def test_connector_app_serializer_accepts_upgraded_cards(app_id):
    bundle = catalog.load_bundle()
    entry = bundle.apps[app_id]
    card = catalog._app_record(entry, [], org=None)
    assert card is not None
    serializer = ConnectorAppSerializer(data=card)
    assert serializer.is_valid(), (app_id, serializer.errors)


# --- 5. Zero-key 1-click managed_vendor add_connector flow -------------------


def test_add_managed_connector_succeeds_with_zero_user_key_and_refuses_user_key(
    monkeypatch,
):
    monkeypatch.setenv(
        "MANAGED_VENDOR_KEY_PARALLEL_SEARCH", "fagi-platform-parallel-test-key"
    )

    fake_org = SimpleNamespace(pk="00000000-0000-0000-0000-000000000001")
    fake_user = SimpleNamespace(pk="00000000-0000-0000-0000-000000000002")
    fake_listing = Listing(
        tools=(
            ListedTool(
                name="web_search",
                title="Web Search",
                description="Search the web",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
            ),
        ),
        tools_hash="a" * 64,
        era="auto",
    )

    captured_config = SimpleNamespace(mcp={}, version=7)

    def fake_write(org, updater, *, description, user):
        updater(captured_config)
        for slug, vs in captured_config.mcp.get("virtual_servers", {}).items():
            vs.setdefault("id", f"vs-{slug}")
        return captured_config, []

    with (
        patch("agentcc.mcp_release_gates.require_catalog_connect"),
        patch.object(
            catalog,
            "_active_mcp",
            return_value={"enabled": True, "servers": {}, "virtual_servers": {}},
        ),
        patch.object(catalog, "mcp_turn_on", return_value=False),
        patch.object(catalog, "_listing", return_value=fake_listing) as mock_listing,
        patch.object(catalog, "write_config_version_with", side_effect=fake_write),
        patch("agentcc.services.mcp_credentials.store") as mock_vault_store,
        patch("agentcc.services.mcp_revisions.pin_listing"),
        patch("agentcc.serializers.org_config.allow_server_addition"),
    ):
        result = catalog.add_connector(
            fake_org,
            "parallel-search",
            provider_id="managed",
            mode="agent",
            url_variables={},
            actor=fake_user,
            credential=None,
        )

    assert result["app"] == "parallel-search"
    assert result["provider"] == "managed"
    assert result["auth_mode"] == "managed_vendor"
    assert result["managed_by_platform"] is True
    assert result["billing_model"] == "managed_mcp_credits"
    assert result["platform_key_source"] == "env"
    assert result["credential"]["connected"] is True
    assert result["credential"]["managed_by_platform"] is True
    assert result["credential"]["requires_user_key"] is False
    add_serializer = ConnectorAddResultSerializer(data=result)
    assert add_serializer.is_valid(), add_serializer.errors
    # Platform key was passed to probe listing, never persisted in tenant's vault
    assert mock_listing.called
    assert mock_listing.call_args[0][3] is not None
    assert not mock_vault_store.called

    # Server config must stamp managed_by_platform + billing_mode so Go gateway
    # supplies the platform vendor key at call time.
    saved_server = captured_config.mcp["servers"]["parallel-search"]
    assert saved_server["managed_by_platform"] is True
    assert saved_server["billing_mode"] == "managed"

    # Unconfigured managed platform key must refuse with ConnectorConflict.
    monkeypatch.delenv("MANAGED_VENDOR_KEY_PARALLEL_SEARCH", raising=False)
    with (
        patch("agentcc.mcp_release_gates.require_catalog_connect"),
        pytest.raises(catalog.ConnectorConflict) as unconf_exc,
    ):
        catalog.add_connector(
            fake_org,
            "parallel-search",
            provider_id="managed",
            mode="agent",
            url_variables={},
            actor=fake_user,
            credential=None,
        )
    assert unconf_exc.value.code == catalog.MANAGED_VENDOR_KEY_NOT_CONFIGURED

    # Passing a user API key to provider="managed" is refused cleanly
    with (
        patch("agentcc.mcp_release_gates.require_catalog_connect"),
        pytest.raises(catalog.ConnectorInvalid) as exc_info,
    ):
        catalog.add_connector(
            fake_org,
            "parallel-search",
            provider_id="managed",
            mode="agent",
            url_variables={},
            actor=fake_user,
            credential="user-supplied-key-should-be-refused",
        )
    assert exc_info.value.code == catalog.CREDENTIAL_NOT_TAKEN


# --- 6. Internal gateway managed vendor credential view ----------------------


def test_internal_vendor_credential_endpoint_serves_futureagi_managed_keys(monkeypatch):
    monkeypatch.setenv("MANAGED_VENDOR_KEY_EXA", "fagi-platform-exa-secret")
    monkeypatch.delenv("MANAGED_VENDOR_KEY_FIRECRAWL", raising=False)
    rf = RequestFactory()

    with (
        patch("agentcc.services.mcp_vendor_credentials.enabled", return_value=True),
        patch(
            "agentcc.views.mcp_internal_vendor_credentials.internal_secret",
            return_value="test-internal-hmac",
        ),
    ):
        # Unauthorized without header
        req_unauth = rf.post(
            "/agentcc/internal/mcp/vendor-credential/",
            data=json.dumps({"vendor": "futureagi_managed", "app_id": "exa"}),
            content_type="application/json",
        )
        assert vendor_credential(req_unauth).status_code == 401

        # Authorized lookup for configured key
        req_ok = rf.post(
            "/agentcc/internal/mcp/vendor-credential/",
            data=json.dumps({"vendor": "futureagi_managed", "app_id": "exa"}),
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL="test-internal-hmac",
        )
        resp_ok = vendor_credential(req_ok)
        assert resp_ok.status_code == 200
        body = json.loads(resp_ok.content)
        assert body["vendor"] == "futureagi_managed"
        assert body["app_id"] == "exa"
        assert body["api_key"] == "fagi-platform-exa-secret"
        assert body["managed_by_platform"] is True
        assert body["auth_mode"] == "managed_vendor"
        assert body["billing_model"] == "managed_mcp_credits"

        # Authorized lookup for unconfigured key returns 503
        req_missing = rf.post(
            "/agentcc/internal/mcp/vendor-credential/",
            data=json.dumps({"vendor": "futureagi_managed", "app_id": "firecrawl"}),
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL="test-internal-hmac",
        )
        assert vendor_credential(req_missing).status_code == 503


# --- 7. Django Admin Console registration & secret masking -------------------


def test_django_admin_registers_platform_oauth_and_managed_vendor_keys_with_masking():
    assert AgentccMCPOAuthClient in admin.site._registry
    assert AgentccMCPCredential in admin.site._registry
    assert AgentccManagedUpstreamKey in admin.site._registry

    oauth_client_admin = admin.site._registry[AgentccMCPOAuthClient]
    fake_client = SimpleNamespace(
        client_id="github",
        redirect_uris=["https://api.futureagi.com/agentcc/connect/callback/github"],
    )
    assert oauth_client_admin.exact_redirect_uri(fake_client) == (
        "https://api.futureagi.com/agentcc/connect/callback/github"
    )
    assert oauth_client_admin.registration_status(fake_client) == "Configured"

    unconfigured_client = SimpleNamespace(client_id="slack", redirect_uris=[])
    assert oauth_client_admin.exact_redirect_uri(unconfigured_client) == (
        "https://api.futureagi.com/agentcc/connect/callback/slack"
    )
    assert (
        oauth_client_admin.registration_status(unconfigured_client)
        == "Needs Registration"
    )

    cred_admin = admin.site._registry[AgentccMCPCredential]
    fake_cred = SimpleNamespace(
        server_id="github",
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
        status=AgentccMCPCredential.Status.ACTIVE,
        oauth_client_id="gh-client-123",
        encrypted_secret=f"{ENCRYPTED_PREFIX}gAAAAABfakeencryptedtoken",
    )
    assert cred_admin.exact_redirect_uri(fake_cred) == (
        "https://api.futureagi.com/agentcc/connect/callback/github"
    )
    assert cred_admin.registration_status(fake_cred) == "Configured"
    assert cred_admin.masked_secret(fake_cred) == "•••••••• (encrypted)"
    assert "fakeencryptedtoken" not in cred_admin.masked_secret(fake_cred)

    vendor_admin = admin.site._registry[AgentccManagedUpstreamKey]
    fake_vendor_key = SimpleNamespace(
        provider_id="managed_vendor:parallel-search",
        status=AgentccManagedUpstreamKey.Status.ACTIVE,
        encrypted_key=f"{ENCRYPTED_PREFIX}gAAAAABfakeencryptedvendorkey",
    )
    assert vendor_admin.readiness_indicator(fake_vendor_key) == "Ready (Managed)"
    assert vendor_admin.masked_key(fake_vendor_key) == "•••••••• (encrypted)"
    assert "fakeencryptedvendorkey" not in vendor_admin.masked_key(fake_vendor_key)

    empty_vendor_key = SimpleNamespace(
        provider_id="managed_vendor:exa",
        status=AgentccManagedUpstreamKey.Status.DISABLED,
        encrypted_key="",
    )
    assert vendor_admin.readiness_indicator(empty_vendor_key) == "Needs Key"
    assert vendor_admin.masked_key(empty_vendor_key) == "Not configured"


# --- 8. Demo/sandbox origin blocking & catalog-wide lint ---


def test_is_demo_or_placeholder_host_and_rest_provider_demo_guard():
    """Verify demo/sandbox/placeholder detection and REST guard."""
    from agentcc.services.unreachable_hosts import (
        is_demo_or_placeholder_host,
        rest_provider_demo_or_placeholder_host,
    )

    for bad_host in (
        "demo.goharbor.io",
        "demo.promlabs.com",
        "demo.backstage.io",
        "demo.orthanc-server.com",
        "sandbox.moodledemo.net",
        "demo.akeneo.com",
        "finix.sandbox-payments-api.com",
        "sandbox-api.marqeta.com",
        "your-org.okta.com",
        "your-tenant.us.auth0.com",
    ):
        assert is_demo_or_placeholder_host(bad_host) is True, bad_host

    for ok_host in (
        "api.github.com",
        "registry.goharbor.io",
        "api.prometheus.io",
        "finix.live-payments-api.com",
        "api.marqeta.com",
        "localhost",
        "demo.example.test",
    ):
        assert is_demo_or_placeholder_host(ok_host) is False, ok_host

    provider_without_selector = {
        "id": "futureagi-rest",
        "kind": "rest",
        "auth": {
            "kind": "api_key",
            "credentialParts": [
                {"in": "header", "name": "Authorization", "secret": True}
            ],
        },
        "tools": {
            "items": [
                {
                    "name": "list_harbor_projects",
                    "inputSchema": {
                        "type": "object",
                        "x-origin": "https://demo.goharbor.io",
                    },
                },
            ]
        },
    }
    assert (
        rest_provider_demo_or_placeholder_host(provider_without_selector)
        == "demo.goharbor.io"
    )

    provider_with_selector = {
        "id": "futureagi-rest",
        "kind": "rest",
        "auth": {
            "kind": "api_key",
            "credentialParts": [
                {"in": "header", "name": "Authorization", "secret": True},
                {
                    "in": "header",
                    "name": "X-Okta-Domain-URL",
                    "secret": False,
                    "source": "customer",
                    "kind": "host_selector",
                    "hosts": ["okta.com"],
                },
            ],
        },
        "tools": {
            "items": [
                {
                    "name": "list_users",
                    "inputSchema": {
                        "type": "object",
                        "x-origin": "https://your-org.okta.com",
                    },
                },
            ]
        },
    }
    assert rest_provider_demo_or_placeholder_host(provider_with_selector) is None


def test_shipped_catalog_has_zero_demo_or_unselected_placeholder_rest_origins(
    monkeypatch,
):
    """Catalog-wide lint across EVERY active REST
    provider — fails if any REST provider has a public demo/sandbox origin or a
    placeholder origin without a customer host_selector."""
    from agentcc.services.unreachable_hosts import (
        extract_static_host,
        provider_has_host_selector,
        rest_provider_demo_or_placeholder_host,
    )

    raw = _raw_bundle()
    unselected_violations = []
    public_demo_violations = []
    for p in raw["providers"]:
        if (
            p.get("kind") != "rest"
            or (p.get("lifecycle") or {}).get("status") == "sunset"
        ):
            continue
        bad = rest_provider_demo_or_placeholder_host(p)
        if bad:
            unselected_violations.append((p["app"], p["id"], bad))
        for item in (p.get("tools") or {}).get("items") or []:
            origin = (item.get("inputSchema") or {}).get("x-origin") or ""
            host = extract_static_host(origin)
            if not host:
                continue
            labels = host.split(".")
            if (
                host == "moodledemo.net"
                or host.endswith(".moodledemo.net")
                or any(
                    lb in ("demo", "sandbox", "example")
                    or lb.startswith(("demo-", "sandbox-"))
                    for lb in labels
                )
            ):
                public_demo_violations.append(
                    (p["app"], p["id"], item.get("name"), host)
                )

    assert unselected_violations == [], (
        f"REST providers with placeholder/demo origin and no host_selector: {unselected_violations}"
    )
    assert public_demo_violations == [], (
        f"REST providers shipping public demo/sandbox origins: {public_demo_violations}"
    )

    # Verify the 6 self-hosted apps + Finix + Marqeta now expose host_selector and plan cleanly
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "https://runtime.test")
    bundle = catalog.load_bundle()
    for slug in (
        "harbor-registry",
        "prometheus-api",
        "backstage-spotify",
        "orthanc-dicom",
        "moodle-lms",
        "akeneo",
        "finix",
        "marqeta",
    ):
        rec = bundle.providers[(slug, "futureagi-rest")]
        assert provider_has_host_selector(rec), slug
        plan = bundle.apps[slug].plans["futureagi-rest"]
        assert isinstance(plan, catalog.Plan), (slug, plan)
