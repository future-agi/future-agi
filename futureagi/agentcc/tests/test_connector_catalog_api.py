"""Tests for /agentcc/connectors/catalog/ and agentcc route registration."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.views.connector_catalog import (
    ConnectorCatalogAppView,
    ConnectorCatalogListView,
)
from tfc.constants.levels import Level


@pytest.mark.unit
def test_agentcc_mcp_registry_connector_catalog_and_account_pools_routes_resolve():
    assert resolve("/agentcc/mcp-registry/").url_name == "agentcc-mcp-registry"
    assert (
        resolve("/agentcc/mcp-registry/42/").url_name == "agentcc-mcp-registry-entry"
    )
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
    with patch("agentcc.views.connector_catalog._connected_app_ids", return_value=set()):
        req = _make_request("/agentcc/connectors/catalog/", org=org)
        resp = ConnectorCatalogListView.as_view()(req)
    assert resp.status_code == 200
    assert resp.data["count"] == 0
    assert resp.data["results"] == []
