"""Tests for manifest-driven upstream auth placement on ``managed_vendor`` providers."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agentcc.services import connector_catalog, managed_connector_catalog


def test_managed_provider_auth_placement_header_query_prefix_and_rest_guard() -> None:
    # 1. vendor_mcp with custom header (ref: x-ref-api-key, no Bearer prefix)
    assert managed_connector_catalog.managed_provider_auth_placement(
        {
            "id": "managed",
            "kind": "vendor_mcp",
            "auth": {
                "kind": "managed_vendor",
                "credentialParts": [
                    {"in": "header", "name": "x-ref-api-key", "secret": True}
                ],
            },
        }
    ) == {"in": "header", "name": "x-ref-api-key", "prefix": ""}

    # 2. vendor_mcp with custom Authorization prefix (mixpanel: Bearer Basic )
    assert managed_connector_catalog.managed_provider_auth_placement(
        {
            "id": "managed",
            "kind": "vendor_mcp",
            "auth": {
                "kind": "managed_vendor",
                "credentialParts": [
                    {
                        "in": "header",
                        "name": "Authorization",
                        "prefix": "Bearer Basic ",
                        "secret": True,
                    }
                ],
            },
        }
    ) == {"in": "header", "name": "Authorization", "prefix": "Bearer Basic "}

    # 3. vendor_mcp with query parameter (browserbase: browserbaseApiKey)
    assert managed_connector_catalog.managed_provider_auth_placement(
        {
            "id": "managed",
            "kind": "vendor_mcp",
            "auth": {
                "kind": "managed_vendor",
                "credentialParts": [
                    {"in": "query", "name": "browserbaseApiKey", "secret": True}
                ],
            },
        }
    ) == {"in": "query", "name": "browserbaseApiKey"}

    # 4. vendor_mcp with no credentialParts defaults to None (Authorization: Bearer)
    assert (
        managed_connector_catalog.managed_provider_auth_placement(
            {
                "id": "managed",
                "kind": "vendor_mcp",
                "auth": {"kind": "managed_vendor"},
            }
        )
        is None
    )

    # 5. REST managed provider ALWAYS returns None (restmcp requires Bearer for
    #    managedBearerFallback and managed tool allowlist enforcement).
    assert (
        managed_connector_catalog.managed_provider_auth_placement(
            {
                "id": "managed",
                "kind": "rest",
                "auth": {
                    "kind": "managed_vendor",
                    "credentialParts": [
                        {"in": "header", "name": "xi-api-key", "secret": True}
                    ],
                },
            }
        )
        is None
    )


def test_credential_plan_managed_listing_auth_preserves_card_contract() -> None:
    # ref/managed: custom header x-ref-api-key
    ref_plan = connector_catalog._credential_plan(
        {
            "kind": "managed_vendor",
            "managedBy": "futureagi",
            "billingModel": "managed_mcp_credits",
            "requiresUserKey": False,
            "credentialParts": [
                {"in": "header", "name": "x-ref-api-key", "secret": True}
            ],
        },
        rest=False,
    )
    assert isinstance(ref_plan, connector_catalog.CredentialPlan)
    # Public card contract stays untouched.
    card = ref_plan.card()
    assert card["mode"] == "none"
    assert card["kind"] == "managed_vendor"
    assert card["header_name"] == ""
    assert card["in"] == ""
    assert card["name"] == ""
    assert card["managed_by_platform"] is True
    assert card["requires_user_key"] is False
    # Probe secret + listing_auth uses x-ref-api-key header (NOT Bearer).
    ref_secret = ref_plan.managed_secret("ref-test-key-123")
    assert ref_plan.listing_auth(ref_secret) == {
        "type": "api_key",
        "header": "x-ref-api-key",
        "value": "ref-test-key-123",
    }

    # browserbase/managed: query parameter browserbaseApiKey
    bb_plan = connector_catalog._credential_plan(
        {
            "kind": "managed_vendor",
            "credentialParts": [
                {"in": "query", "name": "browserbaseApiKey", "secret": True}
            ],
        },
        rest=False,
    )
    assert isinstance(bb_plan, connector_catalog.CredentialPlan)
    bb_secret = bb_plan.managed_secret("bb-test-key-456")
    assert bb_plan.listing_auth(bb_secret) == {
        "type": "api_key",
        "in": "query",
        "name": "browserbaseApiKey",
        "value": "bb-test-key-456",
    }

    # mixpanel/managed: custom Authorization prefix preserved with trailing space
    mp_plan = connector_catalog._credential_plan(
        {
            "kind": "managed_vendor",
            "credentialParts": [
                {
                    "in": "header",
                    "name": "Authorization",
                    "prefix": "Bearer Basic ",
                    "secret": True,
                }
            ],
        },
        rest=False,
    )
    assert isinstance(mp_plan, connector_catalog.CredentialPlan)
    mp_secret = mp_plan.managed_secret("b64userpass")
    assert mp_plan.listing_auth(mp_secret) == {
        "type": "api_key",
        "header": "Authorization",
        "value": "Bearer Basic b64userpass",
    }

    # REST managed provider ALWAYS sends Bearer to restmcp even if credentialParts exist
    rest_plan = connector_catalog._credential_plan(
        {
            "kind": "managed_vendor",
            "credentialParts": [{"in": "header", "name": "xi-api-key", "secret": True}],
        },
        rest=True,
    )
    assert isinstance(rest_plan, connector_catalog.CredentialPlan)
    rest_secret = rest_plan.managed_secret("xi-test-key-789")
    assert rest_plan.listing_auth(rest_secret) == {
        "type": "bearer",
        "header": "Authorization",
        "value": "xi-test-key-789",
    }


def test_resolve_gateway_managed_credential_emits_auth_placement() -> None:
    bundle = {
        "apps": [
            {
                "id": "ref",
                "providers": [
                    {
                        "id": "managed",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://api.ref.tools/mcp",
                        },
                        "auth": {
                            "kind": "managed_vendor",
                            "credentialParts": [
                                {
                                    "in": "header",
                                    "name": "x-ref-api-key",
                                    "secret": True,
                                }
                            ],
                        },
                        "lifecycle": {"status": "active"},
                    }
                ],
            },
            {
                "id": "tavily",
                "providers": [
                    {
                        "id": "managed",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://mcp.tavily.com/mcp/",
                        },
                        "auth": {"kind": "managed_vendor"},
                        "lifecycle": {"status": "active"},
                    }
                ],
            },
        ]
    }
    fake_cfg = SimpleNamespace(
        id="cfg-1",
        organization_id="org-1",
        mcp={
            "servers": {
                "ref": {
                    "enabled": True,
                    "managed_by_platform": True,
                    "billing_mode": "managed",
                    "catalog_ref": "ref/managed@1.0.0",
                    "url": "https://api.ref.tools/mcp",
                },
                "tavily": {
                    "enabled": True,
                    "managed_by_platform": True,
                    "billing_mode": "managed",
                    "catalog_ref": "tavily/managed@1.0.0",
                    "url": "https://mcp.tavily.com/mcp/",
                },
            }
        },
    )

    class _FakeQuery:
        def only(self, *_args):
            return self

        def first(self):
            return fake_cfg

    with (
        patch(
            "agentcc.views.connector_catalog._load_catalog_bundle",
            return_value=bundle,
        ),
        patch(
            "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=_FakeQuery(),
        ),
        patch.object(
            managed_connector_catalog,
            "resolve_platform_vendor_key",
            return_value=("test-vendor-key-secret", "env"),
        ),
    ):
        ref_payload, ref_status = (
            managed_connector_catalog.resolve_gateway_managed_credential(
                {
                    "vendor": "futureagi_managed",
                    "org_id": "org-1",
                    "server_id": "ref",
                    "app_id": "ref",
                    "server_url": "https://api.ref.tools/mcp",
                }
            )
        )
        assert ref_status == 200
        assert ref_payload["auth_placement"] == {
            "in": "header",
            "name": "x-ref-api-key",
            "prefix": "",
        }

        tavily_payload, tavily_status = (
            managed_connector_catalog.resolve_gateway_managed_credential(
                {
                    "vendor": "futureagi_managed",
                    "org_id": "org-1",
                    "server_id": "tavily",
                    "app_id": "tavily",
                    "server_url": "https://mcp.tavily.com/mcp/",
                }
            )
        )
        assert tavily_status == 200
        assert "auth_placement" not in tavily_payload


def test_shipped_catalog_bundle_declares_managed_vendor_placements() -> None:
    catalog_path = (
        Path(__file__).resolve().parents[1] / "connector_catalog" / "catalog.json.gz"
    )
    with gzip.open(catalog_path, "rt", encoding="utf-8") as fh:
        bundle = json.load(fh)
    managed_by_app = {
        p["app"]: p
        for p in bundle.get("providers", [])
        if p.get("id") == "managed"
        and (p.get("auth") or {}).get("kind") == "managed_vendor"
    }

    assert managed_connector_catalog.managed_provider_auth_placement(
        managed_by_app["ref"]
    ) == {"in": "header", "name": "x-ref-api-key", "prefix": ""}
    assert managed_connector_catalog.managed_provider_auth_placement(
        managed_by_app["exa"]
    ) == {"in": "header", "name": "x-api-key", "prefix": ""}
    assert managed_connector_catalog.managed_provider_auth_placement(
        managed_by_app["browserbase"]
    ) == {"in": "query", "name": "browserbaseApiKey"}
    # REST managed providers and default-Bearer vendor MCPs omit custom placement.
    for app_id in (
        "cohere",
        "elevenlabs",
        "google-gemini",
        "google-maps",
        "graphhopper",
        "tavily",
        "valyu",
    ):
        assert (
            managed_connector_catalog.managed_provider_auth_placement(
                managed_by_app[app_id]
            )
            is None
        ), f"unexpected custom placement for {app_id}"
