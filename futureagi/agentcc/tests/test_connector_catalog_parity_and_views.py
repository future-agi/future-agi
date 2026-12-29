"""Unit and API tests for connector catalog backend parity, k2/oauth helpers, and parity views."""

from __future__ import annotations

import json
from typing import Any, cast
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_membership import Level, OrganizationMembership
from agentcc.services import (
    connector_catalog as catalog,
)
from agentcc.services import (
    connector_catalog_oauth as catalog_oauth,
)
from agentcc.services import (
    connector_k2 as k2,
)
from agentcc.services import (
    connector_tool_listing as tool_listing,
)
from agentcc.services import (
    managed_connector_catalog as managed_catalog,
)
from agentcc.services import (
    managed_tool_pricing,
)
from agentcc.views.connector_catalog import (
    ConnectorConnectionScopeView,
    ConnectorParitySummaryView,
    ConnectorPartValuesView,
    ConnectorToolRouterView,
)


def _make_org_and_admin(suffix: str):
    org = Organization.objects.create(name=f"Catalog Parity Org {suffix}")
    user = User.objects.create(
        email=f"cat-parity-{suffix}@example.com",
        organization=org,
    )
    OrganizationMembership.objects.create(
        organization=org,
        user=user,
        role="owner",
        level=Level.OWNER,
        is_active=True,
    )
    return org, user


def test_parity_urls_resolve():
    assert (
        getattr(resolve("/agentcc/connectors/router/").func, "view_class", None)
        is ConnectorToolRouterView
    )
    assert (
        getattr(resolve("/agentcc/connectors/parity-summary/").func, "view_class", None)
        is ConnectorParitySummaryView
    )
    assert (
        getattr(
            resolve("/agentcc/connectors/apps/github/part-values/").func,
            "view_class",
            None,
        )
        is ConnectorPartValuesView
    )
    assert (
        getattr(
            resolve("/agentcc/connectors/apps/github/connection/").func,
            "view_class",
            None,
        )
        is ConnectorConnectionScopeView
    )


def test_connector_catalog_bundle_and_plan_types():
    catalog.invalidate_catalog_cache()
    bundle = catalog.load_bundle()
    assert isinstance(bundle, catalog.Bundle)
    assert bundle.version
    assert len(bundle.apps) > 10
    # Verify core types across real catalog apps
    entry = next(iter(bundle.apps.values()))
    assert isinstance(entry, catalog.AppEntry)
    plan_with_vars = None
    any_plan = None
    for app_entry in bundle.apps.values():
        for plan in app_entry.plans.values():
            if isinstance(plan, catalog.Plan):
                if any_plan is None:
                    any_plan = plan
                if plan.url_variables and plan_with_vars is None:
                    plan_with_vars = plan
                    break
        if plan_with_vars is not None:
            break
    assert any_plan is not None
    assert isinstance(any_plan.credential, catalog.CredentialPlan)
    if any_plan.tools:
        assert isinstance(any_plan.tools[0], catalog.ToolPolicy)
    if plan_with_vars is not None:
        var = next(iter(plan_with_vars.url_variables.values()))
        assert isinstance(var, catalog.URLVariable)
        sample_vals = {
            name: (v.default or "acme")
            for name, v in plan_with_vars.url_variables.items()
        }
        rendered, resolved_vars = catalog.render_url(
            plan_with_vars.url_template, plan_with_vars.url_variables, sample_vals
        )
        assert isinstance(rendered, str) and rendered.startswith("https://")


def test_connector_k2_and_oauth_parity_helpers():
    assert k2.gateway_admits(
        {
            "auth": {"oauth2": {"clientSources": ["org", "platform"]}},
            "x-gateway": {
                "connectionEnablement": {
                    "schemaVersion": 1,
                    "enabled": True,
                    "operations": ["connect", "list_tools", "invoke"],
                }
            },
        }
    )
    assert not k2.gateway_admits({"auth": {"oauth2": {"clientSources": ["org"]}}})

    arcade_refusal = catalog_oauth.plan_for(
        {"id": "arcade", "name": "Arcade"},
        {"id": "arcade-rest", "auth": {"partner": {"platform": "arcade"}}},
    )
    assert isinstance(arcade_refusal, catalog.Unavailable)
    assert arcade_refusal.code == "connector_arcade_catalogue_unavailable"

    assert (
        managed_catalog.managed_provider_slot("Brave_Search")
        == "managed_vendor:brave_search"
    )
    assert isinstance(managed_catalog.active_managed_vault_slots(), set)
    assert managed_catalog.is_platform_oauth_client_configured("github", None) is False
    assert (
        managed_tool_pricing.get_managed_pricing_summary("nonexistent-app-xyz") is None
    )


def test_connector_tool_listing_strict_classes():
    listed = tool_listing.ListedTool(
        name="list_issues",
        title="List Issues",
        description="Read issues",
        read_only_hint=True,
        destructive_hint=None,
        idempotent_hint=True,
        open_world_hint=False,
        revision="a" * 64,
    )
    assert listed.valid_name is True
    assert listed.read_only is True
    assert listed.destructive is False
    assert listed.idempotent is True
    assert listed.open_world is False

    raw_probe = {
        "ok": True,
        "tool_count": 1,
        "tools_hash": "b" * 64,
        "tools": [
            {
                "name": "list_issues",
                "title": "List Issues",
                "description": "Read issues",
                "read_only_hint": True,
                "destructive_hint": False,
                "idempotent_hint": True,
                "open_world_hint": False,
                "revision": "a" * 64,
            }
        ],
    }
    with patch(
        "agentcc.services.connector_tool_listing.mcp_probe.probe",
        return_value=raw_probe,
    ):
        result = tool_listing.list_tools_strict(
            "org-1", url="https://mcp.example.com", transport="streamable", auth={}
        )
    assert isinstance(result, tool_listing.Listing)
    assert len(result.tools) == 1
    assert result.tools[0].name == "list_issues"
    assert result.tools_hash == "b" * 64


@pytest.mark.django_db
def test_connector_router_and_parity_summary_views():
    org, user = _make_org_and_admin("router")
    rf = APIRequestFactory()

    req = rf.get("/agentcc/connectors/parity-summary/")
    force_authenticate(req, user=user)
    cast(Any, req).organization = org
    res = ConnectorParitySummaryView.as_view()(req)
    assert res.status_code == 200
    assert res.data["status"] is True
    assert isinstance(res.data["result"], dict)

    req_bad = rf.get("/agentcc/connectors/router/")
    force_authenticate(req_bad, user=user)
    cast(Any, req_bad).organization = org
    res_bad = ConnectorToolRouterView.as_view()(req_bad)
    assert res_bad.status_code == 400

    req_q = rf.get("/agentcc/connectors/router/?q=send+email&top_k=3")
    force_authenticate(req_q, user=user)
    cast(Any, req_q).organization = org
    res_q = ConnectorToolRouterView.as_view()(req_q)
    assert res_q.status_code == 200
    assert res_q.data["status"] is True


@pytest.mark.django_db
def test_connector_part_values_and_connection_scope_views():
    org, user = _make_org_and_admin("writes")
    rf = APIRequestFactory()

    expected_part_result = {
        "app": "jira",
        "provider": "futureagi-rest",
        "catalog_ref": "jira/futureagi-rest@1.0.0",
        "server_id": "jira",
        "part_values": {"site": "acme.atlassian.net"},
        "credential_detached": False,
        "version": 2,
        "gateway_synced": True,
    }
    with patch(
        "agentcc.views.connector_catalog._catalog_service.edit_part_values",
        return_value=expected_part_result,
    ) as mock_edit:
        req = rf.put(
            "/agentcc/connectors/apps/jira/part-values/",
            data=json.dumps({"part_values": {"site": "acme.atlassian.net"}}),
            content_type="application/json",
        )
        force_authenticate(req, user=user)
        cast(Any, req).organization = org
        res = ConnectorPartValuesView.as_view()(req, app_id="jira")
    assert res.status_code == 200
    assert res.data["result"]["part_values"] == {"site": "acme.atlassian.net"}
    mock_edit.assert_called_once()

    expected_scope_result = {
        "app": "jira",
        "server_id": "jira",
        "connection_scope": "workspace",
        "credential_mode": "shared",
        "version": 3,
        "gateway_synced": True,
    }
    with patch(
        "agentcc.views.connector_catalog._catalog_service.update_connection_scope",
        return_value=expected_scope_result,
    ) as mock_scope:
        req2 = rf.patch(
            "/agentcc/connectors/apps/jira/connection/",
            data=json.dumps({"connection_scope": "workspace"}),
            content_type="application/json",
        )
        force_authenticate(req2, user=user)
        cast(Any, req2).organization = org
        res2 = ConnectorConnectionScopeView.as_view()(req2, app_id="jira")
    assert res2.status_code == 200
    assert res2.data["result"]["connection_scope"] == "workspace"
    mock_scope.assert_called_once()
