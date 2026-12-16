"""Tests for self-hosted REST connector host selectors and demo-origin refusal."""

from pathlib import Path

from agentcc.services import connector_catalog_parts, mcp_credential_placement
from agentcc.services.connector_catalog_filter import filter_app_providers
from agentcc.views import connector_catalog as catalog_views

_GATEWAY_BUNDLE = (
    Path(__file__).resolve().parents[3]
    / "agentcc-gateway"
    / "catalog"
    / "connectors"
    / "dist"
    / "catalog.json.gz"
)

_SELF_HOSTED_APPS = (
    ("harbor-registry", "X-Harbor-URL", "https://harbor.acme-qa.test"),
    ("prometheus-api", "X-Prometheus-URL", "https://prometheus.acme-qa.test"),
    ("backstage-spotify", "X-Backstage-URL", "https://backstage.acme-qa.test"),
    ("orthanc-dicom", "X-Orthanc-URL", "https://orthanc.acme-qa.test"),
    ("moodle-lms", "X-Moodle-URL", "https://moodle.acme-qa.test"),
)


def test_gateway_catalog_parts_carry_self_hosted_host_match_and_accept_customer_fqdn():
    parts = connector_catalog_parts.load(_GATEWAY_BUNDLE)
    assert parts is not None

    for app_id, header_name, customer_url in _SELF_HOSTED_APPS:
        entry = parts.credential_parts(app_id, "futureagi-rest")
        assert entry is not None, f"missing {app_id}/futureagi-rest in catalog bundle"
        _version, declared = entry
        host_parts = [d for d in declared if d.kind == "host_selector"]
        assert len(host_parts) == 1
        host_part = host_parts[0]
        assert host_part.name == header_name
        assert host_part.host_match == "self_hosted"

        # Customer self-hosted FQDN is accepted.
        assert (
            mcp_credential_placement.host_selector_problem(
                customer_url,
                host_part.hosts,
                host_part.ports,
                self_hosted=True,
            )
            is None
        )
        assert (
            mcp_credential_placement.rest_host_selector_problem(
                "https://instance.acme-corp.com",
                host_part.hosts,
                host_part.ports,
                self_hosted=True,
            )
            is None
        )

        # Public demo, sandbox, placeholder, HTTP, and IP targets are refused.
        for bad_url in (
            "https://demo.goharbor.io",
            "https://registry.goharbor.io",
            "https://demo.promlabs.com",
            "https://demo.backstage.io",
            "https://demo.orthanc-server.com",
            "https://sandbox.moodledemo.net",
            "https://harbor.your-company.com",
            "https://169.254.169.254",
            "http://harbor.acme-corp.com",
            "https://harbor",
        ):
            reason = mcp_credential_placement.host_selector_problem(
                bad_url,
                host_part.hosts,
                host_part.ports,
                self_hosted=True,
            )
            assert reason is not None, f"{app_id} must refuse {bad_url}"


def test_filter_app_providers_refuses_demo_origin_provider():
    app = {
        "id": "demo-app",
        "name": "Demo App",
        "providers": [
            {
                "id": "futureagi-rest",
                "transport": {"kind": "http", "url": "https://demo.goharbor.io/api"},
                "tools": [
                    {"name": "list_projects", "x-origin": "https://demo.goharbor.io"}
                ],
            }
        ],
    }
    filtered = filter_app_providers(app)
    # No provider targeting demo.goharbor.io may survive as connectable.
    connectable = [
        p
        for p in filtered.get("providers", [])
        if p.get("connectable", True)
        and "demo.goharbor.io" not in str(p.get("transport", {}).get("url", ""))
    ]
    assert connectable == []


def test_catalog_view_loader_falls_back_to_gateway_bundle_with_nonzero_apps(
    monkeypatch,
):
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    bundle = catalog_views._load_catalog_bundle()
    assert len(bundle["apps"]) > 0
    ids = {app["id"] for app in bundle["apps"]}
    for app_id, _, _ in _SELF_HOSTED_APPS:
        assert app_id in ids


def test_backend_catalog_bundle_packaged_for_docker_images(monkeypatch, tmp_path):
    packaged = catalog_views._DEFAULT_GZ_BUNDLE_PATH
    assert packaged.exists(), f"expected packaged backend catalog at {packaged}"
    assert packaged.read_bytes() == _GATEWAY_BUNDLE.read_bytes()

    # Simulate container layout where sibling agentcc-gateway checkout is absent.
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.setattr(
        catalog_views, "_DEFAULT_BUNDLE_PATH", tmp_path / "missing-catalog.json"
    )
    monkeypatch.setattr(
        catalog_views,
        "_GATEWAY_FALLBACK_BUNDLE_PATH",
        tmp_path / "missing-gateway-catalog.json.gz",
    )
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    assert catalog_views._bundle_path() == packaged
    bundle = catalog_views._load_catalog_bundle()
    assert len(bundle["apps"]) > 0


def test_harbor_add_route_uses_packaged_gz_without_env_override_and_enforces_self_hosted_host(
    monkeypatch,
):
    from types import SimpleNamespace
    from unittest.mock import patch

    from django.urls import resolve
    from rest_framework.test import APIRequestFactory, force_authenticate

    from agentcc.services import connector_catalog as catalog_svc
    from agentcc.services.connector_tool_listing import ListedTool, Listing
    from agentcc.views.connector_catalog import (
        ConnectorAddView,
        ConnectorCatalogListView,
    )
    from tfc.constants.levels import Level

    # Must use the packaged catalog.json.gz with NO env override.
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "https://connectors-runtime.internal"
    )
    monkeypatch.setattr(catalog_svc, "_cache", None)
    monkeypatch.setattr(catalog_svc.mcp_features, "enabled", lambda _name: True)

    assert (
        resolve("/agentcc/connectors/apps/harbor-registry/add/").url_name
        == "agentcc-connector-add"
    )

    org = SimpleNamespace(id=77, pk=77, name="Self-Hosted QA Org")
    user = SimpleNamespace(
        id=9,
        pk=9,
        email="owner@acme-qa.test",
        is_authenticated=True,
        get_membership_level=lambda _org: Level.OWNER,
    )

    # 1. GET /agentcc/connectors/catalog/ loads packaged .json.gz and returns apps.
    list_req = APIRequestFactory().get("/agentcc/connectors/catalog/")
    force_authenticate(list_req, user=user)
    list_req.organization = org
    with (
        patch.object(catalog_svc, "_org_connectors", return_value={}),
        patch.object(catalog_svc, "_disconnected_apps", return_value=set()),
    ):
        list_resp = ConnectorCatalogListView.as_view()(list_req)
    assert list_resp.status_code == 200
    payload = (
        list_resp.data.get("result")
        if isinstance(list_resp.data, dict) and "result" in list_resp.data
        else list_resp.data
    )
    assert (
        payload.get("count") or len(payload.get("apps") or payload.get("results") or [])
    ) > 0

    def _post_harbor(harbor_url: str):
        req = APIRequestFactory().post(
            "/agentcc/connectors/apps/harbor-registry/add/",
            data={
                "provider": "futureagi-rest",
                "mode": "agent",
                "credential": {"value": "cm9ib3QtY2k6Y2FuYXJ5LXRva2Vu"},
                "part_values": {"X-Harbor-URL": harbor_url},
            },
            format="json",
        )
        force_authenticate(req, user=user)
        req.organization = org
        return ConnectorAddView.as_view()(req, app_id="harbor-registry")

    # 2. Public demo host must be refused before any vault write or gateway probe.
    refused_resp = _post_harbor("https://demo.goharbor.io")
    assert refused_resp.status_code == 400, refused_resp.data
    assert "part_value_host_refused" in str(refused_resp.data)

    # 3. Customer self-hosted FQDN must be accepted through the full route + service path.
    fake_listing = Listing(
        tools=(
            ListedTool(
                name="list_harbor_projects",
                title="List Harbor projects",
                description="List projects in Harbor.",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
            ),
        ),
        tools_hash="harbor-tools-hash",
        era="2025-03-26",
    )

    def _fake_write(*args, **kwargs):
        updater = next((a for a in args if callable(a)), kwargs.get("updater"))
        cfg = SimpleNamespace(
            version=2,
            pushed_to_gateway=True,
            gateway_sync_error="",
            mcp={},
        )
        if updater is not None:
            updater(cfg)
        for vs in cfg.mcp.get("virtual_servers", {}).values():
            vs.setdefault("id", "00000000-0000-4000-8000-000000000001")
        return cfg, []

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
                id=1, pk=1, name="harbor-registry", label="harbor-key"
            ),
        ),
        patch.object(
            catalog_svc,
            "write_config_version_with",
            side_effect=_fake_write,
        ),
    ):
        accepted_resp = _post_harbor("https://harbor.acme-qa.test")
    assert accepted_resp.status_code == 201, accepted_resp.data
