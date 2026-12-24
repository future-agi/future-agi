"""Tests for connector connection_scope switching constraints."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.services import connector_catalog as catalog
from agentcc.services.connector_catalog_parts import CatalogParts
from tfc.constants.levels import Level


def _make_org_and_owner(suffix: str) -> tuple[Organization, User]:
    org = Organization.objects.create(name=f"Connector Scope Org {suffix}")
    user = User.objects.create(
        email=f"conn-scope-{suffix}@example.com",
        organization=org,
    )
    OrganizationMembership.objects.create(
        organization=org,
        user=user,
        level=Level.OWNER,
    )
    return org, user


def _stub_entry(
    app_id: str, provider_id: str, modes: tuple[str, ...]
) -> catalog.AppEntry:
    plan = catalog.Plan(
        catalog_ref=f"{app_id}/{provider_id}@1.0.0",
        kind="rest",
        tier="official",
        declared_modes=modes,
        modes=modes,
        transport="streamable_http",
        era="v1",
        url_template="https://mcp.example.invalid/mcp",
        url_variables={},
        credential=catalog.CredentialPlan(
            mode="shared",
            kind="api_key",
            placement="header",
            header_name="Authorization",
        ),
        tools=(),
        default_posture="ask",
        timeout_ms=None,
        forward_headers=(),
        parts=CatalogParts({}),
        card={"id": app_id, "account_modes": list(modes)},
    )
    return catalog.AppEntry(
        card={"id": app_id, "account_modes": list(modes)},
        default_provider=provider_id,
        search_text=app_id,
        plans={provider_id: plan},
    )


@pytest.mark.django_db
def test_api_key_only_connector_cannot_switch_to_personal_scope():
    org, owner = _make_org_and_owner("api-key-personal")
    entry = _stub_entry("mailgun", "mailgun", (catalog.AGENT,))
    bundle = SimpleNamespace(apps={"mailgun": entry})
    active_mcp = {
        "servers": {
            "mailgun": {
                "catalog_ref": "mailgun/mailgun@1.0.0",
                "credential": {"mode": "shared", "kind": "api_key"},
            }
        }
    }

    with (
        patch("agentcc.mcp_release_gates.require_catalog_connect"),
        patch.object(catalog, "load_bundle", return_value=bundle),
        patch.object(catalog.mcp_features, "app_visible", return_value=True),
        patch.object(catalog, "_active_mcp", return_value=active_mcp),
        patch.object(catalog, "write_config_version_with") as write_mock,
    ):
        with pytest.raises(catalog.ConnectorInvalid) as exc_info:
            catalog.update_connection_scope(
                org,
                "mailgun",
                connection_scope="personal",
                actor=owner,
            )

    assert exc_info.value.code == "personal_scope_not_supported"
    write_mock.assert_not_called()


@pytest.mark.django_db
def test_personal_only_connector_cannot_switch_to_workspace_scope():
    org, owner = _make_org_and_owner("user-only-workspace")
    entry = _stub_entry("slack", "slack", ("user",))
    bundle = SimpleNamespace(apps={"slack": entry})
    active_mcp = {
        "servers": {
            "slack": {
                "catalog_ref": "slack/slack@1.0.0",
                "credential": {"mode": "per_user"},
            }
        }
    }

    with (
        patch("agentcc.mcp_release_gates.require_catalog_connect"),
        patch.object(catalog, "load_bundle", return_value=bundle),
        patch.object(catalog.mcp_features, "app_visible", return_value=True),
        patch.object(catalog, "_active_mcp", return_value=active_mcp),
        patch.object(catalog, "write_config_version_with") as write_mock,
    ):
        with pytest.raises(catalog.ConnectorInvalid) as exc_info:
            catalog.update_connection_scope(
                org,
                "slack",
                connection_scope="workspace",
                actor=owner,
            )

    assert exc_info.value.code == "workspace_scope_not_supported"
    write_mock.assert_not_called()
