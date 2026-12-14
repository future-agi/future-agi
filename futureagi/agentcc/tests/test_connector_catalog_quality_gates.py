"""Catalog quality, spec hygiene, dead-host, and self-hosted admission gate tests."""

from __future__ import annotations

from types import SimpleNamespace

from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services import connector_catalog as catalog_svc
from agentcc.services.connector_catalog_filter import (
    SUNSET_REASON,
    UNVALIDATED_REST_SPEC_REASON,
    filter_app_providers,
    is_unvalidated_rest_provider,
    search_and_paginate_catalog,
)
from agentcc.views.connector_catalog import ConnectorAddView
from tfc.constants.levels import Level


def test_unvalidated_rest_provider_filtered_in_catalog_and_refused_by_planner():
    synthetic_app = {
        "id": "template-vendor",
        "name": "Template Vendor",
        "status": "available",
        "providers": [
            {
                "id": "futureagi-rest",
                "kind": "rest",
                "tier": "listed",
                "upstream": {"spec": {"url": "https://developers.template-vendor.io/"}},
                "tools": [
                    {"name": "list_records", "title": "List Vendor vendor records"},
                ],
            }
        ],
    }
    assert is_unvalidated_rest_provider(synthetic_app["providers"][0]) is True

    normalized = filter_app_providers(synthetic_app)
    assert normalized["status"] == "coming_soon"
    assert normalized["default_provider"] is None
    assert normalized["unavailable_reason"] == UNVALIDATED_REST_SPEC_REASON

    page = search_and_paginate_catalog([synthetic_app], include_unreachable=False)
    assert page["results"] == []

    # Planner _rest_url also refuses unvalidated REST providers even when runtime URL is set.
    plan = catalog_svc._rest_url(
        {"id": "template-vendor", "lifecycle": {"status": "active"}},
        {
            "id": "futureagi-rest",
            "kind": "rest",
            "quality": {"tier": "listed"},
            "lifecycle": {"status": "active"},
            "upstream": {"spec": {"url": "https://developers.template-vendor.io/"}},
            "tools": {
                "items": [
                    {"name": "list_records", "title": "List Vendor vendor records"},
                ]
            },
        },
    )
    assert isinstance(plan, catalog_svc.Unavailable)
    assert plan.code == catalog_svc.KIND_NOT_SERVED


def test_abacum_and_dead_and_unfixed_self_hosted_apps_are_sunset_and_unaddable(
    monkeypatch,
):
    monkeypatch.delenv("AGENTCC_CONNECTOR_CATALOG_PATH", raising=False)
    monkeypatch.setenv(
        "AGENTCC_CONNECTORS_RUNTIME_URL", "https://connectors-runtime.internal"
    )
    monkeypatch.setattr(catalog_svc, "_cache", None)
    monkeypatch.setattr(catalog_svc.mcp_features, "enabled", lambda _name: True)
    monkeypatch.setattr(ConnectorAddView, "get_throttles", lambda self: [])

    bundle = catalog_svc.load_bundle()
    org = SimpleNamespace(id=79, pk=79, name="Quality Gate Org")
    user = SimpleNamespace(
        id=11,
        pk=11,
        email="owner@acme-qa.test",
        is_authenticated=True,
        get_membership_level=lambda _org: Level.OWNER,
    )

    hidden_slugs = (
        "abacum",
        "woodpecker-ci",
        "woodpecker",
        "gerrit-code-review",
        "jfrog-artifactory",
        "yokoy",
        "wolfram-alpha",
        "dashlane-business",
        "bugcrowd",
        "adobe-workfront",
    )
    for slug in hidden_slugs:
        entry = bundle.apps.get(slug)
        assert entry is not None, f"missing app {slug}"
        prov_record = bundle.providers.get((slug, entry.default_provider))
        assert prov_record is not None
        assert (prov_record.get("lifecycle") or {}).get("status") == "sunset", (
            f"{slug}/{entry.default_provider} should be sunset"
        )
        plan = entry.plans.get(entry.default_provider)
        assert isinstance(plan, catalog_svc.Unavailable)
        assert plan.code == catalog_svc.SUNSET

        filtered = filter_app_providers(
            {"id": slug, "name": slug, "providers": [prov_record]}
        )
        assert filtered["status"] == "coming_soon"
        assert filtered["unavailable_reason"] == SUNSET_REASON

        req = APIRequestFactory().post(
            f"/agentcc/connectors/apps/{slug}/add/",
            data={"provider": entry.default_provider, "mode": "agent"},
            format="json",
        )
        force_authenticate(req, user=user)
        req.organization = org
        resp = ConnectorAddView.as_view()(req, app_id=slug)
        assert resp.status_code in (400, 404, 409), (
            f"sunset app {slug} should be refused on add, got {resp.status_code} {resp.data}"
        )


def test_shipped_django_bundle_has_zero_active_unvalidated_rest_providers():
    bundle = catalog_svc.load_bundle()
    active_rest = 0
    for (app_id, prov_id), prov in bundle.providers.items():
        if prov.get("kind") != "rest":
            continue
        status = (prov.get("lifecycle") or {}).get("status", "active")
        if status in ("sunset", "test"):
            continue
        active_rest += 1
        assert prov.get("hostKind") in ("vendor_saas", "self_hosted"), (
            f"{app_id}/{prov_id} missing hostKind"
        )
        assert not is_unvalidated_rest_provider(prov), (
            f"active REST provider {app_id}/{prov_id} failed unvalidated check"
        )
    assert active_rest >= 40
