"""Unit tests for connector marketplace deduplication, alias resolution, and REST spec guards."""

from __future__ import annotations

from agentcc.services.connector_catalog_filter import (
    is_sunset_app,
    is_unvalidated_rest_provider,
    resolve_app_alias,
    search_and_paginate_catalog,
    summarize_catalog_counts,
)


def test_resolve_app_alias_follows_sunset_replaced_by():
    apps = {
        "grafana": {
            "id": "grafana",
            "name": "Grafana",
            "lifecycle": {"status": "active"},
        },
        "grafana-mcp": {
            "id": "grafana-mcp",
            "name": "Grafana Cloud MCP",
            "lifecycle": {"status": "sunset", "replacedBy": "grafana"},
        },
    }
    resolved, chain = resolve_app_alias("grafana-mcp", apps)
    assert resolved is not None
    assert resolved["id"] == "grafana"
    assert chain == ["grafana-mcp"]

    direct, direct_chain = resolve_app_alias("grafana", apps)
    assert direct is not None
    assert direct["id"] == "grafana"
    assert direct_chain == []


def test_resolve_app_alias_handles_cycles():
    apps = {
        "a": {"id": "a", "lifecycle": {"status": "sunset", "replacedBy": "b"}},
        "b": {"id": "b", "lifecycle": {"status": "sunset", "replacedBy": "a"}},
    }
    resolved, chain = resolve_app_alias("a", apps)
    assert resolved is not None
    assert resolved["id"] == "a"
    assert chain == ["a", "b"]


def test_search_and_summary_hide_sunset_twins_and_report_separate_counts():
    apps = [
        {
            "id": "grafana",
            "name": "Grafana",
            "category": "developer",
            "status": "available",
            "vendor": {"name": "Grafana Labs"},
            "lifecycle": {"status": "active"},
            "providers": [
                {"id": "cloud-mcp", "kind": "vendor_mcp", "auth": {"kind": "oauth2"}},
                {"id": "vendor-mcp", "kind": "vendor_mcp", "auth": {"kind": "api_key"}},
            ],
        },
        {
            "id": "grafana-mcp",
            "name": "Grafana Cloud MCP",
            "category": "developer",
            "status": "available",
            "vendor": {"name": "Grafana Labs"},
            "lifecycle": {"status": "sunset", "replacedBy": "grafana"},
            "providers": [
                {"id": "vendor-mcp", "kind": "vendor_mcp", "auth": {"kind": "api_key"}},
            ],
        },
        {
            "id": "axiom",
            "name": "Axiom",
            "category": "developer",
            "status": "available",
            "vendor": {"name": "Axiom"},
            "lifecycle": {"status": "active"},
            "providers": [
                {"id": "api-key", "kind": "vendor_mcp", "auth": {"kind": "api_key"}},
            ],
        },
    ]
    assert is_sunset_app(apps[1]) is True
    assert is_sunset_app(apps[0]) is False

    page = search_and_paginate_catalog(apps, query="grafana")
    assert page["count"] == 1
    assert [a["id"] for a in page["results"]] == ["grafana"]

    summary = summarize_catalog_counts(apps)
    assert summary["product_count"] == 2
    assert summary["provider_count"] == 3
    assert summary["vendor_count"] == 2


def test_unvalidated_rest_provider_rejects_docs_root_and_doubled_words():
    template_provider = {
        "id": "futureagi-rest",
        "kind": "rest",
        "quality": {"tier": "listed"},
        "upstream": {
            "spec": {"url": "https://developers.abacum.io/", "format": "openapi-3"}
        },
        "tools": [
            {"name": "list_abacum_datasets", "title": "List Abacum abacum datasets"},
        ],
    }
    assert is_unvalidated_rest_provider(template_provider) is True

    html_docs_provider = {
        "id": "futureagi-rest",
        "kind": "rest",
        "quality": {"tier": "listed"},
        "upstream": {
            "spec": {
                "url": "https://docs.vendor.io/api/index.html",
                "format": "openapi-3",
            }
        },
        "tools": [{"name": "list_items", "title": "List items"}],
    }
    assert is_unvalidated_rest_provider(html_docs_provider) is True

    verified_provider = {
        "id": "futureagi-rest",
        "kind": "rest",
        "quality": {"tier": "verified"},
        "upstream": {
            "spec": {"url": "https://api.vendor.io/openapi.json", "format": "openapi-3"}
        },
        "tools": [{"name": "list_items", "title": "List items"}],
    }
    assert is_unvalidated_rest_provider(verified_provider) is False

    mcp_provider = {
        "id": "vendor-mcp",
        "kind": "vendor_mcp",
        "quality": {"tier": "listed"},
    }
    assert is_unvalidated_rest_provider(mcp_provider) is False
