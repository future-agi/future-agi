"""Tests for /agentcc/connectors/catalog/ and agentcc route registration."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services.connector_catalog_filter import (
    REST_RUNTIME_NOT_CONFIGURED_REASON,
    filter_app_providers,
)
from agentcc.views import connector_catalog as catalog_views
from agentcc.views.connector_catalog import (
    ConnectorCatalogAppView,
    ConnectorCatalogListView,
)
from tfc.constants.levels import Level


@pytest.mark.unit
def test_agentcc_mcp_registry_connector_catalog_and_account_pools_routes_resolve():
    assert resolve("/agentcc/mcp-registry/").url_name == "agentcc-mcp-registry"
    assert resolve("/agentcc/mcp-registry/42/").url_name == "agentcc-mcp-registry-entry"
    assert (
        resolve("/agentcc/connectors/catalog/").url_name == "agentcc-connector-catalog"
    )
    assert (
        resolve("/agentcc/connectors/catalog/github/").url_name
        == "agentcc-connector-catalog-app"
    )
    assert resolve("/agentcc/account-pools/").url_name == "agentcc-account-pools-list"


def _make_request(path: str, *, org=None, level=Level.VIEWER):
    request = APIRequestFactory().get(path)
    user = SimpleNamespace(
        is_authenticated=True,
        get_membership_level=lambda _org: level,
    )
    force_authenticate(request, user=user)
    request.organization = org
    return request


@pytest.mark.unit
def test_connector_catalog_list_and_detail_with_bundle(tmp_path, monkeypatch):
    bundle_file = tmp_path / "catalog.json"
    bundle_file.write_text(
        json.dumps(
            {
                "version": "2026.12.11",
                "sha256": "abc123",
                "sourceCommit": "deadbeef",
                "apps": [
                    {
                        "id": "github",
                        "name": "GitHub",
                        "category": "developer-tools",
                        "tier": "verified",
                        "description": "Code hosting and PR workflows",
                    },
                    {
                        "id": "slack",
                        "name": "Slack",
                        "category": "communication",
                        "tier": "official",
                        "description": "Team messaging",
                    },
                ],
                "providers": [
                    {
                        "id": "github-oauth",
                        "app": "github",
                        "kind": "vendor_mcp",
                        "auth": {"kind": "oauth2"},
                        "url_template": "https://api.github.com/mcp",
                    },
                    {
                        "id": "slack-dead",
                        "app": "slack",
                        "kind": "rest",
                        "auth": {"kind": "api_key"},
                        "url_template": "https://demo.slack-placeholder.io/api",
                    },
                    {
                        "id": "slack-live",
                        "app": "slack",
                        "kind": "vendor_mcp",
                        "auth": {"kind": "oauth2"},
                        "url_template": "https://mcp.slack.com/v1",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    org = SimpleNamespace(id="org-1")

    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value={"github"}
    ):
        list_req = _make_request(
            "/agentcc/connectors/catalog/?q=github&connected=true", org=org
        )
        list_resp = ConnectorCatalogListView.as_view()(list_req)
        assert list_resp.status_code == 200
        assert list_resp.data["count"] == 1
        assert list_resp.data["results"][0]["id"] == "github"
        assert list_resp.data["results"][0]["connected"] is True
        assert list_resp.data["catalog"]["version"] == "2026.12.11"

        detail_req = _make_request("/agentcc/connectors/catalog/slack/", org=org)
        detail_resp = ConnectorCatalogAppView.as_view()(detail_req, app_id="slack")
        assert detail_resp.status_code == 200
        result = detail_resp.data["result"]
        assert result["id"] == "slack"
        assert result["connected"] is False
        # Demo/placeholder host provider filtered out
        assert [p["id"] for p in result["providers"]] == ["slack-live"]

        missing_req = _make_request("/agentcc/connectors/catalog/nonexistent/", org=org)
        missing_resp = ConnectorCatalogAppView.as_view()(
            missing_req, app_id="nonexistent"
        )
        assert missing_resp.status_code == 404


@pytest.mark.unit
def test_connector_catalog_returns_empty_200_when_bundle_absent(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "AGENTCC_CONNECTOR_CATALOG_PATH", str(tmp_path / "missing-catalog.json")
    )
    org = SimpleNamespace(id="org-2")
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        req = _make_request("/agentcc/connectors/catalog/", org=org)
        resp = ConnectorCatalogListView.as_view()(req)
    assert resp.status_code == 200
    assert resp.data["count"] == 0
    assert resp.data["results"] == []


@pytest.mark.unit
def test_connector_catalog_attaches_live_discovery_and_unreachable_state(
    tmp_path, monkeypatch
):
    bundle_file = tmp_path / "catalog.json"
    bundle_file.write_text(
        json.dumps(
            {
                "version": "2026.12.13",
                "sha256": "def456",
                "sourceCommit": "cafebabe",
                "apps": [
                    {
                        "id": "aws-knowledge",
                        "name": "AWS Knowledge",
                        "category": "cloud",
                        "tier": "official",
                        "description": "AWS docs MCP",
                    },
                    {
                        "id": "cloudflare-docs",
                        "name": "Cloudflare Docs",
                        "category": "cloud",
                        "tier": "official",
                        "description": "Cloudflare docs MCP",
                    },
                    {
                        "id": "unreachable-docs",
                        "name": "Unreachable Docs",
                        "category": "cloud",
                        "tier": "official",
                        "description": "Broken public MCP",
                    },
                ],
                "providers": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    org = SimpleNamespace(id="org-live")

    fake_cfg = SimpleNamespace(
        mcp={
            "enabled": True,
            "servers": {
                "aws-knowledge": {
                    "enabled": True,
                    "catalog_ref": "aws-knowledge/official@1.0.0",
                    "credential_mode": "none",
                },
                "cloudflare-docs": {
                    "enabled": True,
                    "catalog_ref": "cloudflare-docs/official@1.0.0",
                    "credential_mode": "none",
                },
                "unreachable-docs": {
                    "enabled": True,
                    "catalog_ref": "unreachable-docs/official@1.0.0",
                    "credential_mode": "none",
                },
            },
        }
    )

    class _FakeQS:
        def order_by(self, *_args, **_kwargs):
            return self

        def first(self):
            return fake_cfg

    class _FakeGatewayClient:
        def mcp_status(self, org_id=None):
            assert org_id == "org-live"
            return {
                "enabled": True,
                "servers": [
                    {
                        "server_id": "aws-knowledge",
                        "healthy": True,
                        "tool_count": 2,
                        "last_refreshed_at": "2026-12-13T12:00:00Z",
                    },
                    {
                        "server_id": "cloudflare-docs",
                        "healthy": True,
                        "tool_count": 3,
                        "last_refreshed_at": "2026-12-13T12:00:00Z",
                    },
                    {
                        "server_id": "unreachable-docs",
                        "healthy": False,
                        "tool_count": 0,
                        "last_error": "dial tcp: connection refused",
                    },
                ],
            }

    with (
        patch(
            "agentcc.views.connector_catalog.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=_FakeQS(),
        ),
        patch(
            "agentcc.views.connector_catalog.get_gateway_client",
            return_value=_FakeGatewayClient(),
        ),
    ):
        req = _make_request("/agentcc/connectors/catalog/?connected=true", org=org)
        resp = ConnectorCatalogListView.as_view()(req)
        assert resp.status_code == 200
        ids = [item["id"] for item in resp.data["results"]]
        assert sorted(ids) == ["aws-knowledge", "cloudflare-docs"]
        by_id = {item["id"]: item for item in resp.data["results"]}
        assert by_id["aws-knowledge"]["servers"][0]["reachable"] is True
        assert by_id["aws-knowledge"]["servers"][0]["discovered"] is True
        assert by_id["aws-knowledge"]["servers"][0]["tool_count"] == 2

        detail_req = _make_request(
            "/agentcc/connectors/catalog/unreachable-docs/", org=org
        )
        detail_resp = ConnectorCatalogAppView.as_view()(
            detail_req, app_id="unreachable-docs"
        )
        assert detail_resp.status_code == 200
        unr = detail_resp.data["result"]
        assert unr["connected"] is False
        assert unr["servers"][0]["reachable"] is False
        assert unr["servers"][0]["discovered"] is False
        assert unr["servers"][0]["status"] == "unreachable"


@pytest.mark.unit
def test_connector_catalog_server_cards_carry_trusted_annotations(
    tmp_path, monkeypatch
):
    """The bundle builder previews approvals from each card's trust flag.

    The gateway trusts a tool's readOnlyHint only on a server whose org config
    entry sets trusted_annotations, so the card must say which servers do,
    read the way the config push sends it.
    """
    app_ids = [
        "trusted-docs",
        "unreviewed-docs",
        "untrusted-docs",
        "camel-docs",
        "listed-docs",
        "both-docs",
    ]
    bundle_file = tmp_path / "catalog.json"
    bundle_file.write_text(
        json.dumps(
            {
                "version": "2026.12.17",
                "sha256": "abc789",
                "sourceCommit": "feedface",
                "apps": [
                    {
                        "id": app_id,
                        "name": app_id,
                        "category": "cloud",
                        "tier": "official",
                        "description": "Docs MCP",
                    }
                    for app_id in app_ids
                ],
                "providers": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    org = SimpleNamespace(id="org-trust")

    def _server(app_id, **extra):
        return {
            "enabled": True,
            "catalog_ref": f"{app_id}/official@1.0.0",
            "credential_mode": "none",
            **extra,
        }

    fake_cfg = SimpleNamespace(
        mcp={
            "enabled": True,
            "servers": {
                "trusted-docs": _server("trusted-docs", trusted_annotations=True),
                "unreviewed-docs": _server("unreviewed-docs"),
                "untrusted-docs": _server("untrusted-docs", trusted_annotations=False),
                "camel-docs": _server("camel-docs", trustedAnnotations=True),
                "listed-docs": _server(
                    "listed-docs", trusted_annotations=["readOnlyHint"]
                ),
                "both-docs": _server(
                    "both-docs", trusted_annotations=False, trustedAnnotations=True
                ),
            },
        }
    )

    class _FakeQS:
        def order_by(self, *_args, **_kwargs):
            return self

        def first(self):
            return fake_cfg

    class _FakeGatewayClient:
        def mcp_status(self, org_id=None):
            return {
                "enabled": True,
                "servers": [
                    {"server_id": app_id, "healthy": True, "tool_count": 1}
                    for app_id in app_ids
                ],
            }

    expected = {
        "trusted-docs": True,
        "unreviewed-docs": False,
        "untrusted-docs": False,
        "camel-docs": True,
        "listed-docs": False,
        "both-docs": False,
    }
    with (
        patch(
            "agentcc.views.connector_catalog.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=_FakeQS(),
        ),
        patch(
            "agentcc.views.connector_catalog.get_gateway_client",
            return_value=_FakeGatewayClient(),
        ),
    ):
        req = _make_request("/agentcc/connectors/catalog/", org=org)
        resp = ConnectorCatalogListView.as_view()(req)
        assert resp.status_code == 200
        by_id = {item["id"]: item for item in resp.data["results"]}
        for app_id, trusted in expected.items():
            card = by_id[app_id]["servers"][0]
            assert card["server_id"] == app_id
            assert card["trusted_annotations"] is trusted, app_id

        detail_req = _make_request("/agentcc/connectors/catalog/trusted-docs/", org=org)
        detail_resp = ConnectorCatalogAppView.as_view()(
            detail_req, app_id="trusted-docs"
        )
        assert detail_resp.status_code == 200
        detail_card = detail_resp.data["result"]["servers"][0]
        assert detail_card["trusted_annotations"] is True


@pytest.mark.unit
@pytest.mark.parametrize(
    ("app_id", "app_name", "tenant_label"),
    [
        ("okta", "Okta", "Okta domain URL"),
        ("jira", "Jira", "Jira site URL"),
        ("confluence", "Confluence", "Confluence site URL"),
    ],
)
def test_ome1791_rest_connectors_report_runtime_reason_and_unlock_with_env(
    tmp_path, monkeypatch, app_id, app_name, tenant_label
):
    bundle_file = tmp_path / "catalog-runtime.json"
    bundle_file.write_text(
        json.dumps(
            {
                "version": "2026.12.13",
                "sha256": "abc123",
                "sourceCommit": "deadbeef",
                "apps": [
                    {
                        "id": app_id,
                        "name": app_name,
                        "category": "productivity",
                        "tier": "verified",
                        "description": f"{app_name} REST connector",
                    },
                    {
                        "id": "local-stdio-app",
                        "name": "Local Stdio App",
                        "category": "developer-tools",
                        "tier": "listed",
                        "description": "Runs locally via stdio",
                    },
                ],
                "providers": [
                    {
                        "id": "futureagi-rest",
                        "app": app_id,
                        "kind": "rest",
                        "auth": {
                            "kind": "api_key",
                            "credentialParts": [
                                {"kind": "host_selector", "label": tenant_label},
                                {"kind": "secret", "label": "API token"},
                            ],
                        },
                        "transport": {
                            "kind": "http",
                            "url": f"https://{{connectorsHost}}/{app_id}/mcp",
                        },
                    },
                    {
                        "id": "local-stdio",
                        "app": "local-stdio-app",
                        "kind": "vendor_local",
                        "transport": {"kind": "stdio"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    org = SimpleNamespace(id="org-runtime")

    # 1. With AGENTCC_CONNECTORS_RUNTIME_URL unset in the backend process, the
    # backend cannot tell whether the connectors runtime is wired (the variable
    # belongs to the Go connectors service), so the catalog fails open: REST
    # apps stay connectable and are never held as rest_runtime_not_configured.
    monkeypatch.delenv("AGENTCC_CONNECTORS_RUNTIME_URL", raising=False)
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        detail_resp = ConnectorCatalogAppView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/{app_id}/", org=org),
            app_id=app_id,
        )
        assert detail_resp.status_code == 200
        res = detail_resp.data["result"]
        assert res.get("status") != "coming_soon"
        assert res.get("unavailable_reason") is None
        assert res["default_provider"] == "futureagi-rest"
        assert res.get("local_only") is not True

        list_resp = ConnectorCatalogListView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/?q={app_id}", org=org)
        )
        assert list_resp.status_code == 200
        assert list_resp.data["results"][0].get("status") != "coming_soon"
        assert list_resp.data["results"][0].get("unavailable_reason") is None

        # Truly local/stdio app carries local_only=True and transport="stdio".
        local_resp = ConnectorCatalogAppView.as_view()(
            _make_request("/agentcc/connectors/catalog/local-stdio-app/", org=org),
            app_id="local-stdio-app",
        )
        assert local_resp.status_code == 200
        assert local_resp.data["result"]["local_only"] is True
        assert local_resp.data["result"]["transport"] == "stdio"

    # 2. With AGENTCC_CONNECTORS_RUNTIME_URL set: connectable with tenant URL fields.
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://connectors-runtime:8090"
    )
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        unlocked_resp = ConnectorCatalogAppView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/{app_id}/", org=org),
            app_id=app_id,
        )
        assert unlocked_resp.status_code == 200
        unlocked = unlocked_resp.data["result"]
        assert unlocked.get("status") != "coming_soon"
        assert unlocked.get("unavailable_reason") is None
        assert unlocked["default_provider"] == "futureagi-rest"
        parts = unlocked["providers"][0]["auth"]["credentialParts"]
        assert any(part.get("label") == tenant_label for part in parts)


@pytest.mark.unit
def test_ome1791_rest_app_held_only_when_runtime_known_absent():
    """The hold fires only on an explicit False; unknown (None) fails open."""
    app = {
        "id": "okta",
        "name": "Okta",
        "providers": [
            {
                "id": "futureagi-rest",
                "kind": "rest",
                "auth": {"kind": "api_key"},
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/okta/mcp",
                },
            }
        ],
    }
    held = filter_app_providers(app, rest_runtime_configured=False)
    assert held["status"] == "coming_soon"
    assert held["unavailable_reason"] == REST_RUNTIME_NOT_CONFIGURED_REASON

    for state in (None, True):
        open_ = filter_app_providers(app, rest_runtime_configured=state)
        assert open_.get("unavailable_reason") is None
        assert open_["default_provider"] == "futureagi-rest"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("app_id", "app_name", "tenant_label"),
    [
        ("okta", "Okta", "Okta domain URL"),
        ("jira", "Jira", "Jira site URL"),
        ("confluence", "Confluence", "Confluence site URL"),
    ],
)
def test_rest_connectors_report_runtime_reason_and_unlock_with_env(
    tmp_path, monkeypatch, app_id, app_name, tenant_label
):
    bundle_file = tmp_path / "catalog-runtime.json"
    bundle_file.write_text(
        json.dumps(
            {
                "version": "2026.12.13",
                "sha256": "abc123",
                "sourceCommit": "deadbeef",
                "apps": [
                    {
                        "id": app_id,
                        "name": app_name,
                        "category": "productivity",
                        "tier": "verified",
                        "description": f"{app_name} REST connector",
                    },
                    {
                        "id": "local-stdio-app",
                        "name": "Local Stdio App",
                        "category": "developer-tools",
                        "tier": "listed",
                        "description": "Runs locally via stdio",
                    },
                ],
                "providers": [
                    {
                        "id": "futureagi-rest",
                        "app": app_id,
                        "kind": "rest",
                        "auth": {
                            "kind": "api_key",
                            "credentialParts": [
                                {"kind": "host_selector", "label": tenant_label},
                                {"kind": "secret", "label": "API token"},
                            ],
                        },
                        "transport": {
                            "kind": "http",
                            "url": f"https://{{connectorsHost}}/{app_id}/mcp",
                        },
                    },
                    {
                        "id": "local-stdio",
                        "app": "local-stdio-app",
                        "kind": "vendor_local",
                        "transport": {"kind": "stdio"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    org = SimpleNamespace(id="org-runtime")

    # 1. Explicit runtime-not-configured signal holds REST-only apps cleanly,
    # while local/stdio apps carry local_only=True and transport="stdio".
    monkeypatch.delenv("AGENTCC_CONNECTORS_RUNTIME_URL", raising=False)
    monkeypatch.setenv("AGENTCC_REST_RUNTIME_CONFIGURED", "false")
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        held_resp = ConnectorCatalogAppView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/{app_id}/", org=org),
            app_id=app_id,
        )
        assert held_resp.status_code == 200
        held = held_resp.data["result"]
        assert held["status"] == "coming_soon"
        assert held["unavailable_reason"] == REST_RUNTIME_NOT_CONFIGURED_REASON
        assert held["rest_runtime_required"] is True
        assert held["default_provider"] is None
        assert held.get("local_only") is not True

        held_list = ConnectorCatalogListView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/?q={app_id}", org=org)
        )
        assert held_list.status_code == 200
        assert (
            held_list.data["results"][0]["unavailable_reason"]
            == REST_RUNTIME_NOT_CONFIGURED_REASON
        )

        local_resp = ConnectorCatalogAppView.as_view()(
            _make_request("/agentcc/connectors/catalog/local-stdio-app/", org=org),
            app_id="local-stdio-app",
        )
        assert local_resp.status_code == 200
        assert local_resp.data["result"]["local_only"] is True
        assert local_resp.data["result"]["transport"] == "stdio"
        assert (
            local_resp.data["result"].get("unavailable_reason")
            != REST_RUNTIME_NOT_CONFIGURED_REASON
        )

    # 2. With both env vars unset, backend fails open so REST apps stay connectable.
    monkeypatch.delenv("AGENTCC_REST_RUNTIME_CONFIGURED", raising=False)
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        open_resp = ConnectorCatalogAppView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/{app_id}/", org=org),
            app_id=app_id,
        )
        assert open_resp.status_code == 200
        res = open_resp.data["result"]
        assert res.get("status") != "coming_soon"
        assert res.get("unavailable_reason") is None
        assert res["default_provider"] == "futureagi-rest"
        assert res.get("local_only") is not True

    # 3. With AGENTCC_CONNECTORS_RUNTIME_URL set: connectable (200, not 409) with tenant URL fields.
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://connectors-runtime:8090"
    )
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        unlocked_resp = ConnectorCatalogAppView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/{app_id}/", org=org),
            app_id=app_id,
        )
        assert unlocked_resp.status_code == 200
        unlocked = unlocked_resp.data["result"]
        assert unlocked.get("status") != "coming_soon"
        assert unlocked.get("unavailable_reason") is None
        assert unlocked["default_provider"] == "futureagi-rest"
        parts = unlocked["providers"][0]["auth"]["credentialParts"]
        assert any(part.get("label") == tenant_label for part in parts)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("app_id", "tenant_label"),
    [
        ("okta", "Okta domain URL"),
        ("jira", "Jira site URL"),
        ("confluence", "Confluence site URL"),
        ("activecampaign", "API URL"),
        ("mailgun", "Region"),
        ("shopify", "Shop domain"),
    ],
)
def test_shipped_bundle_serves_rest_apps_with_tenant_urls_when_runtime_set(
    monkeypatch, app_id, tenant_label
):
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.delenv("AGENTCC_REST_RUNTIME_CONFIGURED", raising=False)
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://connectors-runtime:8090"
    )
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    org = SimpleNamespace(id="org-shipped")
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        resp = ConnectorCatalogAppView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/{app_id}/", org=org),
            app_id=app_id,
        )
    assert resp.status_code == 200
    result = resp.data["result"]
    assert result.get("status") != "coming_soon"
    assert result.get("unavailable_reason") is None
    expected_default = (
        "rovo-mcp" if app_id in {"jira", "confluence"} else "futureagi-rest"
    )
    assert result["default_provider"] == expected_default
    rest_provider = next(
        provider
        for provider in result["providers"]
        if provider["id"] == "futureagi-rest"
    )
    parts = rest_provider["auth"]["credentialParts"]
    assert any(
        part.get("kind") == "host_selector" and part.get("label") == tenant_label
        for part in parts
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "app_id",
    [
        "activecampaign",
        "adyen",
        "auth0",
        "brave-search",
        "clockify",
        "confluence",
        "discord",
        "elasticsearch",
        "ghost-cms",
        "jira",
        "line",
        "mailgun",
        "mailjet",
        "metabase",
        "okta",
        "openai",
        "printify",
        "sendgrid",
        "serper",
        "shipengine",
        "shopify",
        "twilio",
        "woocommerce",
    ],
)
def test_shipped_bundle_holds_rest_apps_when_no_runtime_is_set(monkeypatch, app_id):
    """deploy/env-reference.toml: without AGENTCC_CONNECTORS_RUNTIME_URL the
    catalog shows these apps as not available, with no other setting."""
    for name in (
        "AGENTCC_CONNECTOR_CATALOG_PATH",
        "AGENTCC_CONNECTORS_RUNTIME_URL",
        "AGENTCC_REST_CONNECTORS_RUNTIME_URL",
        "AGENTCC_REST_RUNTIME_CONFIGURED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    org = SimpleNamespace(id="org-shipped-no-runtime")
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        detail = ConnectorCatalogAppView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/{app_id}/", org=org),
            app_id=app_id,
        )
        listed = ConnectorCatalogListView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/?q={app_id}&limit=200", org=org)
        )
    assert detail.status_code == 200
    assert listed.status_code == 200
    by_id = {app["id"]: app for app in listed.data["results"]}
    for app in (detail.data["result"], by_id[app_id]):
        if app_id in {"jira", "confluence"}:
            assert app.get("status") != "coming_soon"
            assert app.get("unavailable_reason") is None
            assert app["default_provider"] == "rovo-mcp"
        else:
            assert app["status"] == "coming_soon"
            assert app["unavailable_reason"] == REST_RUNTIME_NOT_CONFIGURED_REASON
            assert app["default_provider"] is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "sunset_app_id",
    [
        "akeneo",
        "backstage-spotify",
        "harbor-registry",
        "moodle-lms",
        "orthanc-dicom",
        "prometheus-api",
        "dev-to",
        "openweather",
        "sec-edgar",
        "marqeta",
        "finix",
        "abacum",
    ],
)
def test_shipped_bundle_excludes_sunset_unbacked_rest_apps_from_list_and_detail(
    monkeypatch, sunset_app_id
):
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.delenv("AGENTCC_REST_RUNTIME_CONFIGURED", raising=False)
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://connectors-runtime:8090"
    )
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    org = SimpleNamespace(id="org-shipped-sunset")
    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        detail_resp = ConnectorCatalogAppView.as_view()(
            _make_request(f"/agentcc/connectors/catalog/{sunset_app_id}/", org=org),
            app_id=sunset_app_id,
        )
        list_resp = ConnectorCatalogListView.as_view()(
            _make_request(
                f"/agentcc/connectors/catalog/?q={sunset_app_id}&limit=100", org=org
            )
        )

    assert detail_resp.status_code == 404
    assert list_resp.status_code == 200
    returned_ids = {item["id"] for item in list_resp.data["results"]}
    assert sunset_app_id not in returned_ids


@pytest.mark.unit
def test_connector_catalog_idle_server_without_error_stays_connected(
    tmp_path, monkeypatch
):
    """healthy=false with no last_error is not an outage.

    The gateway serves that row for a server it has not connected yet and for
    every per_user server until a member uses it.
    """
    bundle_file = tmp_path / "catalog.json"
    bundle_file.write_text(
        json.dumps(
            {
                "version": "2026.12.16",
                "sha256": "abc789",
                "sourceCommit": "feedface",
                "apps": [
                    {
                        "id": "github",
                        "name": "GitHub",
                        "category": "developer-tools",
                        "tier": "official",
                        "description": "Code hosting",
                    }
                ],
                "providers": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    org = SimpleNamespace(id="org-idle")
    fake_cfg = SimpleNamespace(
        mcp={
            "enabled": True,
            "servers": {
                "github": {
                    "enabled": True,
                    "catalog_ref": "github/official@1.0.0",
                    "credential_mode": "per_user",
                }
            },
        }
    )

    class _FakeQS:
        def order_by(self, *_args, **_kwargs):
            return self

        def first(self):
            return fake_cfg

    class _FakeGatewayClient:
        def mcp_status(self, org_id=None):
            return {
                "enabled": True,
                "servers": [
                    {
                        "server_id": "github",
                        "era": "auto",
                        "transport": "http",
                        "healthy": False,
                        "tool_count": 0,
                    }
                ],
            }

    with (
        patch(
            "agentcc.views.connector_catalog.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=_FakeQS(),
        ),
        patch(
            "agentcc.views.connector_catalog.get_gateway_client",
            return_value=_FakeGatewayClient(),
        ),
    ):
        req = _make_request("/agentcc/connectors/catalog/?connected=true", org=org)
        resp = ConnectorCatalogListView.as_view()(req)
        assert [item["id"] for item in resp.data["results"]] == ["github"]
        card = resp.data["results"][0]["servers"][0]
        assert card["connected"] is True
        assert card["reachable"] is None
        assert card["status"] == "configured"


@pytest.mark.unit
def test_managed_connector_catalog_emits_per_provider_credential_and_readiness(
    tmp_path, monkeypatch
):
    """Catalog list and detail views emit per-provider managed_vendor credential
    and live managed_ready flags and preserve unready managed ranking through pagination."""
    bundle_path = tmp_path / "catalog.json"
    bundle_path.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "sha256": "managed-readiness-test",
                "apps": [
                    {
                        "id": "tavily",
                        "name": "Tavily",
                        "description": "Web search for agents.",
                        "category": "research",
                        "defaultProvider": "api-key",
                    },
                    {
                        "id": "managed-only",
                        "name": "Managed Only",
                        "description": "Managed-only vendor connector.",
                        "category": "research",
                        "defaultProvider": "managed",
                    },
                ],
                "providers": [
                    {
                        "id": "managed",
                        "app": "tavily",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://mcp.tavily.com/mcp/",
                        },
                        "auth": {
                            "kind": "managed_vendor",
                            "managedBy": "futureagi",
                            "billingModel": "managed_mcp_credits",
                            "requiresUserKey": False,
                        },
                    },
                    {
                        "id": "api-key",
                        "app": "tavily",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://mcp.tavily.com/mcp/",
                        },
                        "auth": {"kind": "api_key"},
                    },
                    {
                        "id": "managed",
                        "app": "managed-only",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://mcp.example.com/mcp/",
                        },
                        "auth": {
                            "kind": "managed_vendor",
                            "managedBy": "futureagi",
                            "billingModel": "managed_mcp_credits",
                            "requiresUserKey": False,
                        },
                    },
                ],
            }
        )
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_path))
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    org = SimpleNamespace(id="org-managed-readiness")

    # 1. Missing channel + vendor keys: unready managed provider stays demoted
    # through both detail and list (search_and_paginate_catalog) endpoints.
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_SECRET", raising=False)
    monkeypatch.delenv("MANAGED_VENDOR_KEY_TAVILY", raising=False)
    monkeypatch.delenv("MANAGED_VENDOR_KEY_MANAGED_ONLY", raising=False)

    with (
        patch(
            "agentcc.views.connector_catalog._org_catalog_servers_by_app",
            return_value={},
        ),
        patch("agentcc.views.connector_catalog._connected_app_ids", return_value=set()),
    ):
        list_unready = ConnectorCatalogListView.as_view()(
            _make_request("/agentcc/connectors/catalog/", org=org)
        )
        detail_unready = ConnectorCatalogAppView.as_view()(
            _make_request("/agentcc/connectors/catalog/tavily/", org=org),
            app_id="tavily",
        )

    assert list_unready.status_code == 200
    assert detail_unready.status_code == 200

    list_by_id = {app["id"]: app for app in list_unready.data["results"]}
    for tavily_card in (list_by_id["tavily"], detail_unready.data["result"]):
        assert tavily_card["default_provider"] == "api-key"
        assert tavily_card["supports_managed_instant"] is False
        managed_prov = next(p for p in tavily_card["providers"] if p["id"] == "managed")
        assert managed_prov["managed_ready"] is False
        assert managed_prov["credential"]["kind"] == "managed_vendor"
        assert managed_prov["credential"]["managed_by_platform"] is True
        assert managed_prov["credential"]["managed_ready"] is False
        assert managed_prov["connect"]["served"] is False
        assert managed_prov["connect"]["reason"] == "managed_key_channel_not_configured"

    managed_only_unready = list_by_id["managed-only"]
    assert managed_only_unready["status"] == "coming_soon"
    assert managed_only_unready["default_provider"] is None
    assert managed_only_unready["supports_managed_instant"] is False
    assert managed_only_unready["providers"][0]["managed_ready"] is False

    # 2. Gateway channel + tavily platform key configured: tavily managed provider
    # emits ready payload while managed-only remains unready.
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "https://api.futureagi.com")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "internal-mcp-test-secret")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-platform-test-key")

    with (
        patch(
            "agentcc.views.connector_catalog._org_catalog_servers_by_app",
            return_value={},
        ),
        patch("agentcc.views.connector_catalog._connected_app_ids", return_value=set()),
    ):
        list_ready = ConnectorCatalogListView.as_view()(
            _make_request("/agentcc/connectors/catalog/", org=org)
        )
        detail_ready = ConnectorCatalogAppView.as_view()(
            _make_request("/agentcc/connectors/catalog/tavily/", org=org),
            app_id="tavily",
        )

    assert list_ready.status_code == 200
    assert detail_ready.status_code == 200

    ready_by_id = {app["id"]: app for app in list_ready.data["results"]}
    for tavily_card in (ready_by_id["tavily"], detail_ready.data["result"]):
        assert tavily_card["default_provider"] == "managed"
        assert tavily_card["supports_managed_instant"] is True
        managed_prov = tavily_card["providers"][0]
        assert managed_prov["id"] == "managed"
        assert managed_prov["managed_ready"] is True
        assert managed_prov["credential"]["mode"] == "none"
        assert managed_prov["credential"]["kind"] == "managed_vendor"
        assert managed_prov["credential"]["managed_by_platform"] is True
        assert managed_prov["credential"]["managed_ready"] is True
        assert managed_prov["connect"]["served"] is True
        assert managed_prov["connect"]["state"] == "ready"

    still_unready = ready_by_id["managed-only"]
    assert still_unready["status"] == "coming_soon"
    assert still_unready["default_provider"] is None
    assert still_unready["providers"][0]["managed_ready"] is False
    assert (
        still_unready["providers"][0]["connect"]["reason"]
        == "managed_vendor_key_not_configured"
    )


@pytest.mark.unit
def test_catalog_list_attaches_credential_card_for_non_managed_providers(
    tmp_path, monkeypatch
):
    """Connectors list and detail routes attach effective credential cards for
    non-managed providers (both alongside managed providers and on non-managed
    apps) without mutating cached entries."""
    bundle_file = tmp_path / "catalog-non-managed-cred.json"
    bundle_file.write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "apps": [
                    {
                        "id": "stripe-api",
                        "name": "Stripe API",
                        "category": "payments",
                        "tier": "verified",
                    },
                    {
                        "id": "linear-oauth",
                        "name": "Linear",
                        "category": "productivity",
                        "tier": "verified",
                    },
                    {
                        "id": "public-docs",
                        "name": "Public Docs",
                        "category": "developer-tools",
                        "tier": "listed",
                    },
                ],
                "providers": [
                    {
                        "id": "official",
                        "app": "stripe-api",
                        "kind": "vendor_remote",
                        "auth": {
                            "kind": "api_key",
                            "credentialParts": [
                                {
                                    "in": "header",
                                    "name": "Authorization",
                                    "prefix": "Bearer ",
                                    "secret": True,
                                    "label": "Stripe Secret Key",
                                }
                            ],
                        },
                        "transport": {
                            "kind": "http",
                            "url": "https://mcp.stripe.com/mcp",
                        },
                    },
                    {
                        "id": "official",
                        "app": "linear-oauth",
                        "kind": "vendor_remote",
                        "auth": {"kind": "mcp_oauth"},
                        "transport": {
                            "kind": "http",
                            "url": "https://mcp.linear.app/mcp",
                        },
                    },
                    {
                        "id": "official",
                        "app": "public-docs",
                        "kind": "vendor_remote",
                        "auth": {"kind": "none"},
                        "transport": {
                            "kind": "http",
                            "url": "https://docs.example.com/mcp",
                        },
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    org = SimpleNamespace(id="org-cred-card")

    with (
        patch(
            "agentcc.views.connector_catalog._org_catalog_servers_by_app",
            return_value={},
        ),
        patch("agentcc.views.connector_catalog._connected_app_ids", return_value=set()),
    ):
        list_resp = ConnectorCatalogListView.as_view()(
            _make_request("/agentcc/connectors/catalog/", org=org)
        )
        detail_resp = ConnectorCatalogAppView.as_view()(
            _make_request("/agentcc/connectors/catalog/stripe-api/", org=org),
            app_id="stripe-api",
        )

    assert list_resp.status_code == 200
    assert detail_resp.status_code == 200
    by_id = {app["id"]: app for app in list_resp.data["results"]}

    stripe_cred = by_id["stripe-api"]["providers"][0]["credential"]
    assert stripe_cred["mode"] == "shared"
    assert stripe_cred["kind"] == "bearer"
    assert stripe_cred["label"] == "Stripe Secret Key"
    assert stripe_cred["in"] == "header"
    assert detail_resp.data["result"]["providers"][0]["credential"] == stripe_cred

    linear_cred = by_id["linear-oauth"]["providers"][0]["credential"]
    assert linear_cred["mode"] == "per_user"
    assert linear_cred["kind"] == "oauth"

    public_cred = by_id["public-docs"]["providers"][0]["credential"]
    assert public_cred["mode"] == "none"


@pytest.mark.unit
def test_org_catalog_servers_by_app_with_stubbed_live_status():
    """Verify healthy, unhealthy, dropped-shared, missing, and failed-status cards.

    A failed status call degrades to unchecked (reachable None, nothing
    discovered), while a shared server that previously refreshed and later
    reports healthy=False is marked unreachable even without last_error.
    """
    from agentcc.views.connector_catalog import _org_catalog_servers_by_app

    org = SimpleNamespace(id="org-stub")
    fake_cfg = SimpleNamespace(
        mcp={
            "enabled": True,
            "servers": {
                sid: {
                    "enabled": True,
                    "catalog_ref": f"{sid}/official@1.0.0",
                    "credential_mode": "none",
                }
                for sid in (
                    "healthy-docs",
                    "unhealthy-docs",
                    "dropped-shared-docs",
                    "missing-docs",
                )
            },
        }
    )

    class _FakeQS:
        def order_by(self, *_args, **_kwargs):
            return self

        def first(self):
            return fake_cfg

    class _StatusClient:
        def mcp_status(self, org_id=None):
            assert org_id == "org-stub"
            return {
                "servers": [
                    {
                        "server_id": "healthy-docs",
                        "healthy": True,
                        "tool_count": 4,
                        "last_refreshed_at": "2026-12-14T08:00:00Z",
                    },
                    {
                        "server_id": "unhealthy-docs",
                        "healthy": False,
                        "tool_count": 7,
                        "last_error": "dial tcp: i/o timeout",
                    },
                    {
                        "server_id": "dropped-shared-docs",
                        "healthy": False,
                        "tool_count": 5,
                        "last_error": "",
                        "last_refreshed_at": "2026-12-14T07:55:00Z",
                    },
                ]
            }

    class _FailingClient:
        def mcp_status(self, org_id=None):
            raise RuntimeError("gateway down")

    def cards(client):
        with (
            patch(
                "agentcc.views.connector_catalog.AgentccOrgConfig.no_workspace_objects.filter",
                return_value=_FakeQS(),
            ),
            patch(
                "agentcc.views.connector_catalog.get_gateway_client",
                return_value=client,
            ),
        ):
            by_app = _org_catalog_servers_by_app(org)
        return {app: servers[0] for app, servers in by_app.items()}

    live = cards(_StatusClient())
    assert live["healthy-docs"] == {
        "server_id": "healthy-docs",
        "catalog_ref": "healthy-docs/official@1.0.0",
        "provider": "official",
        "credential_mode": "none",
        "trusted_annotations": False,
        "enabled": True,
        "connected": True,
        "reachable": True,
        "healthy": True,
        "discovered": True,
        "tool_count": 4,
        "status": "healthy",
        "last_discovered_at": "2026-12-14T08:00:00Z",
    }

    unhealthy = live["unhealthy-docs"]
    assert unhealthy["connected"] is False
    assert unhealthy["reachable"] is False
    assert unhealthy["healthy"] is False
    assert unhealthy["discovered"] is False
    assert unhealthy["status"] == "unreachable"
    assert unhealthy["last_discovered_at"] is None

    dropped = live["dropped-shared-docs"]
    assert dropped["connected"] is False
    assert dropped["reachable"] is False
    assert dropped["healthy"] is False
    assert dropped["discovered"] is False
    assert dropped["status"] == "unreachable"
    assert dropped["last_discovered_at"] is None

    # Absent from gateway status: saved, but unchecked.
    missing = live["missing-docs"]
    assert missing["connected"] is True
    assert missing["reachable"] is None
    assert missing["healthy"] is None
    assert missing["discovered"] is False
    assert missing["tool_count"] == 0
    assert missing["status"] == "configured"

    # When the status call fails, every server degrades to unchecked.
    failed = cards(_FailingClient())
    for sid in (
        "healthy-docs",
        "unhealthy-docs",
        "dropped-shared-docs",
        "missing-docs",
    ):
        card = failed[sid]
        assert card["connected"] is True
        assert card["reachable"] is None
        assert card["healthy"] is None
        assert card["discovered"] is False
        assert card["tool_count"] == 0
        assert card["status"] == "configured"
