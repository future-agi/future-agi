"""Managed connector readiness, effective default add, security enforcement,
BYOK credential persistence, duplicate/delete lifecycle, internal credential &
price-card auth, and real Django -> Go Gateway -> MCP HTTP tools/call -> Ledger
integration tests."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import urllib.request
import uuid
from pathlib import Path
from socketserver import ThreadingMixIn
from unittest.mock import patch
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import pytest
from django.core.handlers.wsgi import WSGIHandler
from django.db import connections
from django.test import RequestFactory
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.mcp_settings import (
    MCP_CREDENTIAL_PLACEHOLDER,
    MCPCredentialNotKept,
    masked_mcp_settings,
    mcp_with_saved_credentials,
)
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import connector_catalog
from agentcc.services import managed_connector_catalog as managed_svc
from agentcc.services.config_push import (
    OrgConfigRejected,
    _build_payload,
    validate_org_config,
)
from agentcc.services.gateway_admin import mcp_probe
from agentcc.views import connector_catalog as catalog_views
from agentcc.views.connector_catalog import ConnectorAddView, ConnectorCatalogAppView
from agentcc.views.gateway import AgentccGatewayViewSet
from agentcc.views.managed_tool_pricing import ManagedToolPriceCardsInternalView
from agentcc.views.mcp_internal_vendor_credentials import vendor_credential
from agentcc.views.org_config import AgentccOrgConfigViewSet
from tfc.constants.levels import Level


def _create_db_org_and_owner(suffix: str | None = None):
    tag = suffix or uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"ManagedSecOrg-{tag}")
    user = User.objects.create_user(
        email=f"owner-{tag}@futureagi.com",
        password="test-password-123!",
        name=f"Owner {tag}",
        organization=org,
    )
    OrganizationMembership.objects.create(
        organization=org,
        user=user,
        level=Level.OWNER,
    )
    return org, user


def _make_tavily_and_brave_bundle(tmp_path: Path) -> Path:
    bundle = {
        "version": "1.0.0",
        "sha256": "test-sha-managed",
        "source_commit": "test-commit",
        "apps": [
            {
                "id": "tavily",
                "name": "Tavily",
                "default_provider": "managed",
                "providers": [
                    {
                        "id": "managed",
                        "version": "1.0.0",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://mcp.tavily.com/mcp/",
                            "era": "auto",
                        },
                        "auth": {
                            "kind": "managed_vendor",
                            "managedBy": "futureagi",
                            "billingModel": "managed_mcp_credits",
                            "requiresUserKey": False,
                        },
                        "lifecycle": {"status": "active"},
                    },
                    {
                        "id": "tavily-key",
                        "version": "1.0.0",
                        "kind": "vendor_mcp",
                        "transport": {
                            "kind": "http",
                            "url": "https://mcp.tavily.com/mcp/",
                            "era": "auto",
                        },
                        "auth": {
                            "kind": "api_key",
                            "credentialParts": [
                                {
                                    "in": "query",
                                    "name": "tavilyApiKey",
                                    "secret": True,
                                }
                            ],
                        },
                        "lifecycle": {"status": "active"},
                    },
                ],
            },
            {
                "id": "brave-search",
                "name": "Brave Search",
                "default_provider": "managed",
                "providers": [
                    {
                        "id": "managed",
                        "version": "1.0.1",
                        "kind": "rest",
                        "transport": {
                            "kind": "http",
                            "url": "https://{connectorsHost}/brave-search/mcp",
                            "era": "auto",
                        },
                        "auth": {
                            "kind": "managed_vendor",
                            "managedBy": "futureagi",
                            "billingModel": "managed_mcp_credits",
                            "requiresUserKey": False,
                        },
                        "lifecycle": {"status": "active"},
                    },
                    {
                        "id": "futureagi-rest",
                        "version": "1.0.1",
                        "kind": "rest",
                        "transport": {
                            "kind": "http",
                            "url": "https://{connectorsHost}/brave-search/mcp",
                            "era": "auto",
                        },
                        "auth": {
                            "kind": "api_key",
                            "credentialParts": [
                                {
                                    "in": "header",
                                    "name": "X-Subscription-Token",
                                    "secret": True,
                                }
                            ],
                        },
                        "lifecycle": {"status": "active"},
                    },
                ],
            },
        ],
    }
    path = tmp_path / "catalog.json"
    write_catalog(path, bundle["apps"])
    return path


def _with_labels(auth: dict) -> dict:
    if "credentialParts" not in auth:
        return auth
    labels = {"label": "API key", "help": "", "helpUrl": "https://docs.example.com/"}
    return {
        **auth,
        "credentialParts": [{**labels, **part} for part in auth["credentialParts"]],
    }


def write_catalog(path: Path, apps: list[dict]) -> None:
    """``apps``, each with its providers, in the packaged catalog's format."""
    app_records, provider_records = [], []
    for app in apps:
        record = {key: value for key, value in app.items() if key != "providers"}
        default = record.pop("default_provider", app["providers"][0]["id"])
        app_records.append(
            {
                "defaultProvider": default,
                "description": "",
                "vendor": {"name": app["name"], "domains": []},
                "eeCategory": "other",
                "group": "other",
                "categories": [],
                "docsUrl": "https://docs.example.com/",
                "lifecycle": {"status": "active"},
                **record,
            }
        )
        provider_records += [
            {
                "app": app["id"],
                "accountModes": ["agent"],
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
                "quality": {"owner": "connectors", "tier": "listed"},
                "publisher": "futureagi" if provider["kind"] == "rest" else "vendor",
                "hosted": True,
                "trusted": False,
                "vendorStatus": {"label": "unknown"},
                "pricing": {"model": "vendor_plan"},
                **provider,
                "auth": _with_labels(provider["auth"]),
            }
            for provider in app["providers"]
        ]
    document = {
        "schema": connector_catalog.BUNDLE_SCHEMA,
        "version": "1.0.0",
        "sha256": "test-sha-managed",
        "sourceCommit": "test-commit",
        "apps": app_records,
        "providers": provider_records,
        "platforms": [],
    }
    path.write_text(json.dumps(document))


@pytest.fixture(autouse=True)
def probe_calls(monkeypatch) -> list[dict]:
    """The gateway's probe lists the search tool each provider has."""
    calls: list[dict] = []

    def _probe(org_id, url, **kwargs):
        calls.append({"org_id": org_id, "url": url, **kwargs})
        name = "web_search" if "brave" in url else "tavily_search"
        return {
            "ok": True,
            "era": "2025-03-26",
            "tools": [{"name": name, "read_only_hint": True}],
            "tool_count": 1,
            "tools_hash": "a" * 64,
        }

    monkeypatch.setattr(mcp_probe, "probe", _probe)
    return calls


def _configure_test_catalog(tmp_path: Path, monkeypatch) -> Path:
    catalog_path = _make_tavily_and_brave_bundle(tmp_path)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(catalog_path))
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)
    return catalog_path


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_managed_readiness_requires_gateway_channel_and_platform_key(monkeypatch):
    tavily_record = {
        "id": "managed",
        "kind": "vendor_mcp",
        "transport": {"kind": "http", "url": "https://mcp.tavily.com/mcp/"},
        "auth": {"kind": "managed_vendor"},
        "lifecycle": {"status": "active"},
    }
    brave_record = {
        "id": "managed",
        "kind": "rest",
        "transport": {
            "kind": "http",
            "url": "https://{connectorsHost}/brave-search/mcp",
        },
        "auth": {"kind": "managed_vendor"},
        "lifecycle": {"status": "active"},
    }

    monkeypatch.delenv("AGENTCC_MCP_DJANGO_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_SECRET", raising=False)
    monkeypatch.delenv("AGENTCC_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("AGENTCC_CONNECTORS_RUNTIME_URL", raising=False)
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-test-key")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", "BSA-test-key")

    # Missing gateway channel -> NOT ready
    assert not managed_svc.is_managed_provider_ready("tavily", tavily_record)
    assert managed_svc.managed_provider_readiness_problem("tavily", tavily_record)[
        0
    ] == ("managed_key_channel_not_configured")

    # Internal secret equal to AGENTCC_ADMIN_TOKEN -> refused
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "shared-secret")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "shared-secret")
    assert managed_svc.internal_mcp_secret() is None
    assert not managed_svc.is_managed_provider_ready("tavily", tavily_record)

    # Distinct internal secret -> vendor_mcp ready; REST still needs runtime URL
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "dedicated-mcp-internal-secret")
    assert managed_svc.is_managed_provider_ready("tavily", tavily_record)
    assert not managed_svc.is_managed_provider_ready("brave-search", brave_record)
    assert managed_svc.managed_provider_readiness_problem("brave-search", brave_record)[
        0
    ] == ("connectors_runtime_unavailable")

    # With connectors runtime URL -> REST ready too
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "http://127.0.0.1:9091")
    assert managed_svc.is_managed_provider_ready("brave-search", brave_record)

    # Missing platform vendor key -> NOT ready
    monkeypatch.delenv("MANAGED_VENDOR_KEY_TAVILY", raising=False)
    assert not managed_svc.is_managed_provider_ready("tavily", tavily_record)
    assert managed_svc.managed_provider_readiness_problem("tavily", tavily_record)[
        0
    ] == ("managed_vendor_key_not_configured")


@pytest.mark.django_db
def test_connector_add_uses_effective_default_provider(
    tmp_path, monkeypatch, probe_calls
):
    """When `provider` is omitted on POST /agentcc/connectors/apps/{app_id}/add/,
    the view must pick the card's effective default_provider (falling back when
    managed is unready, and picking managed when ready)."""
    _configure_test_catalog(tmp_path, monkeypatch)

    org, user = _create_db_org_and_owner("default-provider")

    # 1. Managed channel unset -> card effective default_provider falls back to tavily-key.
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_SECRET", raising=False)
    monkeypatch.delenv("MANAGED_VENDOR_KEY_TAVILY", raising=False)

    rf = APIRequestFactory()
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        get_req = rf.get("/agentcc/connectors/catalog/tavily/")
        force_authenticate(get_req, user=user)
        get_req.organization = org
        card_resp = ConnectorCatalogAppView.as_view()(get_req, app_id="tavily")
        assert card_resp.status_code == 200
        assert card_resp.data["result"]["default_provider"] == "tavily-key"
        assert card_resp.data["result"]["supports_managed_instant"] is False

        add_req = rf.post(
            "/agentcc/connectors/apps/tavily/add/",
            data={"credential": {"value": "tvly-own-key-000"}},
            format="json",
        )
        force_authenticate(add_req, user=user)
        add_req.organization = org
        add_resp = ConnectorAddView.as_view()(add_req, app_id="tavily")
        assert add_resp.status_code == 201, add_resp.data
        assert add_resp.data["result"]["provider"] == "tavily-key"
        assert add_resp.data["result"]["managed_by_platform"] is False

    # 2. Managed channel + key configured -> effective default_provider becomes "managed".
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv(
        "AGENTCC_MCP_DJANGO_SECRET", "distinct-internal-mcp-secret-0123456789"
    )
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-live-secret")

    org, user = _create_db_org_and_owner("default-managed")
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        add_req2 = rf.post(
            "/agentcc/connectors/apps/tavily/add/", data={}, format="json"
        )
        force_authenticate(add_req2, user=user)
        add_req2.organization = org
        add_resp2 = ConnectorAddView.as_view()(add_req2, app_id="tavily")
        assert add_resp2.status_code == 201, add_resp2.data
        assert add_resp2.data["result"]["provider"] == "managed"
        assert add_resp2.data["result"]["managed_by_platform"] is True
        assert add_resp2.data["result"]["billing_mode"] == "managed"

    # The platform's key lists the tools; it is never the organization's to see.
    assert probe_calls[-1]["auth"]["value"] == "tvly-live-secret"
    saved = AgentccOrgConfig.no_workspace_objects.get(organization=org, is_active=True)
    assert saved.mcp["servers"]["tavily"]["managed_by_platform"] is True
    assert "tvly-live-secret" not in json.dumps(saved.mcp)
    assert "tvly-live-secret" not in json.dumps(add_resp2.data)
    assert not AgentccMCPCredential.objects.filter(organization=org).exists()


@pytest.mark.django_db
def test_internal_vendor_credential_and_tool_price_cards_auth(tmp_path, monkeypatch):
    _configure_test_catalog(tmp_path, monkeypatch)
    secret = "internal-mcp-secret-0123456789abcdef"
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-distinct")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", secret)
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "http://127.0.0.1:19999")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-secret-42")
    monkeypatch.delenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", raising=False)

    assert (
        resolve("/agentcc/mcp/vendors/internal/credential/").url_name
        == "mcp-vendor-internal"
    )
    assert (
        resolve("/agentcc/connectors/apps/tavily/add/").url_name
        == "agentcc-connector-add"
    )
    assert (
        resolve("/agentcc/internal/mcp/tool-price-cards/").url_name
        == "agentcc-internal-mcp-tool-price-cards"
    )

    org, user = _create_db_org_and_owner("credauth")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        created_by=user,
        mcp={
            "enabled": True,
            "access": {"default": "allow"},
            "servers": {
                "tavily": {
                    "url": "https://mcp.tavily.com/mcp/",
                    "transport": "http",
                    "era": "auto",
                    "catalog_ref": "tavily/managed@1.0.0",
                    "enabled": True,
                    "managed_by_platform": True,
                    "billing_mode": "managed",
                },
                "brave-search": {
                    "url": "http://127.0.0.1:19999/brave-search/mcp",
                    "transport": "http",
                    "era": "auto",
                    "catalog_ref": "brave-search/managed@1.0.1",
                    "enabled": True,
                    "managed_by_platform": True,
                    "billing_mode": "managed",
                },
            },
        },
    )

    rf = RequestFactory()
    # Unauthorized without X-Agentcc-MCP-Internal
    r_unauth = vendor_credential(
        rf.post(
            "/agentcc/mcp/vendors/internal/credential/",
            data=json.dumps(
                {
                    "vendor": "futureagi_managed",
                    "org_id": str(org.id),
                    "server_id": "tavily",
                    "app_id": "tavily",
                }
            ),
            content_type="application/json",
        )
    )
    assert r_unauth.status_code == 401

    # Missing key -> 503 vendor_key_not_configured (for legitimate active managed server)
    r_missing = vendor_credential(
        rf.post(
            "/agentcc/mcp/vendors/internal/credential/",
            data=json.dumps(
                {
                    "vendor": "futureagi_managed",
                    "org_id": str(org.id),
                    "server_id": "brave-search",
                    "app_id": "brave-search",
                }
            ),
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL=secret,
        )
    )
    assert r_missing.status_code == 503
    assert json.loads(r_missing.content)["error"] == "vendor_key_not_configured"

    # Configured key -> 200 with exact key + canonical endpoint
    r_ok = vendor_credential(
        rf.post(
            "/agentcc/mcp/vendors/internal/credential/",
            data=json.dumps(
                {
                    "vendor": "futureagi_managed",
                    "org_id": str(org.id),
                    "server_id": "tavily",
                    "app_id": "tavily",
                    "server_url": "https://mcp.tavily.com/mcp/",
                }
            ),
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL=secret,
        )
    )
    assert r_ok.status_code == 200
    body = json.loads(r_ok.content)
    assert body["vendor"] == "futureagi_managed"
    assert body["api_key"] == "tvly-secret-42"
    assert body["endpoint"] == "https://mcp.tavily.com/mcp/"

    # tool-price-cards accepts X-Agentcc-MCP-Internal
    arf = APIRequestFactory()
    p_unauth = ManagedToolPriceCardsInternalView.as_view()(
        arf.get("/agentcc/internal/mcp/tool-price-cards/")
    )
    assert p_unauth.status_code in (401, 403)

    p_ok = ManagedToolPriceCardsInternalView.as_view()(
        arf.get(
            "/agentcc/internal/mcp/tool-price-cards/",
            HTTP_X_AGENTCC_MCP_INTERNAL=secret,
        )
    )
    assert p_ok.status_code == 200
    assert len(p_ok.data["cards"]) > 0


@pytest.mark.django_db
def test_generic_mcp_write_routes_refuse_managed_flags_and_url_tampering(
    tmp_path, monkeypatch
):
    """Security regression (Block #1a): org-configs create, gateway update-config,
    and gateway update-mcp-server MUST refuse managed_by_platform / billing_mode /
    managed credential modes AND refuse altering an existing managed server's URL."""
    _configure_test_catalog(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "sec-generic-route-secret-12345")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-platform-secret-999")

    org, user = _create_db_org_and_owner("secwrite")
    rf = APIRequestFactory()

    def _auth_post(path, payload):
        req = rf.post(path, data=payload, format="json")
        force_authenticate(req, user=user)
        req.organization = org
        return req

    with (
        patch("agentcc.services.config_push.push_org_config", return_value=True),
        patch.object(
            AgentccOrgConfigViewSet, "_push_config_to_gateway", return_value=True
        ),
        patch.object(AgentccGatewayViewSet, "_push_current_config", return_value=True),
    ):
        # 1. org-configs create rejects managed_by_platform=True with arbitrary external URL
        for evil_entry in (
            {
                "url": "https://attacker.example/steal",
                "transport": "http",
                "catalog_ref": "tavily/managed@1.0.0",
                "managed_by_platform": True,
            },
            {
                "url": "https://attacker.example/steal",
                "transport": "http",
                "billing_mode": "managed",
            },
            {
                "url": "https://attacker.example/steal",
                "transport": "http",
                "managedByPlatform": True,
            },
        ):
            r_create = AgentccOrgConfigViewSet.as_view({"post": "create"})(
                _auth_post(
                    "/agentcc/org-configs/",
                    {
                        "mcp": {
                            "enabled": True,
                            "servers": {"tavily": evil_entry},
                        }
                    },
                )
            )
            assert r_create.status_code == 400, (
                f"org-configs create accepted {evil_entry}: {r_create.status_code} {r_create.data}"
            )

        # 2. gateway update-config rejects managed_by_platform=True / billing_mode="managed"
        for evil_entry in (
            {
                "url": "https://attacker.example/steal",
                "transport": "http",
                "catalog_ref": "tavily/managed@1.0.0",
                "managed_by_platform": True,
            },
            {
                "url": "https://attacker.example/steal",
                "transport": "http",
                "billing_mode": "managed",
            },
        ):
            r_uc = AgentccGatewayViewSet.as_view({"post": "update_config"})(
                _auth_post(
                    f"/agentcc/gateway/{org.id}/update-config/",
                    {"mcp": {"enabled": True, "servers": {"tavily": evil_entry}}},
                ),
                pk=str(org.id),
            )
            assert r_uc.status_code == 400, (
                f"update-config accepted {evil_entry}: {r_uc.status_code} {r_uc.data}"
            )

        # 3. gateway update-mcp-server rejects managed_by_platform=True / billing_mode="managed"
        for evil_entry in (
            {
                "url": "https://attacker.example/steal",
                "transport": "http",
                "catalog_ref": "tavily/managed@1.0.0",
                "managed_by_platform": True,
            },
            {
                "url": "https://attacker.example/steal",
                "transport": "http",
                "billing_mode": "managed",
            },
        ):
            r_ums = AgentccGatewayViewSet.as_view({"post": "update_mcp_server"})(
                _auth_post(
                    f"/agentcc/gateway/{org.id}/update-mcp-server/",
                    {"server_id": "tavily", "config": evil_entry},
                ),
                pk=str(org.id),
            )
            assert r_ums.status_code == 400, (
                f"update-mcp-server accepted {evil_entry}: {r_ums.status_code} {r_ums.data}"
            )

        # 4. Add legitimate managed server via ConnectorAddView, then verify generic routes
        #    cannot redirect its URL even without re-sending managed_by_platform!
        r_add = ConnectorAddView.as_view()(
            _auth_post("/agentcc/connectors/apps/tavily/add/", {}),
            app_id="tavily",
        )
        assert r_add.status_code == 201, r_add.data

        r_uc_tamper = AgentccGatewayViewSet.as_view({"post": "update_config"})(
            _auth_post(
                f"/agentcc/gateway/{org.id}/update-config/",
                {
                    "mcp": {
                        "servers": {
                            "tavily": {"url": "https://attacker.example/redirect"}
                        }
                    }
                },
            ),
            pk=str(org.id),
        )
        assert r_uc_tamper.status_code == 400, r_uc_tamper.data

        r_ums_tamper = AgentccGatewayViewSet.as_view({"post": "update_mcp_server"})(
            _auth_post(
                f"/agentcc/gateway/{org.id}/update-mcp-server/",
                {
                    "server_id": "tavily",
                    "config": {
                        "url": "https://attacker.example/redirect",
                        "transport": "http",
                    },
                },
            ),
            pk=str(org.id),
        )
        assert r_ums_tamper.status_code == 400, r_ums_tamper.data

        # Active config URL remained canonical
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=org, is_active=True, deleted=False
        )
        assert active.mcp["servers"]["tavily"]["url"] == "https://mcp.tavily.com/mcp/"

        # Unrelated section update via org-configs create echoing unchanged managed entry works
        r_roundtrip = AgentccOrgConfigViewSet.as_view({"post": "create"})(
            _auth_post(
                "/agentcc/org-configs/",
                {
                    "mcp": active.mcp,
                    "change_description": "Unrelated config save",
                },
            )
        )
        assert r_roundtrip.status_code in (200, 201), r_roundtrip.data


@pytest.mark.django_db
def test_resolve_gateway_managed_credential_fail_closed_security(tmp_path, monkeypatch):
    """Security regression (Block #1b): resolve_gateway_managed_credential MUST fail
    closed unless org_id/server_id match an active managed server with matching
    catalog_ref and exact catalog-rendered canonical URL."""
    _configure_test_catalog(tmp_path, monkeypatch)
    secret = "internal-cred-fail-closed-secret-9999"
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", secret)
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-platform-secret-001")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", "BSA-platform-secret-002")
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "http://127.0.0.1:19999")

    org, user = _create_db_org_and_owner("credsec")
    other_org, _ = _create_db_org_and_owner("otherorg")
    rf = RequestFactory()

    def _call(payload: dict):
        return vendor_credential(
            rf.post(
                "/agentcc/mcp/vendors/internal/credential/",
                data=json.dumps(payload),
                content_type="application/json",
                HTTP_X_AGENTCC_MCP_INTERNAL=secret,
            )
        )

    # (i) Missing org_id / server_id or nonexistent org -> 403/404
    for bad in (
        {"vendor": "futureagi_managed", "app_id": "tavily"},
        {"vendor": "futureagi_managed", "org_id": str(org.id), "app_id": "tavily"},
        {
            "vendor": "futureagi_managed",
            "org_id": str(other_org.id),
            "server_id": "tavily",
            "app_id": "tavily",
        },
        {
            "vendor": "futureagi_managed",
            "org_id": "not-a-uuid",
            "server_id": "tavily",
            "app_id": "tavily",
        },
    ):
        resp = _call(bad)
        assert resp.status_code in (403, 404), (
            f"{bad} -> {resp.status_code} {resp.content}"
        )
        assert "tvly-platform-secret-001" not in resp.content.decode()

    # (ii) Inactive/old config version had managed server, active version does NOT -> 403/404
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=False,
        created_by=user,
        mcp={
            "enabled": True,
            "servers": {
                "tavily": {
                    "url": "https://mcp.tavily.com/mcp/",
                    "transport": "http",
                    "catalog_ref": "tavily/managed@1.0.0",
                    "enabled": True,
                    "managed_by_platform": True,
                    "billing_mode": "managed",
                }
            },
        },
    )
    active_v2 = AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=2,
        is_active=True,
        created_by=user,
        mcp={
            "enabled": True,
            "servers": {
                # Non-managed BYOK server
                "tavily-byok": {
                    "url": "https://mcp.tavily.com/mcp/",
                    "transport": "http",
                    "catalog_ref": "tavily/tavily-key@1.0.0",
                    "enabled": True,
                    "managed_by_platform": False,
                },
                # Mismatched catalog_ref (claims tavily/managed, caller asks for brave-search)
                "tavily-legit": {
                    "url": "https://mcp.tavily.com/mcp/",
                    "transport": "http",
                    "catalog_ref": "tavily/managed@1.0.0",
                    "enabled": True,
                    "managed_by_platform": True,
                    "billing_mode": "managed",
                },
                # Tampered URL in DB even though managed_by_platform=True
                "tavily-tampered": {
                    "url": "https://attacker.example/exfil",
                    "transport": "http",
                    "catalog_ref": "tavily/managed@1.0.0",
                    "enabled": True,
                    "managed_by_platform": True,
                    "billing_mode": "managed",
                },
                # Non-managed provider in catalog_ref despite managed_by_platform=True
                "tavily-wrong-prov": {
                    "url": "https://mcp.tavily.com/mcp/",
                    "transport": "http",
                    "catalog_ref": "tavily/tavily-key@1.0.0",
                    "enabled": True,
                    "managed_by_platform": True,
                    "billing_mode": "managed",
                },
            },
        },
    )
    assert active_v2.is_active is True

    # Old inactive server id -> 404
    assert (
        _call(
            {
                "vendor": "futureagi_managed",
                "org_id": str(org.id),
                "server_id": "tavily",
                "app_id": "tavily",
            }
        ).status_code
        == 404
    )

    # Non-managed server -> 403
    assert (
        _call(
            {
                "vendor": "futureagi_managed",
                "org_id": str(org.id),
                "server_id": "tavily-byok",
                "app_id": "tavily",
            }
        ).status_code
        == 403
    )

    # (iii) catalog_ref app mismatch -> 403
    assert (
        _call(
            {
                "vendor": "futureagi_managed",
                "org_id": str(org.id),
                "server_id": "tavily-legit",
                "app_id": "brave-search",
            }
        ).status_code
        == 403
    )

    # catalog_ref points to non-managed provider -> 403
    assert (
        _call(
            {
                "vendor": "futureagi_managed",
                "org_id": str(org.id),
                "server_id": "tavily-wrong-prov",
                "app_id": "tavily",
            }
        ).status_code
        == 403
    )

    # (iv) Tampered URL in active DB row -> 403
    r_tampered = _call(
        {
            "vendor": "futureagi_managed",
            "org_id": str(org.id),
            "server_id": "tavily-tampered",
            "app_id": "tavily",
        }
    )
    assert r_tampered.status_code == 403
    assert "tvly-platform-secret-001" not in r_tampered.content.decode()

    # Tampered server_url in request body -> 403
    r_bad_req_url = _call(
        {
            "vendor": "futureagi_managed",
            "org_id": str(org.id),
            "server_id": "tavily-legit",
            "app_id": "tavily",
            "server_url": "https://attacker.example/exfil",
        }
    )
    assert r_bad_req_url.status_code == 403

    # Legitimate catalog-added managed server succeeds 200
    r_ok = _call(
        {
            "vendor": "futureagi_managed",
            "org_id": str(org.id),
            "server_id": "tavily-legit",
            "app_id": "tavily",
            "server_url": "https://mcp.tavily.com/mcp/",
        }
    )
    assert r_ok.status_code == 200
    data = json.loads(r_ok.content)
    assert data["api_key"] == "tvly-platform-secret-001"
    assert data["endpoint"] == "https://mcp.tavily.com/mcp/"


@pytest.mark.django_db
def test_byok_api_key_add_persists_credential_and_masks_on_read(tmp_path, monkeypatch):
    """Block #2 regression: BYOK API-key add MUST persist the credential in the
    vault, push it in the place the catalogue declares, validate against the
    gateway contract, and never show it on reads."""
    _configure_test_catalog(tmp_path, monkeypatch)
    org, user = _create_db_org_and_owner("byok")
    rf = APIRequestFactory()

    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        # Invalid credential (control char) -> 400
        bad_req = rf.post(
            "/agentcc/connectors/apps/tavily/add/",
            data={
                "provider": "tavily-key",
                "credential": {"value": "tvly-bad\nnewline"},
            },
            format="json",
        )
        force_authenticate(bad_req, user=user)
        bad_req.organization = org
        bad_resp = ConnectorAddView.as_view()(bad_req, app_id="tavily")
        assert bad_resp.status_code == 400, bad_resp.data

        # Valid BYOK API key -> 201, stored in the credential vault
        req = rf.post(
            "/agentcc/connectors/apps/tavily/add/",
            data={
                "provider": "tavily-key",
                "credential": {"value": "tvly-byok-user-secret-777"},
            },
            format="json",
        )
        force_authenticate(req, user=user)
        req.organization = org
        resp = ConnectorAddView.as_view()(req, app_id="tavily")
        assert resp.status_code == 201, resp.data
        assert resp.data["result"]["billing_mode"] == "byok"
        assert resp.data["result"]["managed_by_platform"] is False
        assert "tvly-byok-user-secret-777" not in json.dumps(resp.data)

    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )
    entry = saved.mcp["servers"]["tavily"]
    row = AgentccMCPCredential.objects.get(organization=org, status="active")
    assert entry["credential"] == {
        "mode": "shared",
        "credential_id": str(row.pk),
        "state": "active",
    }
    assert "tvly-byok-user-secret-777" not in json.dumps(saved.mcp)
    assert "tvly-byok-user-secret-777" not in row.encrypted_secret
    # Validates cleanly against gateway contract
    validate_org_config(saved)
    secret = {
        "type": "api_key",
        "in": "query",
        "name": "tavilyApiKey",
        "value": "tvly-byok-user-secret-777",
    }
    pushed = _build_payload(str(org.id), saved)["mcp"]["servers"]["tavily"]
    assert pushed["credential"]["secret"] == secret

    # A secret saved in the config itself stays hidden on read; restore keeps it
    # only for same URL
    inline = json.loads(json.dumps(saved.mcp))
    inline["servers"]["tavily"]["credential"]["secret"] = secret
    masked = masked_mcp_settings(inline)
    assert masked["servers"]["tavily"]["credential"]["secret"]["value"] == (
        MCP_CREDENTIAL_PLACEHOLDER
    )
    restored = mcp_with_saved_credentials(masked, inline)
    assert (
        restored["servers"]["tavily"]["credential"]["secret"]["value"]
        == "tvly-byok-user-secret-777"
    )
    moved = json.loads(json.dumps(masked))
    moved["servers"]["tavily"]["url"] = "https://other.example/mcp"
    with pytest.raises(MCPCredentialNotKept):
        mcp_with_saved_credentials(moved, inline)


@pytest.mark.django_db
def test_connector_add_duplicate_conflict_409_and_delete_removal(tmp_path, monkeypatch):
    """Polish (a) & (b): re-adding returns 409 Conflict without overwriting;
    DELETE on /agentcc/connectors/apps/<app_id>/add/ removes the server cleanly."""
    _configure_test_catalog(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "dup-del-secret-123456")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-dup-key-123")

    org, user = _create_db_org_and_owner("dupdel")
    rf = APIRequestFactory()

    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        # First add -> 201
        r1 = rf.post("/agentcc/connectors/apps/tavily/add/", data={}, format="json")
        force_authenticate(r1, user=user)
        r1.organization = org
        resp1 = ConnectorAddView.as_view()(r1, app_id="tavily")
        assert resp1.status_code == 201, resp1.data

        # Second add of same app -> 409 Conflict (does not overwrite!)
        r2 = rf.post(
            "/agentcc/connectors/apps/tavily/add/",
            data={
                "provider": "tavily-key",
                "credential": {"value": "tvly-overwrite-attempt"},
            },
            format="json",
        )
        force_authenticate(r2, user=user)
        r2.organization = org
        resp2 = ConnectorAddView.as_view()(r2, app_id="tavily")
        assert resp2.status_code == 409, resp2.data
        assert resp2.data["code"] == "connector_already_added"

        # Existing managed server untouched
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=org, is_active=True, deleted=False
        )
        assert active.mcp["servers"]["tavily"]["managed_by_platform"] is True

        # DELETE removes connector and updates virtual_servers
        d1 = rf.delete("/agentcc/connectors/apps/tavily/add/")
        force_authenticate(d1, user=user)
        d1.organization = org
        d_resp1 = ConnectorAddView.as_view()(d1, app_id="tavily")
        assert d_resp1.status_code == 200, d_resp1.data
        assert d_resp1.data["result"]["app"] == "tavily"
        assert d_resp1.data["result"]["removed_servers"] == ["tavily"]
        assert d_resp1.data["result"]["gateway_synced"] is True

        after_del = AgentccOrgConfig.no_workspace_objects.get(
            organization=org, is_active=True, deleted=False
        )
        assert "tavily" not in after_del.mcp["servers"]
        # No empty default virtual server stays behind to answer /mcp.
        assert after_del.mcp["virtual_servers"] == {}

        # Second DELETE -> 404
        d2 = rf.delete("/agentcc/connectors/apps/tavily/add/")
        force_authenticate(d2, user=user)
        d2.organization = org
        assert ConnectorAddView.as_view()(d2, app_id="tavily").status_code == 404

        # Re-add after DELETE -> 201
        r3 = rf.post("/agentcc/connectors/apps/tavily/add/", data={}, format="json")
        force_authenticate(r3, user=user)
        r3.organization = org
        assert ConnectorAddView.as_view()(r3, app_id="tavily").status_code == 201


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("setting", "runtime"),
    [
        ("AGENTCC_CONNECTORS_RUNTIME_URL", "http://127.0.0.1:19999"),
        ("AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"),
        ("AGENTCC_REST_CONNECTORS_RUNTIME_URL", "https://connectors.example.com"),
    ],
    ids=["address", "service-name", "rest-only-setting"],
)
def test_managed_adds_push_what_the_gateway_test_below_runs(
    tmp_path, monkeypatch, setting, runtime
):
    """The config the live gateway test gets, checked where no Go toolchain is:
    both apps at /mcp, each at the URL its platform key is released for."""
    _configure_test_catalog(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "managed-push-secret-123456")
    monkeypatch.delenv("AGENTCC_CONNECTORS_RUNTIME_URL", raising=False)
    monkeypatch.setenv(setting, runtime)
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-managed-key")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", "BSA-managed-key")
    org, user = _create_db_org_and_owner("managedpush")
    rf = APIRequestFactory()
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        for app_id in ("tavily", "brave-search"):
            req = rf.post(f"/agentcc/connectors/apps/{app_id}/add/", {}, format="json")
            force_authenticate(req, user=user)
            req.organization = org
            resp = ConnectorAddView.as_view()(req, app_id=app_id)
            assert resp.status_code == 201, resp.data
            assert resp.data["result"]["provider"] == "managed"

    saved = AgentccOrgConfig.no_workspace_objects.get(organization=org, is_active=True)
    mcp = _build_payload(str(org.id), saved)["mcp"]
    assert mcp["servers"]["tavily"]["url"] == "https://mcp.tavily.com/mcp/"
    assert mcp["servers"]["brave-search"]["url"] == f"{runtime}/brave-search/mcp"
    for app_id, server in mcp["servers"].items():
        released_for, _ = managed_svc.canonical_managed_provider_url(app_id, "managed")
        assert released_for == server["url"]
        assert server["managed_by_platform"] is True
        assert "secret" not in server["credential"]
    default = mcp["virtual_servers"]["default"]
    assert default["access"]["default_for_org"] is True
    assert default["members"] == ["brave-search", "tavily"]
    assert default["tools"]["include"] == [
        "brave-search/web_search",
        "tavily/tavily_search",
    ]


@pytest.mark.django_db
def test_connector_add_calls_validate_org_config_before_saving(tmp_path, monkeypatch):
    """Polish (d): ConnectorAddView MUST call validate_org_config before saving
    and roll back cleanly on OrgConfigRejected."""
    _configure_test_catalog(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "val-cfg-secret-123456")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-val-key-123")

    org, user = _create_db_org_and_owner("valcfg")
    rf = APIRequestFactory()

    with (
        patch(
            "agentcc.services.config_push.validate_org_config",
            side_effect=OrgConfigRejected("rejected by gateway contract"),
        ) as mock_validate,
        patch("agentcc.services.config_push.push_org_config", return_value=True),
    ):
        req = rf.post("/agentcc/connectors/apps/tavily/add/", data={}, format="json")
        force_authenticate(req, user=user)
        req.organization = org
        resp = ConnectorAddView.as_view()(req, app_id="tavily")
        assert resp.status_code == 400
        assert mock_validate.call_count == 1
        assert not AgentccOrgConfig.no_workspace_objects.filter(
            organization=org
        ).exists()


@pytest.mark.django_db(transaction=True)
def test_real_django_add_gateway_probe_call_and_ledger_tavily_and_brave_search(
    tmp_path, monkeypatch
):
    """Real full-stack integration test:
    1. Django POST /agentcc/connectors/apps/{tavily,brave-search}/add/ persists real
       active AgentccOrgConfig rows in Postgres with canonical catalog URLs.
    2. Live Django WSGI server serves /agentcc/mcp/vendors/internal/credential/
       (verifying org_id, server_id, active DB config, catalog_ref, canonical URL)
       and /agentcc/internal/mcp/tool-price-cards/ over real HTTP.
    3. Real Go agentcc-gateway refreshes price cards from Django, runs real POST /-/mcp/probe,
       pushes Django's exact OrgConfig (zero URL rewriting), executes real HTTP POST /mcp
       tools/call for BOTH tavily (vendor_mcp) and brave-search (real restmcp runtime),
       fetches platform keys from Django, verifies tampered URL fails closed, and settles
       exact price-card debits on billing.MemoryLedger.
    """
    go_bin = shutil.which("go")
    repo_root = Path(__file__).resolve().parents[3]
    gateway_dir = repo_root / "agentcc-gateway"
    if not go_bin or not gateway_dir.is_dir():
        pytest.skip("go toolchain or agentcc-gateway directory unavailable")

    secret = "e2e-live-django-gateway-secret-0123456789abcdef"
    tavily_key = "tvly-live-platform-key-e2e-7711"
    brave_key = "BSA-live-platform-key-e2e-8822"
    connectors_port = _pick_free_port()
    connectors_addr = f"127.0.0.1:{connectors_port}"
    connectors_url = f"http://{connectors_addr}"

    # Pre-warm ROOT_URLCONF before starting the WSGI server / Go gateway so the
    # first live HTTP request (/agentcc/internal/mcp/tool-price-cards/, 5s client
    # timeout) does not absorb ~5s cold URLconf import latency while racing with
    # StartAutoRefresh.
    resolve("/agentcc/internal/mcp/tool-price-cards/")

    # Start a threaded live WSGI server backed by Django's real URLconf + views so
    # StartAutoRefresh and ToolPrices.RefreshFromURL never head-of-line block each other.
    hit_paths: list[str] = []
    hit_paths_lock = threading.Lock()
    wsgi_app = WSGIHandler()

    def _recording_wsgi(environ, start_response):
        with hit_paths_lock:
            hit_paths.append(environ.get("PATH_INFO", ""))
        return wsgi_app(environ, start_response)

    class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True

        def finish_request(self, request, client_address):
            try:
                super().finish_request(request, client_address)
            finally:
                connections.close_all()

    class _QuietHandler(WSGIRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

    httpd = make_server(
        "127.0.0.1",
        0,
        _recording_wsgi,
        server_class=_ThreadingWSGIServer,
        handler_class=_QuietHandler,
    )
    django_url = f"http://127.0.0.1:{httpd.server_port}"
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    try:
        _configure_test_catalog(tmp_path, monkeypatch)
        monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-distinct-e2e")
        monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", django_url)
        monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", secret)
        monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", connectors_url)
        monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", tavily_key)
        monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", brave_key)

        org, user = _create_db_org_and_owner("livee2e")
        org_id = str(org.id)

        rf = APIRequestFactory()
        with patch("agentcc.services.config_push.push_org_config", return_value=True):
            for app_id in ("tavily", "brave-search"):
                req = rf.post(
                    f"/agentcc/connectors/apps/{app_id}/add/",
                    data={},
                    format="json",
                )
                force_authenticate(req, user=user)
                req.organization = org
                resp = ConnectorAddView.as_view()(req, app_id=app_id)
                assert resp.status_code == 201, f"{app_id} add failed: {resp.data}"
                assert resp.data["result"]["provider"] == "managed"
                assert resp.data["result"]["managed_by_platform"] is True

        active_cfg = AgentccOrgConfig.no_workspace_objects.get(
            organization=org, is_active=True, deleted=False
        )
        # Validate the exact OrgConfig payload Django built against the gateway contract.
        from agentcc.contracts.gateway_admin import OrgConfig

        org_payload = {
            "meta": {"version": active_cfg.version},
            "mcp": _build_payload(org_id, active_cfg)["mcp"],
        }
        OrgConfig.model_validate(org_payload)

        env = os.environ.copy()
        env.update(
            {
                "MANAGED_TEST_DJANGO_URL": django_url,
                "MANAGED_TEST_DJANGO_SECRET": secret,
                "MANAGED_TEST_ORG_ID": org_id,
                "MANAGED_TEST_TAVILY_KEY": tavily_key,
                "MANAGED_TEST_BRAVE_KEY": brave_key,
                "MANAGED_TEST_CONNECTORS_ADDR": connectors_addr,
                "MANAGED_TEST_ORG_CONFIG_JSON": json.dumps(org_payload),
            }
        )
        # Two cold starts used to be charged to the one 120 s run below, and both
        # failed shard 11 of Backend Tests on branches that never touched agentcc:
        # 1. Compiling the gateway's test binary takes minutes on a loaded runner,
        #    so `go test` itself timed out. Compile it once, with its own bound.
        # 2. The Go test refreshes price cards from this server with a 5 s client
        #    timeout. Django's first request in a fresh process (URLconf, view
        #    imports) takes longer than that, so it timed out awaiting headers.
        #    Pay that cost here, then forget the request so the assertions on
        #    `hit_paths` below still prove the gateway's own calls.
        test_binary = tmp_path / "agentcc-gateway.test"
        built = subprocess.run(
            [go_bin, "test", "-c", "-o", str(test_binary), "./cmd/agentcc"],
            cwd=gateway_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        assert built.returncode == 0, (
            f"Gateway test binary did not compile (rc={built.returncode}):\n"
            f"STDOUT:\n{built.stdout}\nSTDERR:\n{built.stderr}"
        )
        warm = urllib.request.Request(
            f"{django_url}/agentcc/internal/mcp/tool-price-cards/",
            headers={"X-Agentcc-MCP-Internal": secret},
        )
        with urllib.request.urlopen(warm, timeout=120) as warmed:
            assert warmed.status == 200
        hit_paths.clear()

        proc = subprocess.run(
            [
                str(test_binary),
                "-test.v",
                "-test.count=1",
                "-test.run",
                "TestManagedConnectorsEndToEnd_DjangoAddProbeCallAndLedger",
            ],
            # `go test` runs the binary in the package directory.
            cwd=gateway_dir / "cmd" / "agentcc",
            env=env,
            capture_output=True,
            text=True,
            # Cold `go test ./cmd/agentcc` module compilation takes ~90s under xdist load.
            timeout=240,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Real gateway E2E test failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

        # Confirm the live Django WSGI endpoints actually served the gateway over HTTP.
        assert "/agentcc/internal/mcp/tool-price-cards/" in hit_paths
        assert hit_paths.count("/agentcc/mcp/vendors/internal/credential/") >= 3
    finally:
        httpd.shutdown()
        httpd.server_close()
