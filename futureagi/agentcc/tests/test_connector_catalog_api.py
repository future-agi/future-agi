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
            "agentcc.views.connector_catalog.AgentccOrgConfig.objects.filter",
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
def test_org_catalog_servers_by_app_with_stubbed_live_status():
    """OME-1894: healthy, unhealthy and missing servers in the gateway status.

    A failed status call degrades to "unchecked" (reachable None, nothing
    discovered), which the Marketplace shows as not confirmed.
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
                for sid in ("healthy-docs", "unhealthy-docs", "missing-docs")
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
                ]
            }

    class _FailingClient:
        def mcp_status(self, org_id=None):
            raise RuntimeError("gateway down")

    def cards(client):
        with (
            patch(
                "agentcc.views.connector_catalog.AgentccOrgConfig.objects.filter",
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
    # Absent from the gateway's status: saved, but nothing proves it works.
    missing = live["missing-docs"]
    assert missing["reachable"] is None
    assert missing["healthy"] is None
    assert missing["discovered"] is False
    assert missing["tool_count"] == 0
    assert missing["status"] == "configured"

    # The status call fails: every server is unchecked, none discovered.
    failed = cards(_FailingClient())
    for sid in ("healthy-docs", "unhealthy-docs", "missing-docs"):
        card = failed[sid]
        assert card["connected"] is True
        assert card["reachable"] is None
        assert card["healthy"] is None
        assert card["discovered"] is False
        assert card["tool_count"] == 0
        assert card["status"] == "configured"
