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


def test_self_hosted_selector_blocks_shared_project_hosts():
    for bad_url in (
        "https://ci.jenkins.io",
        "https://meta.discourse.org",
        "https://dev.coder.com",
        "https://codeberg.org",
        "https://try.access.worldpay.com",
        "https://ci.woodpecker-ci.org",
        "https://gerrit-review.googlesource.com",
    ):
        reason = mcp_credential_placement.host_selector_problem(
            bad_url,
            (),
            (),
            self_hosted=True,
        )
        assert reason is not None, f"expected refusal for {bad_url}"

    assert (
        mcp_credential_placement.host_selector_problem(
            "https://ci.acme-corp.test",
            (),
            (),
            self_hosted=True,
        )
        is None
    )
