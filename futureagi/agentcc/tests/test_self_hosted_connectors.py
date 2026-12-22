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
    ("akeneo", "X-Akeneo-URL", "https://akeneo.acme-qa.test"),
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


# Self-managed products customers run on their own domains: a
# WooCommerce store, a Ghost blog, a Metabase or an Elasticsearch cluster.
_SELF_MANAGED_TENANT_APPS = (
    (
        "woocommerce",
        "X-WooCommerce-Store-URL",
        ("https://shop.acme-goods.com", "https://store.acme-goods.co.uk"),
        "https://your-store.woocommerce.com",
    ),
    (
        "ghost-cms",
        "X-Ghost-Site-URL",
        ("https://blog.acme-corp.com", "https://acme.ghost.io"),
        "https://your-publication.ghost.io",
    ),
    (
        "metabase",
        "X-Metabase-URL",
        ("https://bi.acme-corp.com", "https://acme.metabaseapp.com"),
        "https://your-workspace.metabaseapp.com",
    ),
    (
        "elasticsearch",
        "X-Elasticsearch-URL",
        ("https://es.acme-corp.com", "https://cluster1.es.io"),
        "https://your-cluster.es.io",
    ),
)


def _bundles():
    return (
        ("django copy", catalog_views._DEFAULT_GZ_BUNDLE_PATH),
        ("gateway bundle", _GATEWAY_BUNDLE),
    )


def _catalog_secret_problem(parts, app_id, version, declared, part_values):
    secret_part = next(d for d in declared if d.secret)
    secret = {
        "type": "api_key",
        "in": "header",
        "name": secret_part.name,
        "value": "tok-12345",
    }
    return mcp_credential_placement.check_catalog_secret(
        f"https://connectors.example.com/{app_id}/mcp",
        secret,
        "",
        f"{app_id}/futureagi-rest@{version}",
        parts,
        part_values=part_values,
    )


def test_self_managed_tenant_apps_accept_a_customer_domain_in_both_bundles():
    for label, bundle in _bundles():
        parts = connector_catalog_parts.load(bundle)
        assert parts is not None, f"{label} did not load"
        for app_id, header_name, good_urls, _placeholder in _SELF_MANAGED_TENANT_APPS:
            entry = parts.credential_parts(app_id, "futureagi-rest")
            assert entry is not None, f"{label}: missing {app_id}/futureagi-rest"
            version, declared = entry
            host_parts = [d for d in declared if d.kind == "host_selector"]
            assert [d.name for d in host_parts] == [header_name], (label, app_id)
            assert host_parts[0].host_match == "self_hosted", (
                f"{label}: {app_id} must accept the customer's own domain"
            )
            for url in good_urls:
                problem = _catalog_secret_problem(
                    parts, app_id, version, declared, {header_name: url}
                )
                assert problem is None, (label, app_id, url, problem)


def test_self_managed_tenant_apps_refuse_demo_ip_and_malformed_hosts():
    parts = connector_catalog_parts.load(catalog_views._DEFAULT_GZ_BUNDLE_PATH)
    assert parts is not None
    for app_id, header_name, good_urls, placeholder in _SELF_MANAGED_TENANT_APPS:
        version, declared = parts.credential_parts(app_id, "futureagi-rest")
        customer = good_urls[0]
        for bad in (
            placeholder,
            "https://169.254.169.254",
            "https://10.0.0.1",
            "https://127.0.0.1",
            customer.replace("https://", "http://"),
            customer + "/path?x=1",
            "https://intranet",
            "https://demo.goharbor.io",
        ):
            problem = _catalog_secret_problem(
                parts, app_id, version, declared, {header_name: bad}
            )
            assert problem is not None, f"{app_id} must refuse {bad}"
            assert problem[0] == mcp_credential_placement.PART_VALUES_FIELD
        # The tenant URL is required: an add without it is refused.
        problem = _catalog_secret_problem(parts, app_id, version, declared, {})
        assert problem is not None and problem[0] == "part_values", app_id


def test_catalog_api_keeps_self_managed_apps_connectable_with_their_url_field(
    monkeypatch,
):
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    apps = {app["id"]: app for app in catalog_views._load_catalog_bundle()["apps"]}
    for app_id, header_name, _good_urls, _placeholder in _SELF_MANAGED_TENANT_APPS:
        app = apps[app_id]
        assert not app.get("unavailable_reason"), (
            app_id,
            app.get("unavailable_reason"),
        )
        provider = next(p for p in app["providers"] if p["id"] == "futureagi-rest")
        parts = provider["auth"]["credentialParts"]
        url_part = next(part for part in parts if part["name"] == header_name)
        assert url_part["kind"] == "host_selector"
        assert url_part["hostMatch"] == "self_hosted", app_id
        assert url_part["source"] == "customer"


_TEMPLATE_SUNSET_APPS = (
    "akeneo",
    "backstage-spotify",
    "harbor-registry",
    "moodle-lms",
    "orthanc-dicom",
    "prometheus-api",
)


def test_six_template_rest_apps_are_sunset_and_not_active_in_catalog(monkeypatch):
    import gzip
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    from rest_framework.test import APIRequestFactory, force_authenticate

    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.delenv("AGENTCC_REST_RUNTIME_CONFIGURED", raising=False)
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "http://connectors-runtime:8090"
    )
    monkeypatch.setattr(catalog_views, "_CACHED_KEY", None)
    monkeypatch.setattr(catalog_views, "_CACHED_BUNDLE", None)

    raw_bundle = json.loads(
        gzip.decompress(catalog_views._DEFAULT_GZ_BUNDLE_PATH.read_bytes())
    )
    apps_by_id = {app["id"]: app for app in raw_bundle.get("apps", [])}
    for app_id in _TEMPLATE_SUNSET_APPS:
        assert app_id in apps_by_id, f"missing {app_id} in shipped catalog bundle"
        assert apps_by_id[app_id].get("lifecycle", {}).get("status") == "sunset", (
            app_id,
            apps_by_id[app_id].get("lifecycle"),
        )

    factory = APIRequestFactory()
    org = SimpleNamespace(id="org-template-sunset-regression")
    user = SimpleNamespace(
        is_authenticated=True,
        id="user-template-sunset",
        get_membership_level=lambda _org: 10,
        can_access_organization=lambda _org: True,
    )

    with patch(
        "agentcc.views.connector_catalog._connected_app_ids", return_value=set()
    ):
        for app_id in _TEMPLATE_SUNSET_APPS:
            req = factory.get(f"/agentcc/connectors/catalog/{app_id}/")
            force_authenticate(req, user=user)
            req.organization = org
            resp = catalog_views.ConnectorCatalogAppView.as_view()(req, app_id=app_id)
            assert resp.status_code == 404, (app_id, resp.status_code, resp.data)

        for app_id in _TEMPLATE_SUNSET_APPS:
            list_req = factory.get("/agentcc/connectors/catalog/", {"q": app_id})
            force_authenticate(list_req, user=user)
            list_req.organization = org
            list_resp = catalog_views.ConnectorCatalogListView.as_view()(list_req)
            assert list_resp.status_code == 200, (
                app_id,
                list_resp.status_code,
                list_resp.data,
            )
            active_ids = {item["id"] for item in list_resp.data["results"]}
            assert app_id not in active_ids, (
                f"sunset template app {app_id} leaked into active catalog"
            )

        # Non-template connectors remain active.
        for active_app_id in ("github", "slack", "stripe"):
            req = factory.get(f"/agentcc/connectors/catalog/{active_app_id}/")
            force_authenticate(req, user=user)
            req.organization = org
            resp = catalog_views.ConnectorCatalogAppView.as_view()(
                req, app_id=active_app_id
            )
            assert resp.status_code == 200, (active_app_id, resp.status_code, resp.data)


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
