"""Managed connector readiness, effective default add, internal credential & price-card auth,
and real Django -> Go Gateway -> MCP HTTP tools/call -> Ledger integration tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
from django.core.handlers.wsgi import WSGIHandler
from django.test import RequestFactory
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services import managed_connector_catalog as managed_svc
from agentcc.views import connector_catalog as catalog_views
from agentcc.views.connector_catalog import ConnectorAddView, ConnectorCatalogAppView
from agentcc.views.managed_tool_pricing import ManagedToolPriceCardsInternalView
from agentcc.views.mcp_internal_vendor_credentials import vendor_credential
from tfc.constants.levels import Level


def _make_org_and_admin(org_id: int = 801):
    org = SimpleNamespace(id=org_id, pk=org_id, name="Managed E2E Org")
    user = SimpleNamespace(
        id=42,
        pk=42,
        email="owner@managed-e2e.test",
        is_authenticated=True,
        is_staff=False,
        get_membership_level=lambda _org: Level.OWNER,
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
                        "auth": {"kind": "api_key"},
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
                        "auth": {"kind": "api_key"},
                        "lifecycle": {"status": "active"},
                    },
                ],
            },
        ],
    }
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(bundle))
    return path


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

    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-001")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", "tvly-test-key")
    monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", "bsa-test-key")
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "https://connectors.internal")

    # Missing mcp.django.base_url + internal secret -> NOT ready
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_SECRET", raising=False)
    assert not managed_svc.is_managed_provider_ready("tavily", tavily_record)
    assert managed_svc.managed_provider_readiness_problem("tavily", tavily_record)[
        0
    ] == ("managed_key_channel_not_configured")

    # Secret equal to admin token -> refused (NOT ready)
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "admin-token-001")
    assert not managed_svc.is_managed_provider_ready("tavily", tavily_record)

    # Valid distinct channel -> ready for tavily & brave-search
    monkeypatch.setenv(
        "AGENTCC_MCP_DJANGO_SECRET", "distinct-internal-mcp-secret-0123456789"
    )
    assert managed_svc.is_managed_provider_ready("tavily", tavily_record)
    assert managed_svc.is_managed_provider_ready("brave-search", brave_record)

    # Missing REST runtime URL -> brave-search (REST) NOT ready, tavily still ready
    monkeypatch.delenv("AGENTCC_CONNECTORS_RUNTIME_URL", raising=False)
    assert not managed_svc.is_managed_provider_ready("brave-search", brave_record)
    assert managed_svc.is_managed_provider_ready("tavily", tavily_record)

    # Missing vendor key -> NOT ready
    monkeypatch.delenv("MANAGED_VENDOR_KEY_TAVILY", raising=False)
    assert not managed_svc.is_managed_provider_ready("tavily", tavily_record)
    assert managed_svc.managed_provider_readiness_problem("tavily", tavily_record)[
        0
    ] == ("managed_vendor_key_not_configured")


def test_connector_add_uses_effective_default_provider(tmp_path, monkeypatch):
    """When `provider` is omitted on POST /agentcc/connectors/apps/{app_id}/add/,
    the view must pick the card's effective default_provider (falling back when
    managed is unready, and picking managed when ready)."""
    catalog_path = _make_tavily_and_brave_bundle(tmp_path)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(catalog_path))
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    org, user = _make_org_and_admin()
    persisted: list[tuple[str, dict]] = []

    def _fake_persist(_org, *, server_id, server_entry, actor, change_description):
        persisted.append((server_id, dict(server_entry)))
        return SimpleNamespace(version=len(persisted)), True

    # 1. Managed channel unset -> card effective default_provider falls back to tavily-key.
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_MCP_DJANGO_SECRET", raising=False)
    monkeypatch.delenv("MANAGED_VENDOR_KEY_TAVILY", raising=False)

    rf = APIRequestFactory()
    with (
        patch.object(catalog_views, "_org_catalog_servers_by_app", return_value={}),
        patch.object(
            catalog_views, "_persist_org_mcp_server", side_effect=_fake_persist
        ),
        patch.object(managed_svc, "active_managed_vault_slots", return_value=set()),
    ):
        get_req = rf.get("/agentcc/connectors/catalog/tavily/")
        force_authenticate(get_req, user=user)
        get_req.organization = org
        card_resp = ConnectorCatalogAppView.as_view()(get_req, app_id="tavily")
        assert card_resp.status_code == 200
        assert card_resp.data["result"]["default_provider"] == "tavily-key"
        assert card_resp.data["result"]["supports_managed_instant"] is False

        add_req = rf.post(
            "/agentcc/connectors/apps/tavily/add/", data={}, format="json"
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

    with (
        patch.object(catalog_views, "_org_catalog_servers_by_app", return_value={}),
        patch.object(
            catalog_views, "_persist_org_mcp_server", side_effect=_fake_persist
        ),
        patch.object(managed_svc, "active_managed_vault_slots", return_value=set()),
    ):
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


def test_internal_vendor_credential_and_tool_price_cards_auth(monkeypatch):
    secret = "internal-mcp-secret-0123456789abcdef"
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-distinct")
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", secret)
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

    rf = RequestFactory()
    # Unauthorized without X-Agentcc-MCP-Internal
    r_unauth = vendor_credential(
        rf.post(
            "/agentcc/mcp/vendors/internal/credential/",
            data=json.dumps({"vendor": "futureagi_managed", "app_id": "tavily"}),
            content_type="application/json",
        )
    )
    assert r_unauth.status_code == 401

    # Missing key -> 503 vendor_key_not_configured
    r_missing = vendor_credential(
        rf.post(
            "/agentcc/mcp/vendors/internal/credential/",
            data=json.dumps({"vendor": "futureagi_managed", "app_id": "brave-search"}),
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL=secret,
        )
    )
    assert r_missing.status_code == 503
    assert json.loads(r_missing.content)["error"] == "vendor_key_not_configured"

    # Configured key -> 200 with exact key
    r_ok = vendor_credential(
        rf.post(
            "/agentcc/mcp/vendors/internal/credential/",
            data=json.dumps({"vendor": "futureagi_managed", "app_id": "tavily"}),
            content_type="application/json",
            HTTP_X_AGENTCC_MCP_INTERNAL=secret,
        )
    )
    assert r_ok.status_code == 200
    body = json.loads(r_ok.content)
    assert body["vendor"] == "futureagi_managed"
    assert body["api_key"] == "tvly-secret-42"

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


def test_real_django_add_gateway_probe_call_and_ledger_tavily_and_brave_search(
    tmp_path, monkeypatch
):
    """Real full-stack integration test:
    1. Django POST /agentcc/connectors/apps/{tavily,brave-search}/add/ produces valid OrgConfig.
    2. Live Django WSGI server serves /agentcc/mcp/vendors/internal/credential/ and
       /agentcc/internal/mcp/tool-price-cards/ over real HTTP.
    3. Real Go agentcc-gateway refreshes price cards from Django, runs real POST /-/mcp/probe,
       pushes Django's exact OrgConfig, executes real HTTP POST /mcp tools/call for BOTH
       tavily (vendor_mcp) and brave-search (real restmcp runtime), fetches platform keys
       from Django, and settles exact price-card debits on billing.MemoryLedger.
    Only the two vendor HTTP endpoints are fake.
    """
    go_bin = shutil.which("go")
    repo_root = Path(__file__).resolve().parents[3]
    gateway_dir = repo_root / "agentcc-gateway"
    if not go_bin or not gateway_dir.is_dir():
        pytest.skip("go toolchain or agentcc-gateway directory unavailable")

    secret = "e2e-live-django-gateway-secret-0123456789abcdef"
    tavily_key = "tvly-live-platform-key-e2e-7711"
    brave_key = "BSA-live-platform-key-e2e-8822"
    org_id = "org-django-gw-e2e"

    # Start a live WSGI server backed by Django's real URLconf + views.
    hit_paths: list[str] = []
    wsgi_app = WSGIHandler()

    def _recording_wsgi(environ, start_response):
        hit_paths.append(environ.get("PATH_INFO", ""))
        return wsgi_app(environ, start_response)

    class _QuietHandler(WSGIRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

    httpd = make_server("127.0.0.1", 0, _recording_wsgi, handler_class=_QuietHandler)
    django_url = f"http://127.0.0.1:{httpd.server_port}"
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    try:
        catalog_path = _make_tavily_and_brave_bundle(tmp_path)
        monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(catalog_path))
        monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-distinct-e2e")
        monkeypatch.setenv("AGENTCC_MCP_DJANGO_BASE_URL", django_url)
        monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", secret)
        monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "http://127.0.0.1:19999")
        monkeypatch.setenv("MANAGED_VENDOR_KEY_TAVILY", tavily_key)
        monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", brave_key)
        monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
        monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

        org, user = _make_org_and_admin(org_id=9001)
        stored_mcp: dict = {
            "enabled": True,
            "access": {"default": "allow"},
            "servers": {},
            "virtual_servers": {},
        }

        def _capture_persist(
            _org, *, server_id, server_entry, actor, change_description
        ):
            stored_mcp["servers"][server_id] = dict(server_entry)
            default_vs = stored_mcp["virtual_servers"].setdefault(
                "default", {"members": [], "access": {"default_for_org": True}}
            )
            if server_id not in default_vs["members"]:
                default_vs["members"].append(server_id)
            return SimpleNamespace(
                version=len(stored_mcp["servers"]), mcp=stored_mcp
            ), True

        rf = APIRequestFactory()
        with (
            patch.object(
                catalog_views, "_persist_org_mcp_server", side_effect=_capture_persist
            ),
            patch.object(managed_svc, "active_managed_vault_slots", return_value=set()),
        ):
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

        # Validate the exact OrgConfig payload Django built against the gateway contract.
        from agentcc.contracts.gateway_admin import OrgConfig

        org_payload = {"meta": {"version": 2}, "mcp": stored_mcp}
        OrgConfig.model_validate(org_payload)

        env = os.environ.copy()
        env.update(
            {
                "MANAGED_TEST_DJANGO_URL": django_url,
                "MANAGED_TEST_DJANGO_SECRET": secret,
                "MANAGED_TEST_ORG_ID": org_id,
                "MANAGED_TEST_TAVILY_KEY": tavily_key,
                "MANAGED_TEST_BRAVE_KEY": brave_key,
                "MANAGED_TEST_ORG_CONFIG_JSON": json.dumps(org_payload),
            }
        )
        proc = subprocess.run(
            [
                go_bin,
                "test",
                "-v",
                "-count=1",
                "-run",
                "TestManagedConnectorsEndToEnd_DjangoAddProbeCallAndLedger",
                "./cmd/agentcc",
            ],
            cwd=gateway_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Real gateway E2E test failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

        # Confirm the live Django WSGI endpoints actually served the gateway over HTTP.
        assert "/agentcc/internal/mcp/tool-price-cards/" in hit_paths
        assert hit_paths.count("/agentcc/mcp/vendors/internal/credential/") >= 2
    finally:
        httpd.shutdown()
        httpd.server_close()
