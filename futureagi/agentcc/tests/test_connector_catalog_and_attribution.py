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
    classify_auth_mode,
    extract_provider_host,
    filter_app_providers,
    has_unreachable_host,
    is_oauth_first_provider,
    is_placeholder_or_demo_host,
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
