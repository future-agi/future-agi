"""Tests for GET /agentcc/connectors/apps/<app_id>/managed/ (Dedicated Managed MCP Page).

Verifies:
- 404 code="not_connected" when an app is not configured for the org
- Deterministic trust posture across all 6 postures:
  platform_key, platform_oauth, dcr, no_auth, org_oauth, api_key
- tools[].access (allow/ask/deny) read strictly from the saved virtual server
  policy (proving saved VS overrides catalog defaults) + write approval mode
- All 4 connection.state values: connected, needs_sign_in, not_synced, disabled
- Zero secret material leaked anywhere in the response body
- Non-admin org member access and scoped can_reconnect / can_disconnect flags
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPRegistrationHost
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import connector_oauth_clients
from agentcc.services.credential_manager import encrypt_token
from agentcc.tests.test_managed_connector_integration import write_catalog
from agentcc.views import connector_catalog as catalog_views
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

_SECRET_ACCESS = "sk-live-super-secret-oauth-access-token-98765"
_SECRET_REFRESH = "rt-live-super-secret-oauth-refresh-token-54321"
_SECRET_API_KEY = "pplx-live-super-secret-api-key-11223344"
_SECRET_CLIENT = "client-secret-never-return-me-998877"


def _managed_url(app_id: str) -> str:
    return f"/agentcc/connectors/apps/{app_id}/managed/"


@pytest.fixture(autouse=True)
def _base_env(settings, monkeypatch):
    settings.AGENTCC_MCP_CATALOG_ENABLED = True
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_CLIENT_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_K2_APPS_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://gw.futureagi.test")
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)
    for key in list(catalog_views.os.environ):
        if key.startswith(("AGENTCC_CONNECTOR_CLIENT_", "MANAGED_VENDOR_KEY_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("AGENTCC_CONNECTOR_CLIENTS_FILE", raising=False)


def _write_bundle(tmp_path, monkeypatch, apps: list[dict], providers: list[dict]):
    from agentcc.services import connector_catalog, connector_catalog_oauth

    by_app: dict[str, list[dict]] = {}
    for prov in providers:
        tr = dict(prov.get("transport") or {})
        if tr.get("kind") == "http" and "variant" not in tr:
            tr["variant"] = "streamable"
        by_app.setdefault(prov["app"], []).append(
            {
                "version": "1.0.0",
                "lifecycle": {"status": "active"},
                "era": "auto",
                "platforms": [],
                **prov,
                "transport": tr,
            }
        )
    combined = []
    for app in apps:
        app_id = app["id"]
        app_provs = by_app.get(app_id, [])
        combined.append(
            {
                "name": app.get("name", app_id.title()),
                "description": app.get("description", f"{app_id} description"),
                "vendor": app.get("vendor", {"name": f"{app_id.title()} Inc"}),
                "categories": app.get("categories", ["developer"]),
                "lifecycle": app.get("lifecycle", {"status": "active"}),
                "defaultProvider": app.get(
                    "defaultProvider",
                    app_provs[0]["id"] if app_provs else "mcp",
                ),
                **app,
                "providers": app_provs,
            }
        )
    bundle_file = tmp_path / "managed-page-catalog.json"
    write_catalog(bundle_file, combined)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CATALOG_PATH", str(bundle_file))
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)
    connector_catalog.invalidate_catalog_cache()
    connector_catalog_oauth._load_bundle_cached.cache_clear()


def _save_org_mcp(organization, mcp: dict):
    qs = AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
    next_version = (
        qs.order_by("-version").values_list("version", flat=True).first() or 0
    ) + 1
    qs.filter(is_active=True).update(is_active=False)
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=next_version,
        is_active=True,
        deleted=False,
        mcp=mcp,
    )


def _fake_gateway(synced_ids: list[str] | None = None):
    rows = [{"server_id": sid, "status": "ok"} for sid in (synced_ids or [])]
    return SimpleNamespace(mcp_status=lambda org_id: {"servers": rows})


def _make_member_client(organization, email="member-managed@example.com"):
    member = User.objects.create_user(
        email=email,
        password="StrongPassword123!",
        name="Regular Member",
        is_active=True,
    )
    OrganizationMembership.objects.create(
        organization=organization, user=member, level=Level.VIEWER, is_active=True
    )
    ws = Workspace.objects.filter(organization=organization).first()
    if ws is not None:
        WorkspaceMembership.objects.get_or_create(
            workspace=ws, user=member, defaults={"level": Level.VIEWER}
        )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    if ws is not None:
        client.set_workspace(ws)
    return client, member


def test_managed_page_returns_404_not_connected_when_unconfigured(
    auth_client, organization, tmp_path, monkeypatch
):
    _write_bundle(
        tmp_path,
        monkeypatch,
        apps=[{"id": "gmail", "name": "Gmail", "vendor": {"name": "Google"}}],
        providers=[
            {
                "id": "futureagi-rest",
                "app": "gmail",
                "kind": "rest",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/gmail/mcp",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "clientGroup": "google",
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://accounts.google.com/o/oauth2/v2/auth",
                        "tokenUrl": "https://oauth2.googleapis.com/token",
                        "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
                    },
                },
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
            }
        ],
    )

    resp = auth_client.get(_managed_url("gmail"))
    assert resp.status_code == 404
    body = resp.json()
    assert body["status"] is False
    assert body["code"] == "not_connected"
    assert resp["Cache-Control"] == "no-store"


def test_managed_page_all_six_postures_and_no_secret_leak(
    auth_client, organization, user, tmp_path, monkeypatch
):
    _write_bundle(
        tmp_path,
        monkeypatch,
        apps=[
            {
                "id": "perplexity",
                "name": "Perplexity",
                "vendor": {"name": "Perplexity"},
            },
            {"id": "gmail", "name": "Gmail", "vendor": {"name": "Google"}},
            {"id": "sentry", "name": "Sentry", "vendor": {"name": "Sentry"}},
            {
                "id": "aws-knowledge-mcp",
                "name": "AWS Knowledge",
                "vendor": {"name": "Amazon Web Services"},
            },
            {"id": "hubspot", "name": "HubSpot", "vendor": {"name": "HubSpot"}},
            {"id": "datadog", "name": "Datadog", "vendor": {"name": "Datadog"}},
        ],
        providers=[
            {
                "id": "managed",
                "app": "perplexity",
                "kind": "vendor_mcp",
                "accountModes": ["org"],
                "transport": {"kind": "http", "url": "https://mcp.perplexity.ai/mcp"},
                "auth": {"kind": "bearer"},
                "managed": {"mode": "platform_key"},
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
            },
            {
                "id": "futureagi-rest",
                "app": "gmail",
                "kind": "rest",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/gmail/mcp",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "clientGroup": "google",
                        "clientSources": ["org", "platform"],
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://accounts.google.com/o/oauth2/v2/auth",
                        "tokenUrl": "https://oauth2.googleapis.com/token",
                        "scopes": [
                            "https://www.googleapis.com/auth/gmail.readonly",
                            "https://www.googleapis.com/auth/gmail.send",
                        ],
                    },
                },
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
            },
            {
                "id": "mcp",
                "app": "sentry",
                "kind": "vendor_mcp",
                "accountModes": ["user"],
                "transport": {"kind": "http", "url": "https://mcp.sentry.dev/mcp"},
                "auth": {"kind": "mcp_oauth"},
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
            },
            {
                "id": "vendor-mcp",
                "app": "aws-knowledge-mcp",
                "kind": "vendor_mcp",
                "accountModes": ["org"],
                "transport": {
                    "kind": "http",
                    "url": "https://knowledge-mcp.global.api.aws",
                },
                "auth": {"kind": "none"},
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
            },
            {
                "id": "oauth",
                "app": "hubspot",
                "kind": "vendor_mcp",
                "accountModes": ["user"],
                "transport": {"kind": "http", "url": "https://mcp.hubspot.com/mcp"},
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "clientGroup": "hubspot",
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://app.hubspot.com/oauth/authorize",
                        "tokenUrl": "https://api.hubapi.com/oauth/v1/token",
                        "scopes": ["crm.objects.contacts.read"],
                    },
                },
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
            },
            {
                "id": "api-key",
                "app": "datadog",
                "kind": "vendor_mcp",
                "accountModes": ["org"],
                "transport": {"kind": "http", "url": "https://mcp.datadoghq.com/mcp"},
                "auth": {"kind": "bearer"},
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
            },
        ],
    )

    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_ID", "goog-client-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_SECRET", _SECRET_CLIENT)

    _save_org_mcp(
        organization,
        {
            "enabled": True,
            "servers": {
                "perplexity": {
                    "url": "https://mcp.perplexity.ai/mcp",
                    "catalog_ref": "perplexity/managed@1.0.0",
                    "managed_by_platform": True,
                    "credential": {"mode": "none"},
                },
                "gmail": {
                    "url": "http://agentcc-connectors:8090/gmail/mcp",
                    "catalog_ref": "gmail/futureagi-rest@1.0.0",
                    "credential": {"mode": "per_user", "kind": "oauth"},
                },
                "sentry": {
                    "url": "https://mcp.sentry.dev/mcp",
                    "catalog_ref": "sentry/mcp@1.0.0",
                    "credential": {"mode": "per_user", "kind": "oauth"},
                },
                "aws-knowledge-mcp": {
                    "url": "https://knowledge-mcp.global.api.aws",
                    "catalog_ref": "aws-knowledge-mcp/vendor-mcp@1.0.0",
                    "credential": {"mode": "none"},
                },
                "hubspot": {
                    "url": "https://mcp.hubspot.com/mcp",
                    "catalog_ref": "hubspot/oauth@1.0.0",
                    "credential": {"mode": "per_user", "kind": "oauth"},
                },
                "datadog": {
                    "url": "https://mcp.datadoghq.com/mcp",
                    "catalog_ref": "datadog/api-key@1.0.0",
                    "credential": {
                        "mode": "shared",
                        "kind": "bearer",
                        "ref": "datadog",
                    },
                },
            },
            "virtual_servers": {
                sid: {"id": f"vs_{sid}", "members": [sid]}
                for sid in (
                    "perplexity",
                    "gmail",
                    "sentry",
                    "aws-knowledge-mcp",
                    "hubspot",
                    "datadog",
                )
            },
        },
    )

    # Seed DCR host for Sentry
    AgentccMCPRegistrationHost.objects.create(
        organization=organization, server_id="sentry", host="mcp.sentry.dev"
    )
    # Seed org-owned OAuth client for HubSpot
    AgentccMCPCredential.objects.create(
        organization=organization,
        server_id=connector_oauth_clients.org_client_key(client_group="hubspot"),
        scope=AgentccMCPCredential.Scope.SHARED,
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
        oauth_client_id="org-hubspot-client-id",
        encrypted_secret=encrypt_token(json.dumps({"client_secret": _SECRET_CLIENT})),
        status=AgentccMCPCredential.Status.ACTIVE,
    )
    # Seed active credentials (with secrets we verify NEVER leak)
    for sid, label in (
        ("gmail", "alice@acme.io"),
        ("sentry", "ops"),
        ("hubspot", "crm"),
    ):
        AgentccMCPCredential.objects.create(
            organization=organization,
            server_id=sid,
            scope=AgentccMCPCredential.Scope.USER,
            user=user,
            kind=AgentccMCPCredential.Kind.OAUTH,
            encrypted_secret=encrypt_token(_SECRET_ACCESS),
            encrypted_refresh=encrypt_token(_SECRET_REFRESH),
            account_label=label,
            status=AgentccMCPCredential.Status.ACTIVE,
        )
    AgentccMCPCredential.objects.create(
        organization=organization,
        server_id="datadog",
        scope=AgentccMCPCredential.Scope.SHARED,
        kind=AgentccMCPCredential.Kind.BEARER,
        encrypted_secret=encrypt_token(_SECRET_API_KEY),
        status=AgentccMCPCredential.Status.ACTIVE,
    )

    all_ids = [
        "perplexity",
        "gmail",
        "sentry",
        "aws-knowledge-mcp",
        "hubspot",
        "datadog",
    ]
    expected_postures = {
        "perplexity": ("platform_key", "workspace", False),
        "gmail": ("platform_oauth", "personal", True),
        "sentry": ("dcr", "personal", True),
        "aws-knowledge-mcp": ("no_auth", "workspace", False),
        "hubspot": ("org_oauth", "personal", True),
        "datadog": ("api_key", "workspace", True),
    }

    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=_fake_gateway(all_ids),
    ):
        for app_id, (posture, scope, can_reconnect) in expected_postures.items():
            resp = auth_client.get(_managed_url(app_id))
            assert resp.status_code == 200, (app_id, resp.content)
            raw_text = resp.content.decode("utf-8")
            for forbidden in (
                _SECRET_ACCESS,
                _SECRET_REFRESH,
                _SECRET_API_KEY,
                _SECRET_CLIENT,
                "enc::",
            ):
                assert forbidden not in raw_text

            payload = resp.json()
            assert payload["status"] is True
            res = payload["result"]
            assert res["posture"] == posture
            assert res["server_id"] == app_id
            assert res["app"]["id"] == app_id
            assert res["endpoint"]["slug"] == app_id
            assert res["endpoint"]["virtual_server_id"] == f"vs_{app_id}"
            assert res["endpoint"]["url"] == f"https://gw.futureagi.test/mcp/v/{app_id}"
            assert res["endpoint"]["client_oauth_enabled"] is True
            assert res["connection"]["state"] == "connected"
            assert res["connection"]["scope"] == scope
            assert res["connection"]["can_reconnect"] is can_reconnect
            assert res["gateway_synced"] is True

        # Verify requested_scopes & account_label on Gmail
        gmail_res = auth_client.get(_managed_url("gmail")).json()["result"]
        assert gmail_res["app"]["vendor"] == "Google"
        assert gmail_res["provider_id"] == "futureagi-rest"
        assert gmail_res["connection"]["account_label"] == "alice@acme.io"
        assert gmail_res["connection"]["connected_at"] is not None
        assert gmail_res["requested_scopes"] == [
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.send",
        ]


def test_managed_page_reads_tools_access_from_saved_virtual_server_not_catalog(
    auth_client, organization, user, tmp_path, monkeypatch
):
    _write_bundle(
        tmp_path,
        monkeypatch,
        apps=[{"id": "gmail", "name": "Gmail", "vendor": {"name": "Google"}}],
        providers=[
            {
                "id": "futureagi-rest",
                "app": "gmail",
                "kind": "rest",
                "accountModes": ["user"],
                "transport": {
                    "kind": "http",
                    "url": "https://{connectorsHost}/gmail/mcp",
                },
                "auth": {
                    "kind": "oauth2",
                    "oauth2": {
                        "clientGroup": "google",
                        "registration": ["preregistered"],
                        "authorizeUrl": "https://accounts.google.com/o/oauth2/v2/auth",
                        "tokenUrl": "https://oauth2.googleapis.com/token",
                    },
                },
                # Catalog defaults: get_profile=auto, create_draft=ask, send_message=ask, trash_thread=deny
                "tools": {
                    "defaultPosture": "ask",
                    "source": "upstream_mcp",
                    "items": [
                        {
                            "name": "get_profile",
                            "title": "Get Profile",
                            "description": "Read Gmail profile",
                            "posture": "auto",
                            "annotations": {
                                "readOnlyHint": True,
                                "destructiveHint": False,
                            },
                        },
                        {
                            "name": "create_draft",
                            "title": "Create Draft",
                            "description": "Draft a message",
                            "posture": "ask",
                            "annotations": {
                                "readOnlyHint": False,
                                "destructiveHint": False,
                            },
                        },
                        {
                            "name": "send_message",
                            "title": "Send Message",
                            "description": "Send an email",
                            "posture": "ask",
                            "annotations": {
                                "readOnlyHint": False,
                                "destructiveHint": False,
                            },
                        },
                        {
                            "name": "trash_thread",
                            "title": "Trash Thread",
                            "description": "Move thread to trash",
                            "posture": "deny",
                            "annotations": {
                                "readOnlyHint": False,
                                "destructiveHint": True,
                            },
                        },
                    ],
                },
            }
        ],
    )
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_ID", "goog-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GOOGLE_SECRET", "goog-sec")

    # Org admin customized the saved VS:
    # - promoted create_draft to allow (removed from approval.tools)
    # - escalated send_message to deny (added to access.rules.deny)
    # - allowed get_profile, kept custom_label as ask
    _save_org_mcp(
        organization,
        {
            "enabled": True,
            "servers": {
                "gmail": {
                    "url": "http://agentcc-connectors:8090/gmail/mcp",
                    "catalog_ref": "gmail/futureagi-rest@1.0.0",
                    "credential": {"mode": "per_user", "kind": "oauth"},
                }
            },
            "virtual_servers": {
                "gmail": {
                    "id": "vs_gmail_custom",
                    "members": ["gmail"],
                    "tools": {
                        "include": [
                            "gmail/get_profile",
                            "gmail/create_draft",
                            "gmail/custom_label",
                        ]
                    },
                    "approval": {
                        "require": "listed",
                        "tools": ["gmail/custom_label"],
                        "validity": "once",
                    },
                    "access": {
                        "rules": [
                            {
                                "match": {},
                                "deny": ["gmail/send_message", "gmail/trash_thread"],
                            }
                        ]
                    },
                }
            },
        },
    )

    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=_fake_gateway(["gmail"]),
    ):
        resp = auth_client.get(_managed_url("gmail"))
        assert resp.status_code == 200
        tools_by_name = {t["name"]: t for t in resp.json()["result"]["tools"]}
        assert tools_by_name["get_profile"]["access"] == "allow"
        # Saved VS overrides catalog defaults!
        assert tools_by_name["create_draft"]["access"] == "allow"
        assert tools_by_name["send_message"]["access"] == "deny"
        assert tools_by_name["trash_thread"]["access"] == "deny"
        assert tools_by_name["custom_label"]["access"] == "ask"

    # Also test approval.require == "write" with empty include list
    _save_org_mcp(
        organization,
        {
            "enabled": True,
            "servers": {
                "gmail": {
                    "url": "http://agentcc-connectors:8090/gmail/mcp",
                    "catalog_ref": "gmail/futureagi-rest@1.0.0",
                    "credential": {"mode": "per_user", "kind": "oauth"},
                }
            },
            "virtual_servers": {
                "gmail": {
                    "members": ["gmail"],
                    "approval": {"require": "write"},
                }
            },
        },
    )
    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=_fake_gateway(["gmail"]),
    ):
        resp = auth_client.get(_managed_url("gmail"))
        assert resp.status_code == 200
        tools_by_name = {t["name"]: t["access"] for t in resp.json()["result"]["tools"]}
        assert tools_by_name == {
            "get_profile": "allow",
            "create_draft": "ask",
            "send_message": "ask",
            "trash_thread": "ask",
        }


def test_managed_page_connection_states_and_member_permissions(
    auth_client, organization, user, tmp_path, monkeypatch
):
    _write_bundle(
        tmp_path,
        monkeypatch,
        apps=[{"id": "sentry", "name": "Sentry", "vendor": {"name": "Sentry"}}],
        providers=[
            {
                "id": "mcp",
                "app": "sentry",
                "kind": "vendor_mcp",
                "accountModes": ["user"],
                "transport": {"kind": "http", "url": "https://mcp.sentry.dev/mcp"},
                "auth": {"kind": "mcp_oauth"},
                "tools": {"defaultPosture": "ask", "source": "upstream_mcp"},
            }
        ],
    )
    _save_org_mcp(
        organization,
        {
            "enabled": True,
            "servers": {
                "sentry": {
                    "url": "https://mcp.sentry.dev/mcp",
                    "catalog_ref": "sentry/mcp@1.0.0",
                    "credential": {"mode": "per_user", "kind": "oauth"},
                }
            },
            "virtual_servers": {"sentry": {"members": ["sentry"]}},
        },
    )

    member_client, member = _make_member_client(organization)

    # 1. needs_sign_in when no user OAuth token exists (non-admin member can still view & reconnect!)
    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=_fake_gateway(["sentry"]),
    ):
        resp = member_client.get(_managed_url("sentry"))
        assert resp.status_code == 200
        conn = resp.json()["result"]["connection"]
        assert conn["state"] == "needs_sign_in"
        assert conn["scope"] == "personal"
        assert conn["can_reconnect"] is True
        assert conn["can_disconnect"] is False

    # 2. not_synced when member has active token but gateway has not synced server
    AgentccMCPCredential.objects.create(
        organization=organization,
        server_id="sentry",
        scope=AgentccMCPCredential.Scope.USER,
        user=member,
        kind=AgentccMCPCredential.Kind.OAUTH,
        encrypted_secret=encrypt_token(_SECRET_ACCESS),
        status=AgentccMCPCredential.Status.ACTIVE,
    )
    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=_fake_gateway([]),
    ):
        resp = member_client.get(_managed_url("sentry"))
        assert resp.status_code == 200
        res = resp.json()["result"]
        assert res["gateway_synced"] is False
        assert res["connection"]["state"] == "not_synced"
        assert res["connection"]["can_disconnect"] is True

    # 3. disabled when server has enabled=False
    _save_org_mcp(
        organization,
        {
            "enabled": True,
            "servers": {
                "sentry": {
                    "url": "https://mcp.sentry.dev/mcp",
                    "catalog_ref": "sentry/mcp@1.0.0",
                    "enabled": False,
                    "credential": {"mode": "per_user", "kind": "oauth"},
                }
            },
            "virtual_servers": {"sentry": {"members": ["sentry"]}},
        },
    )
    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=_fake_gateway(["sentry"]),
    ):
        resp = member_client.get(_managed_url("sentry"))
        assert resp.status_code == 200
        assert resp.json()["result"]["connection"]["state"] == "disabled"
