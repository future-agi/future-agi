"""Regression tests for connector OAuth platform readiness, feature flags, and catalog honesty."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc import mcp_features
from agentcc.services import connector_k2, connector_oauth_readiness
from agentcc.services.connector_catalog_filter import (
    OAUTH_NOT_BUILT_REASON,
    _credential_plan,
    classify_oauth_readiness,
    classify_one_click_mode,
    enrich_app_one_click,
    is_rest_provider,
    search_and_paginate_catalog,
    summarize_catalog_counts,
)
from agentcc.views.connector_catalog import (
    ConnectorCatalogListView,
    _load_catalog_bundle,
)


def _clear_platform_oauth_env(monkeypatch):
    monkeypatch.delenv("AGENTCC_CONNECTOR_CLIENTS_FILE", raising=False)
    for key in list(connector_oauth_readiness.os.environ):
        if key.startswith("AGENTCC_CONNECTOR_CLIENT_"):
            monkeypatch.delenv(key, raising=False)


def test_mcp_features_hosted_vs_self_hosted_defaults(monkeypatch):
    for var in (
        mcp_features.UPSTREAM_OAUTH,
        mcp_features.CLIENT_OAUTH,
        mcp_features.K2_APPS,
        "AGENTCC_DEPLOYMENT_PROFILE",
        "DEPLOYMENT_PROFILE",
        "FUTURE_AGI_HOSTED",
        "FUTUREAGI_CLOUD",
        "IS_HOSTED",
        "SELF_HOSTED",
    ):
        monkeypatch.delenv(var, raising=False)

    # Self-hosted defaults: all three OAuth flags are enabled.
    assert mcp_features.is_hosted_deployment() is False
    assert mcp_features.oauth_feature_flags() == {
        "upstream_oauth": True,
        "client_oauth": True,
        "k2_apps": True,
    }

    # Hosted defaults: all three OAuth flags default to off.
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    assert mcp_features.is_hosted_deployment() is True
    assert mcp_features.oauth_feature_flags() == {
        "upstream_oauth": False,
        "client_oauth": False,
        "k2_apps": False,
    }

    # Explicit environment overrides win on hosted.
    monkeypatch.setenv(mcp_features.UPSTREAM_OAUTH, "true")
    monkeypatch.setenv(mcp_features.K2_APPS, "1")
    assert mcp_features.upstream_oauth_enabled() is True
    assert mcp_features.client_oauth_enabled() is False
    assert mcp_features.k2_apps_enabled() is True


def test_platform_oauth_clients_from_file_and_env(monkeypatch, tmp_path):
    _clear_platform_oauth_env(monkeypatch)
    assert connector_oauth_readiness.load_platform_clients() == {}
    assert connector_oauth_readiness.platform_client_installed("github") is False
    missing_initial = connector_oauth_readiness.missing_preregistered_clients()
    assert "github" in missing_initial
    assert "slack" in missing_initial
    assert "gmail" in missing_initial
    assert {"discord", "x-twitter"} <= set(missing_initial)
    from agentcc.services import connector_oauth_clients

    assert (
        connector_oauth_clients.PREREGISTERED_PLATFORM_APPS
        == connector_oauth_readiness.PREREGISTERED_PLATFORM_APPS
    )

    clients_file = tmp_path / "oauth-clients.json"
    clients_file.write_text(
        json.dumps(
            {
                "github": {
                    "client_id": "gh-file-id",
                    "client_secret": "gh-file-secret",
                },
                "google": {
                    "client_id": "google-id",
                    "client_secret": "google-secret",
                },
                "incomplete": {"client_id": "missing-secret"},
            }
        ),
        encoding="utf-8",
    )
    clients_file.chmod(0o600)
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENTS_FILE", str(clients_file))
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_SLACK_ID", "slack-env-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_SLACK_SECRET", "slack-env-secret")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_ID", "gh-env-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_SECRET", "gh-env-secret")

    loaded = connector_oauth_readiness.load_platform_clients()
    assert set(loaded.keys()) == {"github", "google", "slack"}
    assert loaded["github"].client_id == "gh-env-id"
    assert loaded["github"].source == "env"
    assert "gh-env-secret" not in repr(loaded["github"])
    assert connector_oauth_readiness.platform_client_installed("slack") is True
    assert connector_oauth_readiness.platform_client_installed("incomplete") is False

    missing_after = connector_oauth_readiness.missing_preregistered_clients()
    assert "github" not in missing_after
    assert "slack" not in missing_after
    assert "gmail" not in missing_after
    assert "hubspot" in missing_after


def test_credential_plan_for_rest_preregistered_dcr_and_api_key(monkeypatch):
    _clear_platform_oauth_env(monkeypatch)

    rest_oauth = {
        "id": "futureagi-rest",
        "app": "quickbooks",
        "kind": "rest",
        "auth": {"kind": "oauth2"},
    }
    plan = _credential_plan(rest_oauth, app_id="quickbooks")
    assert plan["reason"] is None
    assert plan["oauth_readiness"] == "ready"
    assert plan["served"] is True
    assert plan.get("api_key_only", False) is False

    prereg = {
        "id": "remote",
        "app": "github",
        "kind": "vendor_mcp",
        "auth": {"kind": "oauth2", "oauth2": {"registration": ["preregistered"]}},
    }
    plan_missing = _credential_plan(prereg, app_id="github", upstream_oauth=True)
    assert plan_missing["state"] == "registration_required"
    assert plan_missing["oauth_readiness"] == "own_app_required"
    assert plan_missing["own_app"]["required"] is True

    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_ID", "gh-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_SECRET", "gh-secret")
    plan_installed = _credential_plan(prereg, app_id="github", upstream_oauth=True)
    assert plan_installed["state"] == "ready"
    assert plan_installed["oauth_readiness"] == "ready"
    assert plan_installed["own_app"]["required"] is False
    assert plan_installed["platform_client_installed"] is True

    plan_disabled = _credential_plan(prereg, app_id="github", upstream_oauth=False)
    assert plan_disabled["state"] == "disabled"
    assert plan_disabled["served"] is False

    dcr_provider = {
        "id": "mcp",
        "app": "linear",
        "kind": "vendor_mcp",
        "auth": {"kind": "oauth2", "oauth2": {"registration": ["dcr"]}},
    }
    plan_dcr = _credential_plan(dcr_provider, app_id="linear", upstream_oauth=True)
    assert plan_dcr["state"] == "ready"
    assert plan_dcr["oauth_readiness"] == "ready"

    api_key_provider = {
        "id": "futureagi-rest",
        "app": "jira",
        "kind": "rest",
        "auth": {"kind": "api_key"},
    }
    plan_key = _credential_plan(api_key_provider, app_id="jira")
    assert plan_key["mode"] == "api_key"
    assert plan_key["api_key_only"] is True


def test_shipped_catalog_oauth_readiness_and_filter_honesty(monkeypatch):
    """Load shipped catalog.json.gz via _load_catalog_bundle and verify OAuth honesty."""
    _clear_platform_oauth_env(monkeypatch)
    bundle = _load_catalog_bundle()
    apps = bundle["apps"]
    assert len(apps) > 1000
    by_id = {app["id"]: app for app in apps}

    rest_oauth_count = 0
    prereg_only_count = 0
    for app in apps:
        for prov in app.get("providers") or []:
            auth = prov.get("auth") or {}
            kind = str(
                auth.get("kind") if isinstance(auth, dict) else auth or ""
            ).lower()
            if kind in ("oauth", "oauth2", "mcp_oauth"):
                readiness = classify_oauth_readiness(prov)
                if is_rest_provider(prov):
                    rest_oauth_count += 1
                    if (
                        connector_k2.DECLARED_PILOTS.get(app["id"])
                        == prov.get("id")
                        == connector_k2.PROVIDER_ID
                    ):
                        assert readiness == "own_app_required", (
                            f"declared REST OAuth pilot {app['id']}/{prov.get('id')} must be own_app_required, got {readiness}"
                        )
                    else:
                        assert readiness == "oauth_not_built", (
                            f"REST OAuth2 provider {app['id']}/{prov.get('id')} must never be {readiness}"
                        )
                elif connector_oauth_readiness.requires_preregistered_client(prov):
                    prereg_only_count += 1
                    assert readiness == "own_app_required", (
                        f"Unregistered preregistered provider {app['id']}/{prov.get('id')} must be own_app_required, got {readiness}"
                    )

    assert rest_oauth_count >= 28
    assert prereg_only_count >= 25

    # Summary reports unregistered preregistered apps honestly as own_app_required.
    summary = summarize_catalog_counts(apps)
    assert summary["oauth_own_app_required"] >= 20
    assert summary["oauth_not_built"] >= 10

    # Key preregistered apps must not report ready without a platform client.
    for app_id in ("github", "slack", "hubspot", "salesforce", "gmail"):
        app = by_id[app_id]
        prereg_provs = [
            p
            for p in app["providers"]
            if connector_oauth_readiness.requires_preregistered_client(p)
            and not is_rest_provider(p)
        ]
        assert prereg_provs, f"Expected preregistered provider on {app_id}"
        for prov in prereg_provs:
            assert classify_oauth_readiness(prov) == "own_app_required"

    # Installing a platform client for github transitions github/remote to ready.
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_ID", "gh-platform-id")
    monkeypatch.setenv("AGENTCC_CONNECTOR_CLIENT_GITHUB_SECRET", "gh-platform-secret")
    refreshed = _load_catalog_bundle()
    github_refreshed = {a["id"]: a for a in refreshed["apps"]}["github"]
    remote_prov = next(p for p in github_refreshed["providers"] if p["id"] == "remote")
    assert classify_oauth_readiness(remote_prov) == "ready"
    _clear_platform_oauth_env(monkeypatch)

    # Shopify remains API-key-only; Jira and Confluence expose the official
    # Rovo MCP DCR provider while retaining their REST API-key fallback.
    shopify = by_id["shopify"]
    assert shopify["auth_mode"] == "api_key"
    assert shopify.get("api_key_only") is True
    assert shopify.get("auth_label") == "API key only"

    for app_id in ("jira", "confluence"):
        app = by_id[app_id]
        rovo = next(
            provider for provider in app["providers"] if provider["id"] == "rovo-mcp"
        )
        assert rovo["auth"]["kind"] == "oauth2"
        rest = next(
            provider
            for provider in app["providers"]
            if provider["id"] == "futureagi-rest"
        )
        assert rest["auth"]["kind"] == "api_key"

        dcr_enabled = enrich_app_one_click(app, upstream_oauth=True, dcr_enabled=True)
        assert dcr_enabled["one_click"] is True
        assert dcr_enabled["one_click_mode"] == "oauth_dcr"
        assert dcr_enabled["supports_one_click_oauth"] is True
        assert any(
            provider["id"] == "rovo-mcp" and provider.get("one_click_ready") is True
            for provider in dcr_enabled["providers"]
        )

        dcr_disabled = enrich_app_one_click(app, upstream_oauth=True, dcr_enabled=False)
        assert dcr_disabled["one_click"] is False
        assert dcr_disabled["one_click_mode"] is None
        assert any(
            provider["id"] == "futureagi-rest" and provider["auth"]["kind"] == "api_key"
            for provider in dcr_disabled["providers"]
        )

    # Declared REST OAuth pilots remain usable for BYO org OAuth without a platform client.
    quickbooks = by_id["quickbooks"]
    assert quickbooks.get("status") != "coming_soon"
    assert quickbooks["auth_mode"] == "oauth"
    assert quickbooks["oauth_readiness"] == "own_app_required"
    assert quickbooks.get("api_key_only", False) is False

    oauth_filtered = search_and_paginate_catalog(apps, auth_mode="oauth", limit=200)
    assert oauth_filtered["count"] > 0
    for item in oauth_filtered["results"]:
        assert item.get("oauth_readiness") != "oauth_not_built"
        assert item.get("unavailable_reason") != OAUTH_NOT_BUILT_REASON
        assert item["id"] != "quickbooks"


def test_catalog_api_auth_mode_oauth_excludes_oauth_not_built(monkeypatch):
    _clear_platform_oauth_env(monkeypatch)
    factory = APIRequestFactory()
    org = SimpleNamespace(id="org-oauth-test")
    user = SimpleNamespace(
        id="user-oauth-test",
        is_authenticated=True,
        get_membership_level=lambda _org: 1,
    )
    request = factory.get("/agentcc/connectors/catalog/?auth_mode=oauth&limit=200")
    request.organization = org
    request.workspace = None
    force_authenticate(request, user=user)

    with patch("agentcc.views.connector_catalog.AgentccOrgConfig") as mock_cfg:
        mock_cfg.objects.filter.return_value.only.return_value.first.return_value = None
        response = ConnectorCatalogListView.as_view()(request)

    assert response.status_code == 200
    data = response.data
    assert data["count"] > 0
    for item in data["results"]:
        assert item.get("oauth_readiness") != "oauth_not_built"
        assert item.get("unavailable_reason") != OAUTH_NOT_BUILT_REASON


def test_mcp_status_preserves_features_contract_and_hosted_client_oauth_default(
    monkeypatch,
):
    from agentcc.views.gateway import AgentccGatewayViewSet

    for var in (
        mcp_features.UPSTREAM_OAUTH,
        mcp_features.CLIENT_OAUTH,
        mcp_features.K2_APPS,
        "AGENTCC_DEPLOYMENT_PROFILE",
        "DEPLOYMENT_PROFILE",
        "FUTURE_AGI_HOSTED",
        "FUTUREAGI_CLOUD",
        "IS_HOSTED",
        "SELF_HOSTED",
        "AGENTCC_MCP_APPROVALS_ENABLED",
        "AGENTCC_MCP_CATALOG_ENABLED",
        "AGENTCC_MCP_CREDENTIAL_VAULT_ENABLED",
        "AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED",
        mcp_features.CLIENT_INSTALLS,
        mcp_features.TOOL_CALL_EXPLORER,
        mcp_features.TOOL_CALL_DOWNLOAD,
        "AGENTCC_SIEM_EXPORT_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)

    runtime = {"reason": "gateway_unreachable"}
    view = AgentccGatewayViewSet()
    fake_req = SimpleNamespace(
        user=SimpleNamespace(organization_id="org-1"),
        organization=SimpleNamespace(id="org-1"),
    )

    def _call_features():
        with (
            patch.object(view, "_current_org", return_value=fake_req.organization),
            patch("agentcc.views.gateway.AgentccOrgConfig") as mock_cfg,
            patch(
                "agentcc.views.gateway.probe_gateway_runtime_capabilities",
                return_value=runtime,
            ),
            patch(
                "agentcc.views.gateway.virtual_servers_enabled",
                return_value=True,
            ),
        ):
            mock_cfg.no_workspace_objects.filter.return_value.first.return_value = None
            resp = view.mcp_status(fake_req, pk="default")
        assert resp.status_code == 200
        return resp.data["result"]["features"]

    # Self-hosted default: every switch the console waits for is answered.
    self_hosted = {
        "approvals": True,
        "virtual_servers": True,
        "catalog": True,
        "credential_vault": True,
        "client_oauth": True,
        "upstream_oauth": True,
        "connector_oauth_callback_v2": True,
        "k2_apps": True,
        "client_installs": True,
        "tool_call_explorer": True,
        "tool_call_download": True,
        "siem_export": False,
    }
    assert _call_features() == self_hosted

    # Hosted profile defaults the OAuth and K2 switches to False while keeping the
    # same keys.
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    assert _call_features() == {
        **self_hosted,
        "client_oauth": False,
        "upstream_oauth": False,
        "k2_apps": False,
    }

    # Explicit override re-enables client_oauth on hosted.
    monkeypatch.setenv(mcp_features.CLIENT_OAUTH, "true")
    assert _call_features()["client_oauth"] is True

    # Back to self-hosted defaults so every switch below starts True.
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE")

    # Each switch follows the setting the server itself checks.
    for name, feature in (
        (mcp_features.UPSTREAM_OAUTH, "upstream_oauth"),
        (mcp_features.K2_APPS, "k2_apps"),
        (mcp_features.CATALOG, "catalog"),
        (mcp_features.CREDENTIAL_VAULT, "credential_vault"),
        (mcp_features.CLIENT_INSTALLS, "client_installs"),
        (mcp_features.TOOL_CALL_EXPLORER, "tool_call_explorer"),
        (mcp_features.TOOL_CALL_DOWNLOAD, "tool_call_download"),
    ):
        monkeypatch.setenv(name, "false")
        assert _call_features()[feature] is False, name
        monkeypatch.delenv(name)
    monkeypatch.setenv("AGENTCC_SIEM_EXPORT_ENABLED", "true")
    assert _call_features()["siem_export"] is True

    # A switch the gateway reports off is off for the console too.
    runtime["mcp_features_off"] = ["upstream_oauth", "catalog"]
    offered = _call_features()
    assert offered["upstream_oauth"] is False
    assert offered["catalog"] is False
    assert offered["client_oauth"] is True


def test_the_gateways_own_switches_are_read_from_its_config():
    from agentcc.services.gateway_runtime import probe_gateway_runtime_capabilities

    config = {
        "deployment_profile": "self-hosted",
        "mcp": {
            "enabled": True,
            "catalog_enabled": True,
            "upstream_oauth_enabled": False,
        },
    }
    client = SimpleNamespace(get_config=lambda: config)
    caps = probe_gateway_runtime_capabilities(client)
    assert caps["mcp_features_off"] == ["upstream_oauth"]
    # An older gateway reports none of them: nothing is taken as off.
    config["mcp"] = {"enabled": True}
    assert "mcp_features_off" not in probe_gateway_runtime_capabilities(client)


def test_lane_k_declared_rest_oauth_pilots_are_byo_ready_and_platform_one_click(
    monkeypatch,
):
    _clear_platform_oauth_env(monkeypatch)
    bundle = _load_catalog_bundle()
    by_id = {app["id"]: app for app in bundle["apps"]}
    apps = ("outreach", "quickbooks", "reddit", "salesloft", "zoho-crm", "zoho-desk")
    for app_id in apps:
        app = by_id[app_id]
        assert app.get("status") != "coming_soon", app_id
        provider = next(p for p in app["providers"] if p["id"] == "futureagi-rest")
        assert classify_oauth_readiness(provider) == "own_app_required", app_id
        assert provider["auth"]["oauth2"]["clientSources"] == ["org", "platform"]
        if app_id == "zoho-desk":
            from agentcc.services import connector_k2

            pilot = connector_k2.pilot({}, provider=provider)
            assert pilot is not None
            assert (
                dict(pilot.authorize_params)["scope"]
                == "Desk.tickets.ALL,Desk.contacts.READ"
            )

    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://agentcc-connectors:8090"
    )
    for app_id in apps:
        monkeypatch.setenv(
            "AGENTCC_CONNECTOR_CLIENT_" + app_id.upper().replace("-", "_") + "_ID",
            app_id + "-platform-id",
        )
        monkeypatch.setenv(
            "AGENTCC_CONNECTOR_CLIENT_" + app_id.upper().replace("-", "_") + "_SECRET",
            app_id + "-platform-secret",
        )
    refreshed = _load_catalog_bundle()
    by_id = {app["id"]: app for app in refreshed["enriched_apps"]}
    for app_id in apps:
        app = by_id[app_id]
        assert app["one_click"] is True, app_id
        assert app["one_click_mode"] == "oauth_platform", app_id
        provider = next(p for p in app["providers"] if p["id"] == "futureagi-rest")
        assert provider["connect"]["one_click_ready"] is True, app_id
        assert classify_oauth_readiness(provider) == "ready", app_id


def test_flagship_platform_oauth_readiness_with_and_without_clients(monkeypatch):
    _clear_platform_oauth_env(monkeypatch)
    bundle = _load_catalog_bundle()
    by_id = {app["id"]: app for app in bundle["apps"]}
    groups = {"youtube": "google", "linkedin": "linkedin", "spotify": "spotify"}
    for app_id, group in groups.items():
        provider = next(
            p for p in by_id[app_id]["providers"] if p.get("id") == "futureagi-rest"
        )
        assert (
            classify_one_click_mode(
                app_id,
                provider,
                rest_runtime_configured=True,
                upstream_oauth=True,
                k2_apps=True,
                clients={},
            )
            is None
        )
        installed = {
            group: connector_oauth_readiness.PlatformOAuthClient(
                group=group,
                client_id=f"{group}-platform-id",
                client_secret=f"{group}-platform-secret",
            )
        }
        assert (
            classify_one_click_mode(
                app_id,
                provider,
                rest_runtime_configured=True,
                upstream_oauth=True,
                k2_apps=True,
                clients=installed,
            )
            == "oauth_platform"
        )


def test_flagship_pilot_records_keep_platform_admission_and_pkce_contract(monkeypatch):
    bundle = _load_catalog_bundle()
    by_id = {app["id"]: app for app in bundle["apps"]}
    expected = {"youtube": True, "linkedin": False, "spotify": True}
    for app_id, pkce in expected.items():
        provider = next(
            p for p in by_id[app_id]["providers"] if p.get("id") == "futureagi-rest"
        )
        assert connector_k2.pilot({}, provider=provider).pkce is pkce
        assert connector_k2.gateway_admits(provider)


def test_pilot_provider_rejects_non_string_app_values_without_type_error(monkeypatch):
    declared_providers = set(connector_k2.DECLARED_PILOTS.values())
    providers = sorted(declared_providers | {connector_k2.PROVIDER_ID})
    for bad_app in (None, [], {}, 123):
        for provider_id in (*providers, None):
            record = {"app": bad_app, "id": provider_id}
            monkeypatch.setattr(
                connector_k2.connector_catalog,
                "provider_record",
                lambda _entry, r=record: r,
            )
            assert connector_k2.pilot_provider({"catalog_ref": "bad/ref"}) is False


def test_pilot_provider_accepts_pilot_groups_and_declared_pilots(monkeypatch):
    cases: list[tuple[str, str | None, bool]] = [
        ("gmail", connector_k2.PROVIDER_ID, True),
        ("youtube", connector_k2.PROVIDER_ID, True),
        ("discord", "oauth", True),
        ("linkedin", connector_k2.PROVIDER_ID, True),
        ("spotify", connector_k2.PROVIDER_ID, True),
        ("discord", connector_k2.PROVIDER_ID, False),
        ("unknown-app", connector_k2.PROVIDER_ID, False),
        ("unknown-app", "oauth", False),
        ("discord", None, False),
        ("gmail", None, False),
    ]
    for app_id, provider_id, expected in cases:
        record = {"app": app_id, "id": provider_id}
        monkeypatch.setattr(
            connector_k2.connector_catalog,
            "provider_record",
            lambda _entry, r=record: r,
        )
        assert connector_k2.pilot_provider({"catalog_ref": "test/ref"}) is expected
