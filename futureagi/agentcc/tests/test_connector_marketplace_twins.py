"""Connector marketplace twins: one card per product, retired twin ids resolve.

Vendor MCP twins (for example grafana-mcp next to grafana, both on
https://mcp.grafana.com/mcp) are sunset with ``lifecycle.replacedBy`` and
their provider moves to the product, so search shows one card with every
auth method, and a connection or link made under the twin id still resolves.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services.connector_catalog_filter import (
    is_sunset_app,
    resolve_app_alias,
    search_and_paginate_catalog,
    summarize_catalog_counts,
)
from agentcc.views.connector_catalog import (
    ConnectorCatalogAppView,
    ConnectorCatalogListView,
)
from tfc.constants.levels import Level

# The seven twins the marketplace listed as two apps each (OME-1473).
CONSOLIDATED_TWINS = {
    "grafana": "grafana-mcp",
    "axiom": "axiom-mcp",
    "clickhouse": "clickhouse-mcp",
    "digitalocean": "digitalocean-mcp",
    "github": "github-remote-mcp",
    "gitlab": "gitlab-remote-mcp",
    "incident-io": "incident-io-mcp",
}

_REPO_BUNDLE = (
    Path(__file__).resolve().parents[1] / "connector_catalog" / "catalog.json.gz"
)


def _grafana_apps() -> list[dict]:
    return [
        {
            "id": "grafana",
            "name": "Grafana Cloud",
            "description": "Dashboards and alerts",
            "vendor": {"name": "Grafana Labs"},
            "lifecycle": {"status": "active"},
            "providers": [
                {
                    "id": "cloud-mcp",
                    "kind": "vendor_mcp",
                    "auth": {"kind": "mcp_oauth"},
                },
                {"id": "vendor-mcp", "kind": "vendor_mcp", "auth": {"kind": "api_key"}},
            ],
        },
        {
            "id": "grafana-mcp",
            "name": "Grafana Cloud MCP",
            "description": "Remote MCP server for Grafana Cloud",
            "vendor": {"name": "Grafana Labs"},
            "lifecycle": {
                "status": "sunset",
                "sunsetAt": "2026-12-12",
                "replacedBy": "grafana",
            },
            "providers": [
                {"id": "vendor-mcp", "kind": "vendor_mcp", "auth": {"kind": "api_key"}},
            ],
        },
        {
            "id": "axiom",
            "name": "Axiom",
            "description": "Logs",
            "vendor": {"name": "Axiom"},
            "lifecycle": {"status": "active"},
            "providers": [
                {"id": "api-key", "kind": "vendor_mcp", "auth": {"kind": "api_key"}},
            ],
        },
    ]


@pytest.mark.unit
def test_resolve_app_alias_follows_replaced_by_and_stops_on_cycles():
    apps = {a["id"]: a for a in _grafana_apps()}
    resolved, chain = resolve_app_alias("grafana-mcp", apps)
    assert resolved is not None and resolved["id"] == "grafana"
    assert chain == ["grafana-mcp"]

    direct, direct_chain = resolve_app_alias("grafana", apps)
    assert direct is not None and direct["id"] == "grafana"
    assert direct_chain == []

    assert resolve_app_alias("nope", apps) == (None, [])

    loop = {
        "a": {"id": "a", "lifecycle": {"status": "sunset", "replacedBy": "b"}},
        "b": {"id": "b", "lifecycle": {"status": "sunset", "replacedBy": "a"}},
    }
    resolved, chain = resolve_app_alias("a", loop)
    assert resolved is not None and resolved["id"] == "a"
    assert chain == ["a", "b"]


@pytest.mark.unit
def test_search_and_counts_skip_sunset_twins():
    apps = _grafana_apps()
    assert is_sunset_app(apps[1]) is True
    assert is_sunset_app(apps[0]) is False

    page = search_and_paginate_catalog(apps, query="grafana")
    assert [a["id"] for a in page["results"]] == ["grafana"]
    assert {p["id"] for p in page["results"][0]["providers"]} == {
        "cloud-mcp",
        "vendor-mcp",
    }

    summary = summarize_catalog_counts(apps)
    assert summary["total"] == 2
    assert summary["product_count"] == 2
    assert summary["provider_count"] == 3
    assert summary["vendor_count"] == 2


def _request(path: str, org):
    request = APIRequestFactory().get(path)
    user = SimpleNamespace(
        is_authenticated=True, get_membership_level=lambda _org: Level.VIEWER
    )
    force_authenticate(request, user=user)
    request.organization = org
    return request


def _write_bundle(tmp_path, monkeypatch):
    apps = _grafana_apps()
    providers = []
    for app in apps:
        for provider in app.pop("providers"):
            providers.append({**provider, "app": app["id"]})
    bundle_file = tmp_path / "catalog.json"
    bundle_file.write_text(
        json.dumps(
            {
                "version": "2026.12.15.0",
                "sha256": "abc",
                "sourceCommit": "def",
                "apps": apps,
                "providers": providers,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))


def _org_config_with_twin_connection():
    """An org whose active MCP config connected Grafana under the twin id."""
    row = SimpleNamespace(
        mcp={
            "servers": {
                "grafana-mcp": {
                    "catalog_ref": {"app": "grafana-mcp", "provider": "vendor-mcp"}
                }
            }
        }
    )
    model = MagicMock()
    rows = model.no_workspace_objects.filter.return_value
    rows.order_by.return_value.first.return_value = row
    return model


@pytest.mark.unit
def test_twin_connection_shows_on_the_product_card(tmp_path, monkeypatch):
    _write_bundle(tmp_path, monkeypatch)
    org = SimpleNamespace(id="org-1")
    with patch(
        "agentcc.views.connector_catalog.AgentccOrgConfig",
        _org_config_with_twin_connection(),
    ):
        resp = ConnectorCatalogListView.as_view()(
            _request("/agentcc/connectors/catalog/?q=grafana", org)
        )
        assert resp.status_code == 200
        assert [a["id"] for a in resp.data["results"]] == ["grafana"]
        assert resp.data["results"][0]["connected"] is True

        resp = ConnectorCatalogListView.as_view()(
            _request("/agentcc/connectors/catalog/?connected=true", org)
        )
        assert [a["id"] for a in resp.data["results"]] == ["grafana"]


@pytest.mark.unit
def test_twin_detail_link_resolves_to_the_product(tmp_path, monkeypatch):
    _write_bundle(tmp_path, monkeypatch)
    org = SimpleNamespace(id="org-1")
    with patch(
        "agentcc.views.connector_catalog.AgentccOrgConfig",
        _org_config_with_twin_connection(),
    ):
        resp = ConnectorCatalogAppView.as_view()(
            _request("/agentcc/connectors/catalog/grafana-mcp/", org),
            app_id="grafana-mcp",
        )
        assert resp.status_code == 200
        result = resp.data["result"]
        assert result["id"] == "grafana"
        assert result["resolved_from"] == "grafana-mcp"
        assert result["connected"] is True

        resp = ConnectorCatalogAppView.as_view()(
            _request("/agentcc/connectors/catalog/grafana/", org), app_id="grafana"
        )
        assert resp.data["result"]["id"] == "grafana"
        assert "resolved_from" not in resp.data["result"]
        assert resp.data["result"]["connected"] is True

        resp = ConnectorCatalogAppView.as_view()(
            _request("/agentcc/connectors/catalog/nope/", org), app_id="nope"
        )
        assert resp.status_code == 404


def _normalized_mcp_urls(providers) -> set[str]:
    urls = set()
    for provider in providers:
        transport = provider.get("transport") or {}
        if provider.get("kind") == "vendor_mcp" and transport.get("kind") == "http":
            urls.add(str(transport.get("url") or "").rstrip("/").lower())
    return urls


@pytest.mark.unit
def test_shipped_catalog_lists_one_card_per_consolidated_product():
    raw = json.loads(gzip.decompress(_REPO_BUNDLE.read_bytes()))
    providers_by_app: dict[str, list[dict]] = {}
    for provider in raw["providers"]:
        providers_by_app.setdefault(provider["app"], []).append(provider)
    apps = [
        {**app, "providers": providers_by_app.get(app["id"], [])} for app in raw["apps"]
    ]
    apps_by_id = {app["id"]: app for app in apps}

    for product, twin in CONSOLIDATED_TWINS.items():
        twin_app = apps_by_id[twin]
        assert is_sunset_app(twin_app), f"{twin} is still an active app"
        resolved, chain = resolve_app_alias(twin, apps_by_id)
        assert resolved is not None and resolved["id"] == product
        assert chain == [twin]
        # The product carries the twin's endpoint and auth method.
        assert _normalized_mcp_urls(twin_app["providers"]) <= _normalized_mcp_urls(
            apps_by_id[product]["providers"]
        )
        twin_auth = {p["auth"]["kind"] for p in twin_app["providers"]}
        product_auth = {p["auth"]["kind"] for p in apps_by_id[product]["providers"]}
        assert twin_auth <= product_auth

        ids = [
            a["id"]
            for a in search_and_paginate_catalog(apps, query=product, limit=200)[
                "results"
            ]
        ]
        assert product in ids
        assert twin not in ids
