"""Unit tests for connector catalog filtering, OAuth-first ranking, fast search,
and per-user/API-key attribution enrichment.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from agentcc.services.attribution_enrichment import (
    api_key_info_for,
    format_iso_utc,
    parse_analytics_window,
    user_info_for,
)
from agentcc.services.connector_catalog_filter import (
    ENDPOINT_UNREACHABLE_REASON,
    OAUTH_NOT_BUILT_REASON,
    classify_auth_mode,
    classify_oauth_readiness,
    extract_provider_host,
    filter_app_providers,
    has_unreachable_host,
    is_oauth_first_provider,
    is_placeholder_or_demo_host,
    is_rest_oauth_unsupported,
    rank_providers_oauth_first,
    search_and_paginate_catalog,
    summarize_catalog_counts,
)


def test_extract_provider_host_handles_templates_and_ports():
    assert extract_provider_host("https://api.github.com/v1/repos") == "api.github.com"
    assert extract_provider_host("https://API.Slack.COM:443/api") == "api.slack.com"
    assert extract_provider_host("https://{tenant}.zendesk.com/api") is None
    assert extract_provider_host("") is None
    assert extract_provider_host(None) is None


def test_dead_and_placeholder_hosts_filtered_with_exemptions():
    assert is_placeholder_or_demo_host("demo.example-vendor.io") is True
    assert is_placeholder_or_demo_host("sandbox-api.vendor.com") is True
    assert is_placeholder_or_demo_host("your-org.vendor.com") is True
    assert is_placeholder_or_demo_host("sub.moodledemo.net") is True
    assert is_placeholder_or_demo_host("localhost") is False
    assert is_placeholder_or_demo_host("api.stripe.com") is False

    dead_provider = {"id": "dead-rest", "url_template": "https://api.alation.com/v1"}
    assert has_unreachable_host(dead_provider) is True

    demo_provider = {"id": "demo-rest", "url_template": "https://demo.vendor.io/v1"}
    assert has_unreachable_host(demo_provider) is True

    # Customer-supplied host selector exempts placeholder host
    tenant_provider = {
        "id": "tenant-rest",
        "url_template": "https://demo.vendor.io/v1",
        "credential": {
            "kind": "api_key",
            "customer_parts": [{"kind": "host_selector"}],
        },
    }
    assert has_unreachable_host(tenant_provider) is False

    # Explicit OAuth sandbox provider (e.g. Salesforce Sandbox) is allowed
    sf_sandbox = {
        "id": "salesforce-sandbox-oauth",
        "url_template": "https://test.salesforce.com/services/oauth2/token",
        "credential": {"kind": "oauth2"},
    }
    assert has_unreachable_host(sf_sandbox) is False


def test_oauth_first_classification_and_ranking():
    api_key_prov = {
        "id": "slack-key",
        "tier": "verified",
        "credential": {"kind": "api_key"},
    }
    managed_prov = {
        "id": "slack-managed",
        "tier": "listed",
        "credential": {"kind": "managed"},
    }
    oauth_listed = {
        "id": "slack-oauth-l",
        "tier": "listed",
        "credential": {"kind": "oauth2"},
    }
    oauth_verified = {
        "id": "slack-oauth-v",
        "tier": "verified",
        "credential": {"kind": "oauth"},
    }

    assert classify_auth_mode(oauth_verified) == "oauth"
    assert is_oauth_first_provider(oauth_verified) is True
    assert classify_auth_mode(managed_prov) == "managed"
    assert classify_auth_mode(api_key_prov) == "api_key"
    assert is_oauth_first_provider(api_key_prov) is False

    ranked = rank_providers_oauth_first(
        [api_key_prov, managed_prov, oauth_listed, oauth_verified]
    )
    assert [p["id"] for p in ranked] == [
        "slack-oauth-v",
        "slack-oauth-l",
        "slack-managed",
        "slack-key",
    ]


def test_filter_app_providers_marks_all_dead_as_coming_soon():
    app = {
        "id": "dead-app",
        "name": "Dead App",
        "providers": [
            {
                "id": "p1",
                "url_template": "https://api.alation.com/v1",
                "credential": {"kind": "api_key"},
            },
        ],
    }
    filtered = filter_app_providers(app)
    assert filtered["status"] == "coming_soon"
    assert filtered["default_provider"] is None
    assert filtered["unavailable_reason"] == ENDPOINT_UNREACHABLE_REASON


def test_honest_dynamic_catalog_counts_never_inflate_verified():
    apps = [
        {
            "id": "github",
            "name": "GitHub",
            "providers": [
                {
                    "id": "gh-oauth",
                    "tier": "verified",
                    "credential": {"kind": "oauth2"},
                    "tools": [{"name": "list_repos"}, {"name": "create_issue"}],
                }
            ],
        },
        {
            "id": "custom-listed",
            "name": "Custom Listed",
            "providers": [
                {
                    "id": "cl-key",
                    "tier": "listed",
                    "credential": {"kind": "api_key"},
                    "tools": [{"name": "ping"}],
                }
            ],
        },
        {
            "id": "held-app",
            "name": "Held App",
            "status": "coming_soon",
            "providers": [
                {"id": "h-oauth", "tier": "verified", "credential": {"kind": "oauth"}}
            ],
        },
    ]
    counts = summarize_catalog_counts(apps)
    assert counts["total"] == 3
    assert counts["connectable"] == 2
    assert counts["coming_soon"] == 1
    assert counts["verified"] == 1
    assert counts["listed"] == 2
    assert counts["oauth_ready"] == 1
    assert counts["inline_tools"] == 3


def test_fast_catalog_search_and_pagination_under_latency_budget():
    synthetic = [
        {
            "id": f"app-{i}",
            "name": f"Connector App {i}" if i % 10 != 0 else f"Slack Workspace {i}",
            "category": "messaging" if i % 10 == 0 else "productivity",
            "description": "Team collaboration connector",
            "providers": [
                {
                    "id": f"p-{i}-key",
                    "tier": "listed",
                    "url_template": f"https://api.vendor{i}.com/v1",
                    "credential": {"kind": "api_key"},
                },
                {
                    "id": f"p-{i}-oauth",
                    "tier": "verified",
                    "url_template": f"https://api.vendor{i}.com/oauth",
                    "credential": {"kind": "oauth2"},
                },
            ],
        }
        for i in range(1000)
    ]
    # Add 50 unreachable apps that must be excluded by default
    for i in range(50):
        synthetic.append(
            {
                "id": f"dead-{i}",
                "name": f"Slack Dead {i}",
                "category": "messaging",
                "providers": [
                    {"id": f"d-{i}", "url_template": "https://api.alation.com/v1"}
                ],
            }
        )

    t0 = time.perf_counter()
    page1 = search_and_paginate_catalog(
        synthetic, query="slack", category="messaging", page=1, limit=25
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert elapsed_ms < 1500, f"Catalog search took {elapsed_ms:.1f}ms (budget <1500ms)"
    assert page1["count"] == 100
    assert len(page1["results"]) == 25
    assert page1["total_pages"] == 4
    assert page1["next"] == 2
    assert page1["previous"] is None
    assert page1["results"][0]["auth_mode"] == "oauth"
    assert page1["summary"]["verified"] == 100
    assert page1["summary"]["oauth_ready"] == 100


def test_parse_analytics_window_validation_and_formatting():
    now = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
    range_key, scope_key, cutoff, err = parse_analytics_window(
        {"range": "24h", "scope": "personal"}, now=now
    )
    assert err is None
    assert range_key == "24h"
    assert scope_key == "personal"
    assert format_iso_utc(cutoff) == "2026-12-10T12:00:00Z"

    _, _, _, bad_range_err = parse_analytics_window({"range": "99d"}, now=now)
    assert bad_range_err is not None

    _, _, _, bad_scope_err = parse_analytics_window({"scope": "global"}, now=now)
    assert bad_scope_err is not None


def test_user_and_api_key_info_fallbacks():
    assert user_info_for({}, "alice@example.com") == {
        "email": "alice@example.com",
        "display_name": "alice@example.com",
    }
    assert user_info_for({}, "ext-user-42") == {
        "email": "",
        "display_name": "ext-user-42",
    }
    assert api_key_info_for({}, "gw_key_123") == {
        "key_name": "gw_key_123",
        "key_prefix": "",
    }


def test_resolve_api_keys_scopes_to_organization():
    from agentcc.services.attribution_enrichment import resolve_api_keys

    mock_qs = MagicMock()
    mock_qs.values.return_value = [
        {
            "gateway_key_id": "gw_1",
            "id": "00000000-0000-0000-0000-000000000001",
            "name": "Prod Key",
            "key_prefix": "fa_live_",
        }
    ]
    with patch(
        "agentcc.services.attribution_enrichment.AgentccAPIKey.no_workspace_objects.filter",
        return_value=mock_qs,
    ) as mock_filter:
        result = resolve_api_keys("org-1", ["gw_1"])
        mock_filter.assert_called_once_with(
            organization_id="org-1", gateway_key_id__in={"gw_1"}
        )
        assert result["gw_1"] == {"key_name": "Prod Key", "key_prefix": "fa_live_"}


def test_rest_oauth_and_unconfigured_client_readiness_honesty():
    rest_oauth = {
        "id": "jira-rest-oauth",
        "kind": "rest",
        "tier": "verified",
        "auth": {"kind": "oauth2"},
    }
    rest_oauth_built = {
        "id": "custom-rest-oauth",
        "kind": "rest",
        "tier": "verified",
        "auth": {"kind": "oauth2"},
        "oauth_flow_built": True,
    }
    own_app_oauth = {
        "id": "hubspot-oauth",
        "tier": "verified",
        "auth": {"kind": "oauth2"},
        "own_app": {"required": True},
    }
    missing_platform_client = {
        "id": "slack-preregistered",
        "tier": "verified",
        "auth": {"kind": "oauth2", "platform_client_configured": False},
    }
    ready_oauth = {
        "id": "linear-mcp-oauth",
        "kind": "vendor_mcp",
        "tier": "verified",
        "auth": {"kind": "mcp_oauth"},
    }
    api_key_prov = {
        "id": "jira-api-key",
        "tier": "listed",
        "auth": {"kind": "api_key"},
    }
    managed_prov = {
        "id": "jira-managed",
        "tier": "listed",
        "auth": {"kind": "managed"},
    }

    assert is_rest_oauth_unsupported(rest_oauth) is True
    assert classify_oauth_readiness(rest_oauth) == "oauth_not_built"
    assert is_oauth_first_provider(rest_oauth) is False

    assert is_rest_oauth_unsupported(rest_oauth_built) is False
    assert classify_oauth_readiness(rest_oauth_built) == "ready"
    assert is_oauth_first_provider(rest_oauth_built) is True

    assert classify_oauth_readiness(own_app_oauth) == "own_app_required"
    assert classify_oauth_readiness(missing_platform_client) == "own_app_required"
    assert is_oauth_first_provider(own_app_oauth) is False

    assert classify_oauth_readiness(ready_oauth) == "ready"
    assert is_oauth_first_provider(ready_oauth) is True
    assert classify_oauth_readiness(api_key_prov) == "not_oauth"

    # Unbuilt REST OAuth must NEVER sort ahead of working managed/API-key providers
    ranked = rank_providers_oauth_first(
        [rest_oauth, api_key_prov, own_app_oauth, managed_prov, ready_oauth]
    )
    assert [p["id"] for p in ranked] == [
        "linear-mcp-oauth",
        "jira-managed",
        "hubspot-oauth",
        "jira-api-key",
        "jira-rest-oauth",
    ]


def test_filter_and_summarize_honest_oauth_readiness_counts():
    rest_only_app = filter_app_providers(
        {
            "id": "reddit",
            "name": "Reddit",
            "providers": [
                {
                    "id": "reddit-rest-oauth",
                    "kind": "rest",
                    "tier": "verified",
                    "auth": {"kind": "oauth2"},
                }
            ],
        }
    )
    assert rest_only_app["status"] == "coming_soon"
    assert rest_only_app["default_provider"] is None
    assert rest_only_app["unavailable_reason"] == OAUTH_NOT_BUILT_REASON
    assert rest_only_app["oauth_readiness"] == "oauth_not_built"

    fallback_app = filter_app_providers(
        {
            "id": "shopify",
            "name": "Shopify",
            "providers": [
                {
                    "id": "shopify-rest-oauth",
                    "kind": "rest",
                    "tier": "verified",
                    "auth": {"kind": "oauth2"},
                },
                {
                    "id": "shopify-key",
                    "kind": "rest",
                    "tier": "listed",
                    "auth": {"kind": "api_key"},
                },
            ],
        }
    )
    assert fallback_app.get("status") != "coming_soon"
    assert fallback_app["default_provider"] == "shopify-key"
    assert fallback_app["auth_mode"] == "api_key"

    own_app = filter_app_providers(
        {
            "id": "zendesk",
            "name": "Zendesk",
            "providers": [
                {
                    "id": "zendesk-oauth",
                    "tier": "verified",
                    "auth": {"kind": "oauth2"},
                    "state": "registration_required",
                }
            ],
        }
    )
    assert own_app["oauth_readiness"] == "own_app_required"

    ready_app = filter_app_providers(
        {
            "id": "notion",
            "name": "Notion",
            "providers": [
                {
                    "id": "notion-mcp",
                    "kind": "vendor_mcp",
                    "tier": "verified",
                    "auth": {"kind": "mcp_oauth"},
                }
            ],
        }
    )

    counts = summarize_catalog_counts([rest_only_app, fallback_app, own_app, ready_app])
    assert counts["total"] == 4
    assert counts["connectable"] == 3
    assert counts["coming_soon"] == 1
    assert counts["oauth_ready"] == 1
    assert counts["oauth_own_app_required"] == 1
    assert counts["oauth_not_built"] == 1


def test_attribution_view_uses_sql_aggregates_buckets_p95_and_gateway_filter():
    from types import SimpleNamespace

    from agentcc.views.analytics import AgentccAnalyticsViewSet

    bucket_ts = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    qs = MagicMock()
    qs.filter.return_value = qs
    qs.aggregate.return_value = {
        "total_requests": 200,
        "error_count": 10,
        "total_cost": 4.25,
        "total_tokens": 50_000,
        "avg_latency_ms": 180.5,
        "unique_users": 75,
        "unique_api_keys": 62,
    }

    # Bounded latency sample slice (1..100 ms -> nearest-rank p95 = 96.0)
    latency_slice_qs = MagicMock()
    latency_slice_qs.__getitem__.return_value = list(range(1, 101))
    qs.order_by.return_value.values_list.return_value = latency_slice_qs

    # SQL time-series buckets
    qs.annotate.return_value.values.return_value.annotate.return_value.order_by.return_value = [
        {
            "bucket": bucket_ts,
            "request_count": 200,
            "error_count": 10,
            "total_cost": 4.25,
            "avg_latency_ms": 180.5,
        }
    ]

    # Top-50 user/key grouped rows (distinct counts remain 75 and 62 from SQL!)
    grouped_qs = MagicMock()
    grouped_qs.__getitem__.return_value = [
        {
            "user_id": "u-1",
            "api_key_id": "k-1",
            "request_count": 120,
            "error_count": 4,
            "total_cost": 2.5,
            "total_tokens": 30_000,
            "avg_latency_ms": 150.0,
            "last_seen": bucket_ts,
        }
    ]
    qs.exclude.return_value.values.return_value.annotate.return_value.order_by.return_value = grouped_qs

    view = AgentccAnalyticsViewSet()
    request = SimpleNamespace(
        query_params={
            "range": "24h",
            "scope": "all",
            "gateway_id": "gw-prod-1",
            "account_pool_id": "pool-1",
        },
        user=SimpleNamespace(id="u-1", organization_id="org-1"),
    )

    with (
        patch.object(view, "get_queryset", return_value=qs),
        patch("agentcc.services.attribution_enrichment.resolve_users", return_value={}),
        patch(
            "agentcc.services.attribution_enrichment.resolve_api_keys", return_value={}
        ),
    ):
        resp = view.attribution(request)

    assert resp.status_code == 200
    payload = resp.data["result"]
    assert payload["summary"]["total_requests"] == 200
    assert payload["summary"]["unique_users"] == 75
    assert payload["summary"]["unique_api_keys"] == 62
    assert payload["summary"]["p95_latency_ms"] == 96.0
    assert payload["buckets"] == [
        {
            "timestamp": "2026-12-11T10:00:00Z",
            "request_count": 200,
            "error_count": 10,
            "total_cost": 4.25,
            "avg_latency_ms": 180.5,
        }
    ]
    filter_kwargs = [call.kwargs for call in qs.filter.call_args_list]
    assert {"metadata__account_pool_id": "pool-1"} in filter_kwargs
    assert {"metadata__gateway_id": "gw-prod-1"} in filter_kwargs


def test_unreachable_hosts_match_committed_dead_hosts_and_filter_marks_coming_soon():
    import json
    from pathlib import Path

    from agentcc.services.connector_catalog_filter import (
        UNREACHABLE_CONNECTOR_HOSTS as FILTER_HOSTS,
    )
    from agentcc.services.unreachable_hosts import (
        UNREACHABLE_CONNECTOR_HOSTS as LIST_HOSTS,
    )

    assert FILTER_HOSTS == LIST_HOSTS
    for dead_host in (
        "mcp.yokoy.io",
        "mcp.wolframalpha.com",
        "mcp.dashlane.com",
        "mcp.bugcrowd.com",
        "api.alation.com",
    ):
        assert dead_host in FILTER_HOSTS
    for live_host in ("admin.googleapis.com", "api.github.com"):
        assert live_host not in FILTER_HOSTS

    dead_hosts_file = (
        Path(__file__).resolve().parents[3]
        / "agentcc-gateway"
        / "catalog"
        / "connectors"
        / "dead-hosts.json"
    )
    if dead_hosts_file.is_file():
        recorded = json.loads(dead_hosts_file.read_text(encoding="utf-8"))
        assert set(recorded["hosts"]) <= FILTER_HOSTS

    multi = {
        "id": "multi-app",
        "name": "Multi App",
        "default_provider": "dead-mcp",
        "providers": [
            {"id": "dead-mcp", "url_template": "https://mcp.yokoy.io/mcp"},
            {
                "id": "live-oauth",
                "url_template": "https://api.github.com/v1",
                "credential": {"kind": "oauth2"},
            },
        ],
    }
    pruned = filter_app_providers(multi)
    assert pruned.get("status") != "coming_soon"
    assert pruned["default_provider"] == "live-oauth"
    assert [p["id"] for p in pruned["providers"]] == ["live-oauth"]

    dead_only = {
        "id": "yokoy",
        "name": "Yokoy",
        "default_provider": "vendor-mcp",
        "providers": [{"id": "vendor-mcp", "url_template": "https://mcp.yokoy.io/mcp"}],
    }
    held = filter_app_providers(dead_only)
    assert held["status"] == "coming_soon"
    assert held["default_provider"] is None
    assert held["unavailable_reason"] == ENDPOINT_UNREACHABLE_REASON
