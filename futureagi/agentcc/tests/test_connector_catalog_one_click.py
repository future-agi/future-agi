"""Comprehensive tests for 1-click catalog enrichment, filters, ranking, OAuth readiness, and managed key bridging."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc import mcp_features
from agentcc.services import (
    connector_catalog_filter as catalog_filter,
)
from agentcc.services import (
    connector_oauth_clients as oauth_clients,
)
from agentcc.services import (
    connector_oauth_readiness as oauth_readiness,
)
from agentcc.services import (
    managed_connector_catalog as managed_catalog,
)
from agentcc.views import connector_catalog as catalog_views


def _clear_oauth_and_managed_env(monkeypatch):
    monkeypatch.delenv("AGENTCC_CONNECTOR_CLIENTS_FILE", raising=False)
    monkeypatch.delenv("AGENTCC_MANAGED_VENDOR_ENABLED", raising=False)
    monkeypatch.delenv("AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_DCR_ONE_CLICK_ENABLED", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_K2_APPS_ENABLED", raising=False)
    monkeypatch.delenv("AGENTCC_CONNECTORS_RUNTIME_URL", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_SECRET", raising=False)
    for key in list(oauth_readiness.os.environ):
        if key.startswith(("AGENTCC_CONNECTOR_CLIENT_", "MANAGED_VENDOR_KEY_")):
            monkeypatch.delenv(key, raising=False)
    for var_tuple in managed_catalog.STANDARD_VENDOR_KEY_ENV_MAP.values():
        for var in var_tuple:
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)


def _make_catalog_request(path: str, *, org_id: str = "org-1click"):
    factory = APIRequestFactory()
    request = factory.get(path)
    user = SimpleNamespace(
        id="user-1click",
        is_authenticated=True,
        get_membership_level=lambda _org: 1,
    )
    force_authenticate(request, user=user)
    request.organization = SimpleNamespace(id=org_id)
    request.workspace = None
    return request


@pytest.mark.unit
def test_mcp_features_dcr_one_click_and_readiness(monkeypatch):
    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)

    # Unset app registration -> dcr_one_click is False even on self-hosted
    assert mcp_features.app_registration_enabled() is False
    assert mcp_features.dcr_one_click_enabled() is False
    assert mcp_features.quick_connect_enabled() is True

    # Enabling APP_REGISTRATION enables DCR 1-click automatically
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")
    assert mcp_features.dcr_one_click_enabled() is True

    # Explicit DCR_ONE_CLICK=false overrides app_registration
    monkeypatch.setenv(mcp_features.DCR_ONE_CLICK, "false")
    assert mcp_features.dcr_one_click_enabled() is False

    # Hosted with all flags enabled reports clean one_click_readiness
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "1")
    monkeypatch.setenv(mcp_features.CLIENT_OAUTH, "1")
    monkeypatch.setenv(mcp_features.K2_APPS, "1")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "1")
    monkeypatch.delenv(mcp_features.DCR_ONE_CLICK, raising=False)
    assert mcp_features.one_click_readiness() == {
        "upstream_oauth": True,
        "client_oauth": True,
        "k2_apps": True,
        "app_registration": True,
        "dcr_one_click": True,
        "quick_connect": True,
    }


@pytest.mark.unit
def test_oauth_readiness_uncapped_groups_and_excluded_anthropic(monkeypatch, tmp_path):
    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")

    # Arbitrary non-hardcoded app group works via env AND via flat or nested clients file
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_CUSTOM_ERP_ID", "erp-client-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_CUSTOM_ERP_SECRET", "erp-client-sec")
    # Excluded Anthropic/Claude env vars MUST be ignored
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_ANTHROPIC_ID", "bad-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_ANTHROPIC_SECRET", "bad-sec")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_CLAUDE_ID", "bad-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_CLAUDE_SECRET", "bad-sec")

    # Flat JSON file (strict format) with a non-hardcoded group + Google + GitHub
    clients_file = tmp_path / "clients.json"
    clients_file.write_text(
        json.dumps(
            {
                "google": {"client_id": "goog-id", "client_secret": "goog-sec"},
                "discord": {"client_id": "disc-id", "client_secret": "disc-sec"},
                "anthropic": {
                    "client_id": "blocked-id",
                    "client_secret": "blocked-sec",
                },
            }
        ),
        encoding="utf-8",
    )
    clients_file.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))

    loaded = oauth_readiness.load_platform_clients()
    assert "custom-erp" in loaded
    assert "google" in loaded
    assert "discord" in loaded
    assert "anthropic" not in loaded
    assert "claude" not in loaded

    # Non-hardcoded preregistered provider is ready & 1-click
    custom_prov = {
        "id": "mcp",
        "app": "custom-erp",
        "kind": "vendor_mcp",
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "registration": ["preregistered"],
                "tokenUrl": "https://auth.custom-erp.example/token",
            },
        },
    }
    assert oauth_readiness.provider_platform_client_installed(custom_prov, "custom-erp")
    assert managed_catalog.is_platform_oauth_client_configured(
        "custom-erp", custom_prov
    )
    assert catalog_filter.classify_oauth_readiness(custom_prov) == "ready"
    assert (
        catalog_filter.classify_one_click_mode("custom-erp", custom_prov)
        == "oauth_platform"
    )

    # Google single client unlocks all Google Workspace apps (e.g. google-meet, google-tasks)
    meet_prov = {
        "id": "google-mcp",
        "app": "google-meet",
        "kind": "vendor_mcp",
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "clientGroup": "google-workspace-mcp",
                "registration": ["preregistered"],
                "tokenUrl": "https://oauth2.googleapis.com/token",
            },
        },
    }
    assert oauth_readiness.provider_platform_client_installed(meet_prov, "google-meet")
    assert (
        catalog_filter.classify_one_click_mode("google-meet", meet_prov)
        == "oauth_platform"
    )

    # Preregistered app from PREREGISTERED_PLATFORM_APPS ALSO works via env var (no file-only bug)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_ID", "gh-env-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_SECRET", "gh-env-sec")
    gh_prov = {
        "id": "remote",
        "app": "github",
        "kind": "vendor_mcp",
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "registration": ["preregistered"],
                "tokenUrl": "https://github.com/login/oauth/access_token",
            },
        },
    }
    assert (
        managed_catalog.is_platform_oauth_client_configured("github", gh_prov) is True
    )

    # Excluded Anthropic provider is always blocked
    anthropic_prov = {
        "id": "mcp",
        "app": "anthropic",
        "kind": "vendor_mcp",
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "registration": ["preregistered"],
                "tokenUrl": "https://auth.anthropic.com/token",
            },
        },
    }
    assert (
        oauth_readiness.provider_platform_client_installed(anthropic_prov, "anthropic")
        is False
    )
    assert oauth_clients._platform_client("anthropic") is None


@pytest.mark.unit
def test_managed_vendor_standard_key_bridge_requires_explicit_enable(monkeypatch):
    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-standard-key")
    monkeypatch.setenv("APIFY_API_TOKEN", "apify-standard-token")

    # Disabled by default -> standard env vars are NOT bridged
    assert managed_catalog.resolve_platform_vendor_key("perplexity") == (
        None,
        "unconfigured",
    )
    assert managed_catalog.resolve_platform_vendor_key("apify") == (
        None,
        "unconfigured",
    )

    # Explicitly enabling managed vendor mode activates clean fallback bridging
    monkeypatch.setenv("AGENTCC_MANAGED_VENDOR_ENABLED", "true")
    assert managed_catalog.resolve_platform_vendor_key("perplexity") == (
        "pplx-standard-key",
        "env_bridged",
    )
    assert managed_catalog.resolve_platform_vendor_key("apify") == (
        "apify-standard-token",
        "env_bridged",
    )

    # Explicit MANAGED_VENDOR_KEY_* always wins over standard key
    monkeypatch.setenv("MANAGED_VENDOR_KEY_PERPLEXITY", "pplx-managed-override")
    assert managed_catalog.resolve_platform_vendor_key("perplexity") == (
        "pplx-managed-override",
        "env",
    )


@pytest.mark.unit
def test_catalog_api_one_click_enrichment_filters_and_popular_sort(
    tmp_path, monkeypatch
):
    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_ID", "gh-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_SECRET", "gh-sec")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "internal-test-secret-123")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_PERPLEXITY", "pplx-test-key")

    bundle = {
        "version": "2026.12.29",
        "sha256": "one-click-test",
        "apps": [
            {
                "id": "z-api-only",
                "name": "Zebra API",
                "categories": ["developer"],
                "description": "API key only tool",
            },
            {
                "id": "perplexity",
                "name": "Perplexity",
                "categories": ["web-search", "research"],
                "description": "AI web search",
            },
            {
                "id": "aws-knowledge-mcp",
                "name": "AWS Knowledge",
                "categories": ["documentation"],
                "description": "Public AWS docs MCP",
            },
            {
                "id": "linear",
                "name": "Linear",
                "categories": ["project-management"],
                "description": "Issue tracking",
            },
            {
                "id": "github",
                "name": "GitHub",
                "categories": ["developer"],
                "description": "Code hosting",
            },
            {
                "id": "gmail",
                "name": "Gmail",
                "categories": ["email"],
                "description": "Email",
            },
        ],
        "providers": [
            {
                "id": "api-key",
                "app": "z-api-only",
                "kind": "vendor_mcp",
                "auth": {"kind": "api_key"},
                "transport": {"kind": "http", "url": "https://api.zebra.example/mcp"},
            },
            {
                "id": "managed",
                "app": "perplexity",
                "kind": "vendor_mcp",
                "auth": {
                    "kind": "managed_vendor",
                    "managedBy": "futureagi",
                    "billingModel": "managed_mcp_credits",
                    "requiresUserKey": False,
                },
                "transport": {"kind": "http", "url": "https://api.perplexity.ai/mcp"},
                "tools": [
                    {"name": "search"},
                    {"name": "ask"},
                    {"name": "deep_research"},
                ],
            },
            {
                "id": "public",
                "app": "aws-knowledge-mcp",
                "kind": "vendor_mcp",
                "auth": {"kind": "none"},
                "transport": {
                    "kind": "http",
                    "url": "https://knowledge-mcp.global.api.aws",
                },
                "tools": [{"name": "search_docs"}],
            },
            {
                "id": "mcp",
                "app": "linear",
                "kind": "vendor_mcp",
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {"registration": ["cimd", "dcr"]},
                },
                "transport": {"kind": "http", "url": "https://mcp.linear.app/mcp"},
                "triggers": [{"id": "issue_created"}],
            },
            {
                "id": "remote",
                "app": "github",
                "kind": "vendor_mcp",
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "registration": ["preregistered"],
                        "tokenUrl": "https://github.com/login/oauth/access_token",
                    },
                },
                "transport": {
                    "kind": "http",
                    "url": "https://api.githubcopilot.com/mcp/",
                },
                "triggers": [{"id": "pr_opened"}],
            },
            {
                "id": "google-mcp",
                "app": "gmail",
                "kind": "vendor_mcp",
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "clientGroup": "google-workspace-mcp",
                        "registration": ["preregistered"],
                        "tokenUrl": "https://oauth2.googleapis.com/token",
                    },
                },
                "transport": {
                    "kind": "http",
                    "url": "https://gmailmcp.googleapis.com/mcp/v1",
                },
            },
        ],
    }
    bundle_file = tmp_path / "catalog.json"
    bundle_file.write_text(json.dumps(bundle), encoding="utf-8")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))

    with (
        patch(
            "agentcc.views.connector_catalog._org_catalog_servers_by_app",
            return_value={},
        ),
        patch(
            "agentcc.views.connector_catalog._connected_app_ids",
            return_value={"z-api-only"},
        ),
    ):
        # Default Popular sort: Connected -> 1-Click OAuth Popular -> Instant -> No-Auth -> Own-App OAuth -> API Key
        resp = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/")
        )
        assert resp.status_code == 200
        ids = [item["id"] for item in resp.data["results"]]
        assert ids == [
            "z-api-only",  # Connected first!
            "github",  # 1-Click OAuth Popular (rank 1)
            "linear",  # 1-Click OAuth Popular (rank 5)
            "perplexity",  # Instant Managed Ready
            "aws-knowledge-mcp",  # No-Auth Ready
            "gmail",  # Own-App OAuth (google client not installed in this test)
        ]

        by_id = {item["id"]: item for item in resp.data["results"]}
        assert by_id["github"]["one_click"] is True
        assert by_id["github"]["one_click_mode"] == "oauth_platform"
        assert by_id["github"]["instant"] is False
        assert (
            by_id["github"]["quick_connect_url"]
            == "/agentcc/connectors/apps/github/quick-connect/"
        )
        assert "create_issue" in by_id["github"]["task_intents"]
        assert by_id["github"]["has_triggers"] is True

        assert by_id["linear"]["one_click"] is True
        assert by_id["linear"]["one_click_mode"] == "oauth_dcr"
        assert by_id["linear"]["has_triggers"] is True

        assert by_id["perplexity"]["one_click"] is True
        assert by_id["perplexity"]["one_click_mode"] == "instant"
        assert by_id["perplexity"]["instant"] is True
        assert "search_web" in by_id["perplexity"]["task_intents"]

        assert by_id["aws-knowledge-mcp"]["one_click"] is True
        assert by_id["aws-knowledge-mcp"]["one_click_mode"] == "no_auth"
        assert by_id["aws-knowledge-mcp"]["instant"] is True

        assert by_id["z-api-only"]["one_click"] is False
        assert by_id["z-api-only"]["one_click_mode"] is None

        # Filter: ?one_click=true
        oc_resp = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?one_click=true")
        )
        assert oc_resp.status_code == 200
        assert {item["id"] for item in oc_resp.data["results"]} == {
            "github",
            "linear",
            "perplexity",
            "aws-knowledge-mcp",
        }

        # Filter: ?instant=true
        inst_resp = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?instant=true")
        )
        assert inst_resp.status_code == 200
        assert {item["id"] for item in inst_resp.data["results"]} == {
            "perplexity",
            "aws-knowledge-mcp",
        }

        # Filter: ?auth=no_auth
        noauth_resp = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?auth=no_auth")
        )
        assert noauth_resp.status_code == 200
        assert [item["id"] for item in noauth_resp.data["results"]] == [
            "aws-knowledge-mcp"
        ]

        # Filter: ?intent=send_email and ?category=email (plural categories[] matching!)
        email_intent = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?intent=send_email")
        )
        assert [item["id"] for item in email_intent.data["results"]] == ["gmail"]

        email_cat = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?category=email")
        )
        assert [item["id"] for item in email_cat.data["results"]] == ["gmail"]

        # Filter: ?has_triggers=true
        trig_resp = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?has_triggers=true")
        )
        assert {item["id"] for item in trig_resp.data["results"]} == {
            "github",
            "linear",
        }

        # Detail endpoint also emits 1-click metadata
        detail = catalog_views.ConnectorCatalogAppView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/perplexity/"),
            app_id="perplexity",
        )
        assert detail.status_code == 200
        res = detail.data["result"]
        assert res["one_click"] is True
        assert res["one_click_mode"] == "instant"
        assert res["instant"] is True
        assert (
            res["quick_connect_url"]
            == "/agentcc/connectors/apps/perplexity/quick-connect/"
        )
        assert "search_web" in res["task_intents"]


@pytest.mark.unit
def test_shipped_catalog_popular_ranking_puts_one_click_ahead_of_api_key(monkeypatch):
    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")
    monkeypatch.setenv(mcp_features.K2_APPS, "true")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_ID", "goog-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_SECRET", "goog-sec")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_ID", "gh-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_SECRET", "gh-sec")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_SLACK_ID", "slack-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_SLACK_SECRET", "slack-sec")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "internal-test-secret-456")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_PERPLEXITY", "pplx-key")

    with (
        patch(
            "agentcc.views.connector_catalog._org_catalog_servers_by_app",
            return_value={},
        ),
        patch(
            "agentcc.views.connector_catalog._connected_app_ids",
            return_value=set(),
        ),
    ):
        resp = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?limit=20")
        )
        assert resp.status_code == 200
        top20 = resp.data["results"]
        assert len(top20) == 20
        # Top of default catalog MUST be 1-click apps, never a wall of API-key apps!
        assert all(item["one_click"] is True for item in top20)
        top_ids = [item["id"] for item in top20]
        assert "gmail" in top_ids
        assert "github" in top_ids
        assert "slack" in top_ids
        assert "notion" in top_ids
        assert "linear" in top_ids

        # Every card carries quick_connect_url
        assert all(
            item["quick_connect_url"]
            == f"/agentcc/connectors/apps/{item['id']}/quick-connect/"
            for item in top20
        )

        # ?one_click=true returns > 100 active 1-click apps on shipped catalog!
        oc = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request(
                "/agentcc/connectors/catalog/?one_click=true&limit=200"
            )
        )
        assert oc.status_code == 200
        assert oc.data["count"] >= 100

        # ?instant=true includes perplexity + zero-auth public MCPs
        inst = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?instant=true&limit=50")
        )
        assert inst.status_code == 200
        inst_ids = {item["id"] for item in inst.data["results"]}
        assert "perplexity" in inst_ids
        assert "aws-knowledge-mcp" in inst_ids


@pytest.mark.unit
def test_url_variables_suppress_one_click_and_most_tools_sort_counts_object_items(
    monkeypatch,
):
    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")

    bundle = {
        "version": "2.0.0",
        "sha256": "abc",
        "source_commit": "deadbeef",
        "apps": [
            {
                "id": "pendo",
                "name": "Pendo",
                "categories": ["analytics"],
                "providers": [
                    {
                        "id": "mcp",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://{region}.pendo.io/mcp",
                            "urlVariables": {"region": {"label": "Region"}},
                        },
                        "auth": {"kind": "mcp_oauth"},
                        "tools": {
                            "defaultPosture": "ask",
                            "items": [{"name": "t1"}],
                        },
                    }
                ],
            },
            {
                "id": "small-app",
                "name": "Small App",
                "categories": ["developer"],
                "providers": [
                    {
                        "id": "mcp",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://small.example/mcp",
                        },
                        "auth": {"kind": "none"},
                        "tools": {
                            "defaultPosture": "ask",
                            "items": [{"name": "only_one"}],
                        },
                    }
                ],
            },
            {
                "id": "rich-app",
                "name": "Rich App",
                "categories": ["developer"],
                "providers": [
                    {
                        "id": "mcp",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://rich.example/mcp",
                        },
                        "auth": {"kind": "none"},
                        "tools": {
                            "defaultPosture": "ask",
                            "items": [{"name": f"tool_{i}"} for i in range(6)],
                        },
                    }
                ],
            },
        ],
    }

    with (
        patch(
            "agentcc.views.connector_catalog._load_catalog_bundle",
            return_value=bundle,
        ),
        patch(
            "agentcc.views.connector_catalog._org_catalog_servers_by_app",
            return_value={},
        ),
        patch(
            "agentcc.views.connector_catalog._connected_app_ids",
            return_value=set(),
        ),
    ):
        resp = catalog_views.ConnectorCatalogListView.as_view()(
            _make_catalog_request("/agentcc/connectors/catalog/?sort=most_tools")
        )
        assert resp.status_code == 200
        results = resp.data["results"]
        # P2 fix: most_tools sorts accurately by len(tools["items"])
        assert results[0]["id"] == "rich-app"
        by_id = {item["id"]: item for item in results}
        # P1 #4 fix: required url_variables without defaults MUST NOT claim one_click=True
        assert by_id["pendo"]["one_click"] is False
        assert by_id["pendo"]["one_click_mode"] is None
        assert by_id["rich-app"]["one_click"] is True
        assert by_id["rich-app"]["one_click_mode"] == "no_auth"


@pytest.mark.unit
def test_clients_file_rejects_symlinks_permissive_modes_and_nested_wrapper(
    monkeypatch, tmp_path
):
    """Codex P1 #1 & #2: strict 0600/0400, O_NOFOLLOW, and flat JSON schema only."""
    _clear_oauth_and_managed_env(monkeypatch)
    valid_flat = json.dumps(
        {"github": {"client_id": "gh-id", "client_secret": "gh-sec"}}
    )

    # 1. Permissive 0644 file MUST be rejected by both readiness and oauth_clients
    permissive = tmp_path / "permissive-clients.json"
    permissive.write_text(valid_flat, encoding="utf-8")
    permissive.chmod(0o644)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(permissive))
    assert oauth_readiness.load_platform_clients() == {}
    with pytest.raises(oauth_clients.PlatformClientMisconfigured):
        oauth_clients._platform_from_file("github", str(permissive))

    # 2. Symlink pointing to a 0600 file MUST be rejected (O_NOFOLLOW)
    target = tmp_path / "real-clients.json"
    target.write_text(valid_flat, encoding="utf-8")
    target.chmod(0o600)
    link = tmp_path / "symlink-clients.json"
    link.symlink_to(target)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(link))
    assert oauth_readiness.load_platform_clients() == {}
    with pytest.raises(oauth_clients.PlatformClientMisconfigured):
        oauth_clients._platform_from_file("github", str(link))

    # 3. Mode 0600 & 0400 regular flat JSON files succeed
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(target))
    assert "github" in oauth_readiness.load_platform_clients()
    ref_600 = oauth_clients._platform_from_file("github", str(target))
    assert ref_600 is not None and ref_600.client_id == "gh-id"

    target.chmod(0o400)
    assert "github" in oauth_readiness.load_platform_clients()
    ref_400 = oauth_clients._platform_from_file("github", str(target))
    assert ref_400 is not None and ref_400.client_id == "gh-id"
    target.chmod(0o600)

    # 4. Nested {"clients": {...}} wrapper MUST be cleanly rejected by both loaders
    nested = tmp_path / "nested-clients.json"
    nested.write_text(
        json.dumps(
            {"clients": {"github": {"client_id": "gh-id", "client_secret": "gh-sec"}}}
        ),
        encoding="utf-8",
    )
    nested.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(nested))
    assert oauth_readiness.load_platform_clients() == {}
    with pytest.raises(oauth_clients.PlatformClientMisconfigured):
        oauth_clients._platform_from_file("github", str(nested))

    # 5. Extra unexpected keys inside an entry MUST be cleanly rejected
    extra_keys = tmp_path / "extra-keys-clients.json"
    extra_keys.write_text(
        json.dumps(
            {
                "github": {
                    "client_id": "gh-id",
                    "client_secret": "gh-sec",
                    "extra": "not-allowed",
                }
            }
        ),
        encoding="utf-8",
    )
    extra_keys.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(extra_keys))
    assert oauth_readiness.load_platform_clients() == {}
    with pytest.raises(oauth_clients.PlatformClientMisconfigured):
        oauth_clients._platform_from_file("github", str(extra_keys))


@pytest.mark.unit
def test_connector_k2_runtime_url_https_strict_default_and_opt_in_insecure(monkeypatch):
    """Codex P1 #3: runtime_url() stays HTTPS-strict by default; accepts internal
    http:// operator addresses only when AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL is truthy.
    """
    from agentcc.services import connector_k2

    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"
    )
    monkeypatch.delenv("AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL", raising=False)

    # Default: strictly rejects non-loopback plain HTTP
    assert connector_k2.runtime_url() is None

    # Explicit false: still rejects
    monkeypatch.setenv("AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL", "false")
    assert connector_k2.runtime_url() is None

    # Explicit opt-in: accepts internal Docker Compose operator address
    monkeypatch.setenv("AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL", "true")
    assert connector_k2.runtime_url() == "http://agentcc-connectors:8090"

    # Even with opt-in, malformed/path-bearing/invalid HTTP addresses stay rejected
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090/extra/path"
    )
    assert connector_k2.runtime_url() is None

    # HTTPS always works regardless of opt-in flag
    monkeypatch.delenv("AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL", raising=False)
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "https://connectors.futureagi.example"
    )
    assert connector_k2.runtime_url() == "https://connectors.futureagi.example"


@pytest.mark.unit
def test_enrich_app_one_click_prefers_ready_instant_over_dcr_and_no_auth_ignores_pricing(
    monkeypatch,
):
    """#37 Fix #1 & #2: Catalog one_click_mode prefers ready instant > no_auth > oauth,
    and auth.kind == "none" with pricing.model == "included" never becomes managed_vendor.
    """
    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "internal-test-secret-999")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-live-key")

    tavily_card = {
        "id": "tavily",
        "name": "Tavily",
        "providers": [
            {
                "id": "mcp-oauth",
                "kind": "vendor_mcp",
                "transport": {"kind": "http", "url": "https://mcp.tavily.com/mcp/"},
                "auth": {"kind": "mcp_oauth"},
            },
            {
                "id": "managed",
                "kind": "vendor_mcp",
                "transport": {"kind": "http", "url": "https://mcp.tavily.com/mcp/"},
                "auth": {"kind": "managed_vendor"},
                "managed_ready": True,
            },
        ],
    }
    enriched = catalog_filter.enrich_app_one_click(tavily_card)
    assert enriched["one_click"] is True
    assert enriched["one_click_mode"] == "instant"
    assert enriched["instant"] is True

    # auth.kind == "none" with pricing.model == "included" MUST stay no_auth (never managed)
    fx_prov = {
        "id": "futureagi-rest",
        "kind": "rest",
        "transport": {
            "kind": "http",
            "url": "https://{connectorsHost}/frankfurter-fx/mcp",
        },
        "auth": {"kind": "none"},
        "pricing": {"model": "included"},
        "credential": {"kind": "managed_vendor"},
    }
    assert managed_catalog.is_managed_vendor_provider(fx_prov) is False
    assert (
        catalog_filter.classify_one_click_mode(
            "frankfurter-fx", fx_prov, rest_runtime_configured=True
        )
        == "no_auth"
    )


@pytest.mark.unit
def test_wave2_standard_key_bridging_matches_catalog_ids_and_excludes_infra_secrets(
    monkeypatch,
):
    """Wave 2: Standard vendor key bridging covers all active managed_vendor
    catalog IDs (including hyphenated IDs like hugging-face, google-gemini,
    google-maps, mistral-ai, alpha-vantage, twelve-data, bright-data) and NEVER
    bridges internal infra/billing/analytics secrets.
    """
    _clear_oauth_and_managed_env(monkeypatch)
    samples = {
        "google-gemini": ("GEMINI_API_KEY", "AIza-test-gemini-key"),
        "google-maps": ("GOOGLE_MAPS_API_KEY", "AIza-test-maps-key"),
        "brave-search": ("BRAVE_SEARCH_API_KEY", "bsa-test-key"),
        "perplexity": ("PERPLEXITY_API_KEY", "pplx-test-key"),
    }
    for env_var, val in samples.values():
        monkeypatch.setenv(env_var, val)

    # Off by default: bridging stays disabled when flag is unset
    for app_id in samples:
        key, source = managed_catalog.resolve_platform_vendor_key(app_id)
        assert key is None and source == "unconfigured", (app_id, source)

    # On with AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS=true
    monkeypatch.setenv("AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS", "true")
    for app_id, (_, expected_val) in samples.items():
        key, source = managed_catalog.resolve_platform_vendor_key(app_id)
        assert key == expected_val and source == "env_bridged", (app_id, source)

    # Internal infrastructure / billing / analytics secrets MUST NEVER be bridged
    for forbidden_app in (
        "stripe",
        "posthog",
        "aws",
        "cloudflare",
        "supabase",
        "vercel",
        "resend",
        "sentry",
        "mailgun",
    ):
        assert forbidden_app not in managed_catalog.STANDARD_VENDOR_KEY_ENV_MAP


def test_enrich_app_one_click_stamps_oauth_connect_ready(monkeypatch):
    """1-click OAuth providers must emit connect.state=ready & one_click_ready=True
    so the Connectors catalog UI surfaces 1-Click OAuth instead of API key fallback."""
    from agentcc.services import connector_catalog_filter as ccf

    dcr_app = {
        "id": "notion",
        "name": "Notion",
        "providers": [
            {
                "id": "mcp",
                "kind": "vendor_mcp",
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {"registration": ["cimd", "dcr"]},
                },
                "credential": {"mode": "per_user", "kind": "oauth"},
                "transport": {"kind": "http", "url": "https://mcp.notion.com/mcp"},
            },
            {
                "id": "mcp-token",
                "kind": "vendor_mcp",
                "auth": {"kind": "api_key"},
                "credential": {"mode": "shared", "kind": "bearer"},
                "transport": {"kind": "http", "url": "https://mcp.notion.com/mcp"},
            },
        ],
    }
    enriched = ccf.enrich_app_one_click(dcr_app, upstream_oauth=True, dcr_enabled=True)
    assert enriched["one_click"] is True
    assert enriched["one_click_mode"] == "oauth_dcr"
    assert enriched["supports_one_click_oauth"] is True
    mcp_prov = next(p for p in enriched["providers"] if p["id"] == "mcp")
    assert mcp_prov["one_click_ready"] is True
    assert mcp_prov["connect"]["served"] is True
    assert mcp_prov["connect"]["state"] == "ready"
    assert mcp_prov["connect"]["one_click_ready"] is True
    assert mcp_prov["connect"]["registration"] == "dcr"

    # Respect explicit own_app.required=True or served=False without overriding
    blocked_app = {
        "id": "blocked-oauth",
        "name": "Blocked OAuth",
        "providers": [
            {
                "id": "mcp",
                "kind": "vendor_mcp",
                "auth": {"kind": "oauth2", "oauth2": {"registration": ["dcr"]}},
                "connect": {"served": True, "own_app": {"required": True}},
                "transport": {"kind": "http", "url": "https://example.com/mcp"},
            }
        ],
    }
    blocked = ccf.enrich_app_one_click(
        blocked_app, upstream_oauth=True, dcr_enabled=True
    )
    b_prov = blocked["providers"][0]
    assert b_prov["connect"]["own_app"]["required"] is True
    assert "one_click_ready" not in b_prov["connect"]
    assert blocked.get("supports_one_click_oauth") is not True


def test_pending_client_approval_is_not_marked_one_click_ready():
    """OAuth providers with clientApproval.required=True and no approvedAt must not
    be classified as 1-click ready or stamped connect.state=ready."""
    from agentcc.services import connector_catalog_filter as ccf

    pending_app = {
        "id": "intercom",
        "name": "Intercom",
        "providers": [
            {
                "id": "mcp",
                "kind": "vendor_mcp",
                "auth": {
                    "kind": "oauth2",
                    "clientApproval": {"required": True, "program": "Partner review"},
                    "oauth2": {"registration": ["dcr"]},
                },
                "credential": {"mode": "per_user", "kind": "oauth"},
                "transport": {"kind": "http", "url": "https://mcp.intercom.com/mcp"},
            }
        ],
    }
    enriched = ccf.enrich_app_one_click(
        pending_app, upstream_oauth=True, dcr_enabled=True
    )
    assert enriched["one_click"] is False
    assert enriched["one_click_mode"] is None
    assert enriched.get("supports_one_click_oauth") is not True
    assert enriched["providers"][0].get("connect") is None


def test_square_mcp_pending_client_approval_card_consistency_with_and_without_platform_client(
    tmp_path, monkeypatch
):
    """A [dcr, preregistered] provider with pending clientApproval (like square/mcp)
    must stay 100% consistent across is_platform_oauth_client_configured,
    connector_catalog._app_record, enrich_app_one_click, and ConnectorCatalogAppView:
    - Without a configured platform client: no false 1-click badge, connect.state is
      registration_required, own_app.required is True, availability is needs_setup.
    - With a configured platform client: 1-click oauth_platform ready, connect.state is
      ready, own_app is not required, availability is available, supports_one_click_oauth
      is True.
    - A DCR-only pending-approval provider (like gamma/mcp) never claims oauth_platform
      even if a stray client entry exists.
    """
    from agentcc.services import connector_catalog as cc
    from agentcc.services import connector_catalog_filter as ccf

    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")
    monkeypatch.setenv("AGENTCC_MCP_DCR_ONE_CLICK_ENABLED", "true")

    square_app = {
        "id": "square",
        "version": "1.0.0",
        "name": "Square",
        "description": "Payments and commerce",
        "eeCategory": "commerce",
        "group": "other",
        "categories": ["payments"],
        "tags": ["payments"],
        "docsUrl": "https://developer.squareup.com/docs/mcp",
        "defaultProvider": "mcp",
        "lifecycle": {"status": "active"},
        "vendor": {"name": "Square", "domains": ["squareup.com"]},
    }
    square_mcp = {
        "id": "mcp",
        "app": "square",
        "version": "1.1.1",
        "kind": "vendor_mcp",
        "publisher": "vendor",
        "vendorStatus": {"label": "beta"},
        "hosted": True,
        "trusted": False,
        "accountModes": ["agent", "user"],
        "transport": {
            "kind": "http",
            "url": "https://mcp.squareup.com/mcp",
            "era": "auto",
        },
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "authorizeUrl": "https://mcp.squareup.com/authorize",
                "tokenUrl": "https://mcp.squareup.com/token",
                "scopes": [],
                "pkce": True,
                "tokenBody": "form",
                "clientAuth": "body",
                "registration": ["dcr", "preregistered"],
            },
            "clientApproval": {
                "required": True,
                "program": "Square MCP DCR redirect-URI domain allowlist",
                "url": "https://forms.gle/tFJLDX4skizJMp9X8",
                "source": "https://developer.squareup.com/docs/mcp",
            },
        },
        "tools": {"source": "upstream_mcp", "defaultPosture": "ask"},
        "pricing": {"model": "vendor_plan"},
        "quality": {"tier": "listed", "owner": "connectors"},
        "lifecycle": {"status": "active"},
    }
    gamma_app = {
        "id": "gamma",
        "version": "1.0.0",
        "name": "Gamma",
        "description": "Presentations",
        "eeCategory": "productivity",
        "group": "other",
        "categories": ["design"],
        "tags": ["presentations"],
        "docsUrl": "https://developers.gamma.app/docs/gamma-mcp-server",
        "defaultProvider": "mcp",
        "lifecycle": {"status": "active"},
        "vendor": {"name": "Gamma", "domains": ["gamma.app"]},
    }
    gamma_mcp = {
        "id": "mcp",
        "app": "gamma",
        "version": "1.0.1",
        "kind": "vendor_mcp",
        "publisher": "vendor",
        "vendorStatus": {"label": "unknown"},
        "hosted": True,
        "trusted": False,
        "accountModes": ["agent", "user"],
        "transport": {
            "kind": "http",
            "url": "https://mcp.gamma.app/mcp",
            "era": "auto",
        },
        "auth": {
            "kind": "oauth2",
            "oauth2": {
                "authorizeUrl": "https://auth.gamma.app/oauth/authorize",
                "tokenUrl": "https://auth.gamma.app/oauth/token",
                "scopes": ["generate"],
                "pkce": True,
                "tokenBody": "form",
                "clientAuth": "body",
                "registration": ["dcr"],
            },
            "clientApproval": {
                "required": True,
                "program": "Gamma MCP redirect-URI allowlist",
                "url": "https://developers.gamma.app/docs/gamma-mcp-server",
                "source": "https://developers.gamma.app/docs/gamma-mcp-server",
            },
        },
        "tools": {"source": "upstream_mcp", "defaultPosture": "ask"},
        "pricing": {"model": "vendor_plan"},
        "quality": {"tier": "listed", "owner": "connectors"},
        "lifecycle": {"status": "active"},
    }

    bundle_file = tmp_path / "catalog.json"
    bundle_file.write_text(
        json.dumps(
            {
                "schema": "connector-catalog-bundle/v1",
                "version": "2026.12.30.3",
                "sha256": "0" * 64,
                "sourceCommit": "1" * 40,
                "apps": [square_app, gamma_app],
                "providers": [square_mcp, gamma_mcp],
                "platforms": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    monkeypatch.setattr(cc, "_cache", None)
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)
    try:

        def _app_record_for(app_id: str) -> dict:
            entry = cc.load_bundle().apps[app_id]
            rec = cc._app_record(entry, [])
            assert rec is not None
            return rec

        # 1. Without a Square platform client configured: NO false 1-click anywhere.
        assert (
            managed_catalog.is_platform_oauth_client_configured("square", square_mcp)
            is False
        )
        assert (
            ccf.classify_one_click_mode(
                "square", square_mcp, upstream_oauth=True, dcr_enabled=True
            )
            is None
        )
        card_no_plat = _app_record_for("square")
        prov_no_plat = card_no_plat["providers"][0]
        assert card_no_plat["availability"] == "needs_setup"
        assert card_no_plat["supports_one_click_oauth"] is False
        assert prov_no_plat["connect"]["state"] == "registration_required"
        assert prov_no_plat["connect"]["one_click_ready"] is False
        assert prov_no_plat["connect"]["own_app"]["required"] is True

        enriched_no_plat = ccf.enrich_app_one_click(
            {**square_app, "providers": [square_mcp]},
            upstream_oauth=True,
            dcr_enabled=True,
        )
        assert enriched_no_plat["one_click"] is False
        assert enriched_no_plat["one_click_mode"] is None
        assert enriched_no_plat.get("supports_one_click_oauth") is not True

        with (
            patch.object(catalog_views, "_org_catalog_servers_by_app", return_value={}),
            patch.object(catalog_views, "_add_catalog_available", return_value=True),
            patch.object(
                catalog_views.managed_tool_pricing,
                "get_managed_pricing_summary",
                return_value=None,
            ),
        ):
            resp_no = catalog_views.ConnectorCatalogAppView.as_view()(
                _make_catalog_request("/agentcc/connectors/catalog/square/"),
                app_id="square",
            )
            assert resp_no.status_code == 200
            res_no = resp_no.data["result"]
            assert res_no["one_click"] is False
            assert res_no["one_click_mode"] is None
            assert res_no.get("supports_one_click_oauth") is not True

        # 2. With a Square (and stray Gamma) platform client installed:
        #    Square unlocks oauth_platform consistently across every layer,
        #    while DCR-only Gamma stays blocked.
        clients_file = tmp_path / "clients.json"
        clients_file.write_text(
            json.dumps(
                {
                    "square": {
                        "client_id": "sq-platform-client-id",
                        "client_secret": "sq-platform-client-secret",
                    },
                    "gamma": {
                        "client_id": "gamma-stray-id",
                        "client_secret": "gamma-stray-secret",
                    },
                }
            ),
            encoding="utf-8",
        )
        clients_file.chmod(0o600)
        monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))
        monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
        monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

        assert (
            managed_catalog.is_platform_oauth_client_configured("square", square_mcp)
            is True
        )
        assert (
            ccf.classify_one_click_mode(
                "square", square_mcp, upstream_oauth=True, dcr_enabled=True
            )
            == "oauth_platform"
        )
        card_plat = _app_record_for("square")
        prov_plat = card_plat["providers"][0]
        assert card_plat["availability"] == "available"
        assert card_plat["supports_one_click_oauth"] is True
        assert prov_plat["connect"]["state"] == "ready"
        assert prov_plat["connect"]["one_click_ready"] is True
        assert (prov_plat["connect"].get("own_app") or {}).get("required") is not True

        enriched_plat = ccf.enrich_app_one_click(
            {**square_app, "providers": [square_mcp]},
            upstream_oauth=True,
            dcr_enabled=True,
        )
        assert enriched_plat["one_click"] is True
        assert enriched_plat["one_click_mode"] == "oauth_platform"
        assert enriched_plat["supports_one_click_oauth"] is True
        assert enriched_plat["providers"][0]["connect"]["state"] == "ready"
        assert enriched_plat["providers"][0]["connect"]["one_click_ready"] is True
        assert enriched_plat["providers"][0]["connect"]["registration"] == "platform"

        with (
            patch.object(catalog_views, "_org_catalog_servers_by_app", return_value={}),
            patch.object(catalog_views, "_add_catalog_available", return_value=True),
            patch.object(
                catalog_views.managed_tool_pricing,
                "get_managed_pricing_summary",
                return_value=None,
            ),
        ):
            resp_yes = catalog_views.ConnectorCatalogAppView.as_view()(
                _make_catalog_request("/agentcc/connectors/catalog/square/"),
                app_id="square",
            )
            assert resp_yes.status_code == 200
            res_yes = resp_yes.data["result"]
            assert res_yes["one_click"] is True
            assert res_yes["one_click_mode"] == "oauth_platform"
            assert res_yes["supports_one_click_oauth"] is True
            assert res_yes["providers"][0]["connect"]["state"] == "ready"
            assert res_yes["providers"][0]["connect"]["one_click_ready"] is True

        # DCR-only pending-approval Gamma must NEVER claim oauth_platform.
        assert (
            managed_catalog.is_platform_oauth_client_configured("gamma", gamma_mcp)
            is False
        )
        assert (
            ccf.classify_one_click_mode(
                "gamma", gamma_mcp, upstream_oauth=True, dcr_enabled=True
            )
            is None
        )
        gamma_card = _app_record_for("gamma")
        assert gamma_card["availability"] == "needs_setup"
        assert gamma_card["supports_one_click_oauth"] is False
        assert gamma_card["providers"][0]["connect"]["state"] == "registration_required"
        assert gamma_card["providers"][0]["connect"]["own_app"]["required"] is True
    finally:
        monkeypatch.setattr(cc, "_cache", None)


def test_shipped_catalog_live_probe_drift_fixes_and_square_consistency(
    tmp_path, monkeypatch
):
    """Verify the real shipped catalog.json.gz reflects all live-probe drift fixes
    and keeps Square consistent across both catalog card paths with and without
    an installed platform client."""
    import gzip

    from agentcc.services import connector_catalog as cc
    from agentcc.services import connector_catalog_filter as ccf
    from agentcc.services import connector_catalog_parts as parts

    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")
    monkeypatch.setenv("AGENTCC_MCP_DCR_ONE_CLICK_ENABLED", "true")
    monkeypatch.setattr(cc, "_cache", None)

    with gzip.open(parts.bundle_path()) as fh:
        raw = json.load(fh)
    provs = {(p["app"], p["id"]): p for p in raw["providers"]}

    # 1. synq-data URLs, qdrant CIMD, microsoft-entra-id scopes
    assert (
        provs[("synq-data", "mcp-oauth")]["transport"]["url"]
        == "https://mcp.synq.io/mcp"
    )
    assert (
        provs[("synq-data", "vendor-mcp")]["transport"]["url"]
        == "https://mcp.synq.io/mcp"
    )
    assert provs[("qdrant", "mcp")]["auth"]["oauth2"]["registration"] == ["cimd"]
    entra_scopes = provs[("microsoft-entra-id", "admin-mcp")]["auth"]["oauth2"][
        "scopes"
    ]
    assert (
        "https://mcp.svc.cloud.microsoft/admin/EntitlementMgmt-SubjectAccess.ReadWrite"
        not in entra_scopes
    )
    assert "https://mcp.svc.cloud.microsoft/admin/MCP.Server.Access" in entra_scopes
    assert "https://mcp.svc.cloud.microsoft/admin/User.Read" in entra_scopes

    # 2. All 12 refused-DCR providers (7 oauth2 + 5 mcp_oauth) have pending clientApproval
    #    and zero false 1-click badges without a configured platform client.
    refused_dcr = (
        "square",
        "gamma",
        "gitguardian",
        "rudderstack",
        "shippo",
        "whatsapp-business",
        "zoominfo",
        "cartesia",
        "docsend",
        "highlevel",
        "omnisend",
        "tavus",
    )
    bundle = cc.load_bundle()
    for app_id in refused_dcr:
        prov = provs[(app_id, "mcp")]
        approval = prov["auth"].get("clientApproval") or {}
        assert approval.get("required") is True, app_id
        assert not approval.get("approvedAt"), app_id
        assert (
            managed_catalog.is_platform_oauth_client_configured(app_id, prov) is False
        ), app_id
        assert (
            ccf.classify_one_click_mode(
                app_id, prov, upstream_oauth=True, dcr_enabled=True
            )
            is None
        ), app_id
        card = cc._app_record(bundle.apps[app_id], [])
        assert card is not None, app_id
        assert card["availability"] == "needs_setup", app_id
        assert card["supports_one_click_oauth"] is False, app_id

    # 3. With a Square platform client configured, shipped square/mcp unlocks oauth_platform cleanly.
    clients_file = tmp_path / "square-clients.json"
    clients_file.write_text(
        json.dumps({"square": {"client_id": "sq-id", "client_secret": "sq-secret"}}),
        encoding="utf-8",
    )
    clients_file.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))
    sq_prov = provs[("square", "mcp")]
    assert (
        sq_prov["auth"]["clientApproval"]["url"]
        == "https://forms.gle/tFJLDX4skizJMp9X8"
    )
    assert (
        managed_catalog.is_platform_oauth_client_configured("square", sq_prov) is True
    )
    assert (
        ccf.classify_one_click_mode(
            "square", sq_prov, upstream_oauth=True, dcr_enabled=True
        )
        == "oauth_platform"
    )
    sq_card = cc._app_record(bundle.apps["square"], [])
    assert sq_card is not None
    assert sq_card["availability"] == "available"
    assert sq_card["supports_one_click_oauth"] is True
    sq_mcp_card = next(p for p in sq_card["providers"] if p["id"] == "mcp")
    assert sq_mcp_card["connect"]["state"] == "ready"
    assert sq_mcp_card["connect"]["one_click_ready"] is True
    assert (sq_mcp_card["connect"].get("own_app") or {}).get("required") is not True


def test_pending_client_approval_mcp_oauth_ignores_stray_clients_and_approved_dcr_keeps_platform_fallback(
    tmp_path, monkeypatch
):
    """Two invariants:
    1. mcp_oauth providers with pending clientApproval (cartesia, docsend, highlevel,
       omnisend, tavus, mongodb-atlas) have no tokenUrl and must NEVER fall through to
       a stray installed platform client (even if clients_file contains an entry).
    2. Approved DCR/CIMD-only oauth2 apps (no pending clientApproval, e.g. linear,
       sentry) preserve origin/dev oauth_platform fallback when DCR 1-click is off.
    """
    import gzip

    from agentcc.services import connector_catalog as cc
    from agentcc.services import connector_catalog_filter as ccf
    from agentcc.services import connector_catalog_parts as parts

    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")
    monkeypatch.setenv("AGENTCC_MCP_DCR_ONE_CLICK_ENABLED", "true")
    monkeypatch.setattr(cc, "_cache", None)

    pending_mcp_oauth = (
        "cartesia",
        "docsend",
        "highlevel",
        "omnisend",
        "tavus",
        "mongodb-atlas",
    )
    approved_dcr_only = ("linear", "sentry")

    clients_payload = {
        app_id: {
            "client_id": f"{app_id}-stray-client-id",
            "client_secret": f"{app_id}-stray-client-secret",
        }
        for app_id in (*pending_mcp_oauth, *approved_dcr_only)
    }
    clients_file = tmp_path / "stray-and-approved-clients.json"
    clients_file.write_text(json.dumps(clients_payload), encoding="utf-8")
    clients_file.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))

    with gzip.open(parts.bundle_path()) as fh:
        raw = json.load(fh)
    provs = {(p["app"], p["id"]): p for p in raw["providers"]}
    bundle = cc.load_bundle()

    # 1. All 6 pending-approval mcp_oauth providers reject stray clients cleanly.
    for app_id in pending_mcp_oauth:
        prov = provs[(app_id, "mcp")]
        assert prov["auth"]["kind"] == "mcp_oauth", app_id
        assert (prov["auth"].get("clientApproval") or {}).get("required") is True, (
            app_id
        )
        assert not (prov["auth"].get("clientApproval") or {}).get("approvedAt"), app_id
        assert (
            managed_catalog.is_platform_oauth_client_configured(app_id, prov) is False
        ), app_id
        assert (
            ccf.classify_one_click_mode(
                app_id, prov, upstream_oauth=True, dcr_enabled=True
            )
            is None
        ), app_id
        assert (
            ccf.classify_one_click_mode(
                app_id, prov, upstream_oauth=True, dcr_enabled=False
            )
            is None
        ), app_id
        card = cc._app_record(bundle.apps[app_id], [])
        assert card is not None, app_id
        assert card["availability"] == "needs_setup", app_id
        assert card["supports_one_click_oauth"] is False, app_id
        mcp_card = next(p for p in card["providers"] if p["id"] == "mcp")
        assert mcp_card["connect"]["state"] == "registration_required", app_id
        assert mcp_card["connect"]["one_click_ready"] is False, app_id
        assert mcp_card["connect"]["own_app"]["required"] is True, app_id

    # 2. Approved DCR/CIMD-only oauth2 apps preserve oauth_platform fallback when DCR is off.
    monkeypatch.setenv("AGENTCC_MCP_DCR_ONE_CLICK_ENABLED", "false")
    for app_id in approved_dcr_only:
        prov = provs[(app_id, "mcp")]
        assert prov["auth"]["kind"] == "oauth2", app_id
        assert not prov["auth"].get("clientApproval"), app_id
        reg = prov["auth"]["oauth2"].get("registration") or []
        assert "preregistered" not in reg and ({"dcr", "cimd"} & set(reg)), app_id
        assert (
            managed_catalog.is_platform_oauth_client_configured(app_id, prov) is True
        ), app_id
        assert (
            ccf.classify_one_click_mode(
                app_id, prov, upstream_oauth=True, dcr_enabled=False
            )
            == "oauth_platform"
        ), app_id


_REFUSED_DCR_MCP_OAUTH = (
    "cartesia",
    "docsend",
    "highlevel",
    "omnisend",
    "tavus",
    "mongodb-atlas",
)
_REFUSED_DCR_OAUTH2 = (
    "gamma",
    "gitguardian",
    "rudderstack",
    "shippo",
    "whatsapp-business",
    "zoominfo",
)


@pytest.mark.unit
@pytest.mark.parametrize("dcr_one_click", [True, False], ids=["dcr_on", "dcr_off"])
def test_served_cards_ignore_stray_platform_clients_on_refused_dcr_apps(
    tmp_path, monkeypatch, dcr_one_click
):
    """The real ConnectorCatalogAppView over the shipped catalog, with a platform
    client installed for every app under test.

    The view annotates ``credential.kind = "oauth"`` before the card is classified,
    so the pending-approval guards must read the declared ``auth.kind``. Classifying
    the raw catalog record alone does not exercise that.
    """
    from agentcc.services import connector_catalog as cc

    _clear_oauth_and_managed_env(monkeypatch)
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.APP_REGISTRATION, "true")
    monkeypatch.setenv(mcp_features.DCR_ONE_CLICK, "true" if dcr_one_click else "false")
    monkeypatch.setattr(cc, "_cache", None)

    refused = (*_REFUSED_DCR_MCP_OAUTH, *_REFUSED_DCR_OAUTH2)
    unchanged = ("square", "figma", "slack", "linear")
    clients_file = tmp_path / "clients.json"
    clients_file.write_text(
        json.dumps(
            {
                group: {"client_id": f"{group}-id", "client_secret": f"{group}-sec"}
                for group in (*refused, *unchanged)
            }
        ),
        encoding="utf-8",
    )
    clients_file.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))

    def served(app_id):
        response = catalog_views.ConnectorCatalogAppView.as_view()(
            _make_catalog_request(f"/agentcc/connectors/catalog/{app_id}/"),
            app_id=app_id,
        )
        assert response.status_code == 200, app_id
        card = response.data["result"]
        return card, next(p for p in card["providers"] if p["id"] == "mcp")

    with (
        patch.object(catalog_views, "_org_catalog_servers_by_app", return_value={}),
        patch.object(
            catalog_views.managed_tool_pricing,
            "get_managed_pricing_summary",
            return_value=None,
        ),
    ):
        served_modes = {
            app_id: served(app_id)[0]["one_click_mode"] for app_id in refused
        }
        assert served_modes == dict.fromkeys(refused)

        for app_id in refused:
            card, mcp = served(app_id)
            # The conditions of the bug hold: annotated kind, declared kind,
            # and an installed client that would serve this provider.
            assert mcp["credential"]["kind"] == "oauth", app_id
            assert mcp["auth"]["kind"] == (
                "mcp_oauth" if app_id in _REFUSED_DCR_MCP_OAUTH else "oauth2"
            ), app_id
            assert oauth_readiness.provider_platform_client_installed(
                mcp, app_id=app_id
            ), app_id

            assert card["one_click"] is False, app_id
            assert card["instant"] is False, app_id
            assert card.get("supports_one_click_oauth") is not True, app_id
            for provider in card["providers"]:
                assert provider.get("one_click_ready") is not True, app_id
                connect = provider.get("connect") or {}
                assert connect.get("one_click_ready") is not True, app_id
            # The card asks the organization for its own OAuth app instead.
            assert mcp["connect"]["configure_oauth"] is True, app_id

        # Apps that accept a preregistered client, or whose DCR is not refused,
        # keep their 1-click sign-in.
        for app_id in unchanged:
            card, mcp = served(app_id)
            assert mcp["credential"]["kind"] == "oauth", app_id
            assert card["one_click"] is True, app_id
            assert card["one_click_mode"] == "oauth_platform", app_id
            assert card["supports_one_click_oauth"] is True, app_id
            assert mcp["one_click_ready"] is True, app_id
            assert mcp["connect"]["state"] == "ready", app_id
            assert mcp["connect"]["one_click_ready"] is True, app_id


@pytest.mark.django_db
def test_overlay_managed_pricing_reflects_live_db_override_without_stale_cache(
    monkeypatch,
):
    """Catalog managed_pricing reflects live ManagedToolPriceRate DB overrides
    rather than stale cached static cards."""
    from decimal import Decimal

    from django.utils import timezone

    from agentcc.models.managed_tool_price_rate import ManagedToolPriceRate
    from agentcc.services import managed_tool_pricing
    from agentcc.views import connector_catalog as vcc

    monkeypatch.setenv("AGENTCC_MANAGED_VENDOR_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS", "true")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://backend")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "a" * 32)
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-maps-key")
    app = {
        "id": "google-maps",
        "name": "Google Maps",
        "providers": [
            {
                "id": "managed",
                "kind": "rest",
                "auth": {"kind": "managed_vendor", "managedBy": "futureagi"},
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/google-maps/mcp",
                },
            }
        ],
    }
    cached = vcc._apply_effective_managed_readiness(app, rest_runtime_configured=True)
    # Static default before DB override
    base_summaries = managed_tool_pricing.get_all_managed_pricing_summaries()
    out_default = vcc._overlay_managed_pricing(cached, base_summaries)
    assert out_default["managed_pricing"]["billed_usd_per_unit"] == "0.035000"
    assert out_default["managed_pricing"]["unit"] == "call"

    # Live DB override ($0.05) immediately reflected without touching cached bundle
    ManagedToolPriceRate.objects.update_or_create(
        app_id="google-maps",
        tool_name="",
        defaults={
            "unit": "call",
            "upstream_usd_per_unit": Decimal("0.05"),
            "markup_bps": 0,
            "is_active": True,
            "last_verified_at": timezone.now(),
            "vendor_pricing_url": "https://mapsplatform.google.com/pricing/",
        },
    )
    live_summaries = managed_tool_pricing.get_all_managed_pricing_summaries()
    out_live = vcc._overlay_managed_pricing(cached, live_summaries)
    assert out_live["managed_pricing"]["billed_usd_per_unit"] == "0.050000"
    assert (
        out_live["providers"][0]["managed_pricing"]["billed_usd_per_unit"] == "0.050000"
    )
    # Cached dict itself remains unmutated
    assert "managed_pricing" not in cached
