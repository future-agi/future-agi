"""Unit tests for Virtual MCP bundle persistence and policy enforcement (OME-1466)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.urls import resolve

from agentcc.serializers.org_config import (
    CONNECTOR_SERVER_NOT_OWN_VIRTUAL_SERVER,
    ConnectorConfigRefused,
    connector_virtual_bundle,
    refuse_connector_changes,
)
from agentcc.services import connector_catalog as catalog
from agentcc.views.connector_catalog import (
    ConnectorVirtualBundleRequestSerializer,
    ConnectorVirtualBundleResultSerializer,
    ConnectorVirtualBundleView,
)


def _sample_mcp():
    return {
        "enabled": True,
        "servers": {
            "shopify": {
                "url": "https://runtime.test/shopify/mcp",
                "catalog_ref": "shopify/futureagi-rest@1.1.1",
                "credential": {"mode": "shared"},
            },
            "okta": {
                "url": "https://runtime.test/okta/mcp",
                "catalog_ref": "okta/futureagi-rest@2.0.0",
                "credential": {"mode": "shared"},
            },
        },
        "virtual_servers": {
            "shopify": {
                "id": "vs-shopify",
                "members": ["shopify"],
                "tools": {"exclude": ["shopify_graphql_mutation"]},
                "approval": {"require": "listed", "tools": ["shopify_graphql_mutation"]},
                "access": {"rules": [{"match": {}, "deny": ["delete_store"]}]},
            },
            "okta": {
                "id": "vs-okta",
                "members": ["okta"],
                "approval": {"require": "listed", "tools": ["suspend_user"]},
            },
        },
    }


def test_virtual_bundle_route_resolves():
    match = resolve("/connectors/virtual-bundles/", urlconf="agentcc.urls_connector_catalog")
    assert match.func.view_class is ConnectorVirtualBundleView


def test_save_virtual_bundle_persists_members_policy_and_preserves_member_guards():
    fake_org = SimpleNamespace(pk="00000000-0000-0000-0000-000000000001")
    fake_user = SimpleNamespace(pk="00000000-0000-0000-0000-000000000002")
    initial_mcp = _sample_mcp()
    captured = SimpleNamespace(mcp=initial_mcp, version=12)

    def fake_write(org, updater, *, description, user):
        before = captured.mcp
        updater(captured)
        # Verify refuse_connector_changes accepts our bundle inside connector_virtual_bundle()
        refuse_connector_changes(captured.mcp, before)
        captured.mcp["virtual_servers"]["sec-ops"].setdefault("id", "vs-sec-ops")
        return captured, []

    with (
        patch.object(catalog, "mcp_turn_on", return_value=False),
        patch.object(catalog, "write_config_version_with", side_effect=fake_write),
    ):
        result = catalog.save_virtual_bundle(
            fake_org,
            slug="sec-ops",
            title="Security Ops Bundle",
            connectors=["shopify", "okta"],
            mode="router",
            require_approval_for_write=True,
            actor=fake_user,
        )

    assert result["slug"] == "sec-ops"
    assert result["virtual_server_id"] == "vs-sec-ops"
    assert result["endpoint_path"] == "/mcp/v/sec-ops"
    assert result["members"] == ["shopify", "okta"]
    assert result["mode"] == "search"
    assert result["require_approval_for_write"] is True
    assert result["approval"]["require"] == "write"
    assert result["approval"]["validity"] == "once"
    assert "okta__suspend_user" in result["approval"]["tools"]
    assert "shopify__shopify_graphql_mutation" in result["approval"]["tools"]

    saved_vs = captured.mcp["virtual_servers"]["sec-ops"]
    assert saved_vs["tools"]["exclude"] == ["shopify__shopify_graphql_mutation"]
    assert saved_vs["access"]["rules"] == [
        {"match": {}, "deny": ["shopify__delete_store"]}
    ]

    # Validate the persisted approval.require="write" against the real gateway admin contract.
    from agentcc.contracts.gateway_admin import MCPOrgConfig

    parsed_mcp = MCPOrgConfig.model_validate(captured.mcp)
    assert parsed_mcp.virtual_servers["sec-ops"].approval.require == "write"

    # Round-trip through list_virtual_bundles
    with patch.object(catalog, "_active_mcp", return_value=captured.mcp):
        listed = catalog.list_virtual_bundles(fake_org)
    bundle_row = next((b for b in listed if b["slug"] == "sec-ops"), None)
    assert bundle_row is not None
    assert bundle_row["require_approval_for_write"] is True
    assert bundle_row["members"] == ["shopify", "okta"]

    ser = ConnectorVirtualBundleResultSerializer(data=result)
    assert ser.is_valid(), ser.errors

    # Outside connector_virtual_bundle(), generic writes STILL refuse adding
    # catalog connector servers into another virtual server.
    with pytest.raises(ConnectorConfigRefused) as exc_info:
        refuse_connector_changes(captured.mcp, _sample_mcp())
    assert CONNECTOR_SERVER_NOT_OWN_VIRTUAL_SERVER in exc_info.value.get_codes()


def test_save_virtual_bundle_refuses_unconnected_connectors_and_slug_conflicts():
    fake_org = SimpleNamespace(pk="00000000-0000-0000-0000-000000000001")
    fake_user = SimpleNamespace(pk="00000000-0000-0000-0000-000000000002")

    def fake_write(org, updater, *, description, user):
        cfg = SimpleNamespace(mcp=_sample_mcp(), version=13)
        updater(cfg)
        return cfg, []

    with (
        patch.object(catalog, "mcp_turn_on", return_value=False),
        patch.object(catalog, "write_config_version_with", side_effect=fake_write),
    ):
        with pytest.raises(catalog.ConnectorConflict) as exc_unconn:
            catalog.save_virtual_bundle(
                fake_org,
                slug="ops-bundle",
                connectors=["shopify", "not-connected-app"],
                mode="search",
                require_approval_for_write=True,
                actor=fake_user,
            )
        assert exc_unconn.value.code == catalog.BUNDLE_CONNECTOR_NOT_CONNECTED

        with pytest.raises(catalog.ConnectorConflict) as exc_conflict:
            catalog.save_virtual_bundle(
                fake_org,
                slug="shopify",
                connectors=["shopify", "okta"],
                mode="search",
                require_approval_for_write=True,
                actor=fake_user,
            )
        assert exc_conflict.value.code == catalog.BUNDLE_SLUG_CONFLICT

    # Request serializer validates input cleanly
    req_ser = ConnectorVirtualBundleRequestSerializer(
        data={
            "slug": "ops-bundle",
            "title": "Ops",
            "connectors": ["shopify", "okta"],
            "mode": "search",
            "require_approval_for_write": False,
        }
    )
    assert req_ser.is_valid(), req_ser.errors
