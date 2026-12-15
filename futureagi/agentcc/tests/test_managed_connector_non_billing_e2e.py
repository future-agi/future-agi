"""Non-billing control-plane & vendor-credential grant tests for managed connectors."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services import connector_catalog as catalog_svc
from agentcc.services import managed_connector_catalog as managed_svc
from agentcc.services.connector_tool_listing import ListedTool, Listing
from agentcc.views.connector_catalog import ConnectorAddView
from tfc.constants.levels import Level


def test_managed_connector_readiness_strictly_gated_on_platform_key(monkeypatch):
    monkeypatch.delenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", raising=False)
    with patch(
        "agentcc.models.managed_upstream_key.AgentccManagedUpstreamKey.objects"
    ) as mock_qs:
        mock_qs.filter.return_value.order_by.return_value.first.return_value = None
        secret, source = managed_svc.resolve_platform_vendor_key("brave-search")
        assert secret is None
        assert source == "unconfigured"

    monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", "bsa-platform-test-key")
    with patch(
        "agentcc.models.managed_upstream_key.AgentccManagedUpstreamKey.objects"
    ) as mock_qs:
        mock_qs.filter.return_value.order_by.return_value.first.return_value = None
        secret, source = managed_svc.resolve_platform_vendor_key("brave-search")
        assert secret == "bsa-platform-test-key"
        assert source == "env"


def test_managed_connector_add_and_internal_credential_grant_routes(monkeypatch):
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "https://connectors-runtime.internal"
    )
    monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", "bsa-platform-test-key")
    monkeypatch.setattr(catalog_svc, "_cache", None)
    monkeypatch.setattr(catalog_svc.mcp_features, "enabled", lambda _name: True)

    assert (
        resolve("/agentcc/connectors/apps/brave-search/add/").url_name
        == "agentcc-connector-add"
    )
    cred_match = resolve("/agentcc/mcp/vendors/internal/credential/")
    assert cred_match.url_name is not None

    org = SimpleNamespace(id=80, pk=80, name="Managed Connector QA Org")
    user = SimpleNamespace(
        id=12,
        pk=12,
        email="owner@acme-qa.test",
        is_authenticated=True,
        get_membership_level=lambda _org: Level.OWNER,
    )

    fake_listing = Listing(
        tools=(
            ListedTool(
                name="web_search",
                title="Web search",
                description="Search the web.",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
            ),
        ),
        tools_hash="brave-managed-hash",
        era="2025-03-26",
    )

    def _fake_write(*args, **kwargs):
        updater = next((a for a in args if callable(a)), kwargs.get("updater"))
        cfg = SimpleNamespace(
            version=4,
            pushed_to_gateway=True,
            gateway_sync_error="",
            mcp={},
        )
        if updater is not None:
            updater(cfg)
        for vs in cfg.mcp.get("virtual_servers", {}).values():
            vs.setdefault("id", "00000000-0000-4000-8000-000000000003")
        return cfg, []

    req = APIRequestFactory().post(
        "/agentcc/connectors/apps/brave-search/add/",
        data={"provider": "managed", "mode": "agent"},
        format="json",
    )
    force_authenticate(req, user=user)
    req.organization = org

    with (
        patch.object(catalog_svc, "_active_mcp", return_value={}),
        patch.object(catalog_svc, "mcp_turn_on", return_value=False),
        patch.object(catalog_svc, "_listing", return_value=fake_listing),
        patch.object(catalog_svc, "is_gateway_synced", return_value=True),
        patch.object(
            catalog_svc.mcp_credentials, "revoke_server_credentials", return_value=0
        ),
        patch.object(
            catalog_svc.mcp_credentials,
            "store",
            return_value=SimpleNamespace(
                id=2, pk=2, name="brave-search", label="brave-key"
            ),
        ),
        patch.object(catalog_svc, "write_config_version_with", side_effect=_fake_write),
        patch(
            "agentcc.models.managed_upstream_key.AgentccManagedUpstreamKey.objects"
        ) as mock_qs,
    ):
        mock_qs.filter.return_value.order_by.return_value.first.return_value = None
        resp = ConnectorAddView.as_view()(req, app_id="brave-search")

    assert resp.status_code in (200, 201), (
        f"brave-search managed add failed: {resp.status_code} {resp.data}"
    )


def test_internal_vendor_credential_endpoint_real_vault_and_503(
    client, organization, monkeypatch
):
    """Real Django HTTP + Postgres test for /agentcc/mcp/vendors/internal/credential/
    with futureagi_managed: vault decryption, env fallback, and fail-closed 503 even
    when third-party vendor brokers (pipedream/composio) are off."""
    from agentcc.models.managed_upstream_key import AgentccManagedUpstreamKey
    from agentcc.services import managed_connector_catalog as _mc
    from agentcc.services.credential_manager import encrypt_token

    secret = "internal-mcp-shared-secret-test-0001"
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", secret)
    monkeypatch.delenv("AGENTCC_MCP_VENDOR_SECRET", raising=False)
    monkeypatch.delenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", raising=False)

    # 1. Missing both vault and env -> HTTP 503 vendor_key_not_configured (not 404 from third-party vendor gate).
    r_missing = client.post(
        "/agentcc/mcp/vendors/internal/credential/",
        data={"vendor": "futureagi_managed", "app_id": "brave-search"},
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=secret,
    )
    assert r_missing.status_code == 503, r_missing.content
    assert r_missing.json()["error"] == "vendor_key_not_configured"

    # 2. Bad/missing internal header -> 401 unauthorized
    r_unauth = client.post(
        "/agentcc/mcp/vendors/internal/credential/",
        data={"vendor": "futureagi_managed", "app_id": "brave-search"},
        content_type="application/json",
    )
    assert r_unauth.status_code == 401

    # 3. Vault-backed AgentccManagedUpstreamKey -> HTTP 200 with decrypted key
    row = AgentccManagedUpstreamKey.objects.create(
        organization=organization,
        key_hash="kh-brave-vault-test",
        provider_id=_mc.managed_provider_slot("brave-search"),
        encrypted_key=encrypt_token("bsa-vault-secret-value-999"),
        status=AgentccManagedUpstreamKey.Status.ACTIVE,
    )
    r_vault = client.post(
        "/agentcc/mcp/vendors/internal/credential/",
        data={
            "vendor": "futureagi_managed",
            "app_id": "brave-search",
            "org_id": str(organization.id),
        },
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=secret,
    )
    assert r_vault.status_code == 200, r_vault.content
    body_vault = r_vault.json()
    assert body_vault["vendor"] == "futureagi_managed"
    assert body_vault["app_id"] == "brave-search"
    assert body_vault["api_key"] == "bsa-vault-secret-value-999"
    assert body_vault["source"] == "vault"

    # 4. Revoked vault row falls back to env key cleanly
    row.status = AgentccManagedUpstreamKey.Status.REVOKED
    row.save(update_fields=["status"])
    monkeypatch.setenv("MANAGED_VENDOR_KEY_BRAVE_SEARCH", "bsa-env-fallback-value-111")
    r_env = client.post(
        "/agentcc/mcp/vendors/internal/credential/",
        data={"vendor": "futureagi_managed", "app_id": "brave-search"},
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=secret,
    )
    assert r_env.status_code == 200, r_env.content
    assert r_env.json()["api_key"] == "bsa-env-fallback-value-111"
    assert r_env.json()["source"] == "env"
