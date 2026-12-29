"""A new self-hosted organization sees the Omega products in /api/capabilities/.

The sidebar's Agent infrastructure group and the Omega routes read
``omega_<product>`` from this endpoint (frontend sections/omega/shell/rollout.js).
With the self-hosted default admission seeded (omega_rollout.service
seed_selfhost_defaults), a fresh org is admitted to Studio, Deployments,
Sandboxes and Hub; with the operator's opt-out the products stay dark and say
why (PRODUCT_NOT_ADMITTED).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from omega_rollout.service import seed_selfhost_defaults
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.capabilities.registry import FEATURE_REGISTRY
from tfc.capabilities.views import CapabilitiesView
from tfc.licensing.types import DenialReason, DeploymentFlavor, DeploymentLocation

preserve_capability_service = capability_testing.preserve_capability_service
pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("preserve_capability_service"),
]

SELF_HOSTED_OMEGA_PRODUCTS = (
    "omega_studio_tab",
    "omega_deployments",
    "omega_sandboxes",
    "omega_hub",
)


def _configure_self_hosted_oss() -> None:
    service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=None,
    )


def _features_for(organization) -> dict:
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)
    request.organization = organization
    response = CapabilitiesView().get(request)
    assert response.status_code == 200
    return response.data["features"]


def test_the_registry_lists_every_omega_product():
    for feature_id in (*SELF_HOSTED_OMEGA_PRODUCTS, "omega_console"):
        product = feature_id.removeprefix("omega_")
        assert FEATURE_REGISTRY[feature_id].rollout_product == product


def test_a_fresh_self_hosted_org_is_admitted_to_the_omega_products(monkeypatch):
    monkeypatch.delenv("OMEGA_SELFHOST_DEFAULT_ADMIT", raising=False)
    _configure_self_hosted_oss()
    seed_selfhost_defaults()
    organization = Organization.objects.create(name="Fresh self-hosted org")

    features = _features_for(organization)

    for feature_id in SELF_HOSTED_OMEGA_PRODUCTS:
        assert features[feature_id]["allowed"] is True, features[feature_id]


def test_the_self_hosted_opt_out_keeps_the_omega_products_dark(monkeypatch):
    monkeypatch.setenv("OMEGA_SELFHOST_DEFAULT_ADMIT", "false")
    _configure_self_hosted_oss()
    assert seed_selfhost_defaults() == []
    organization = Organization.objects.create(name="Opted-out self-hosted org")

    features = _features_for(organization)

    for feature_id in SELF_HOSTED_OMEGA_PRODUCTS:
        assert features[feature_id]["allowed"] is False
        assert (
            features[feature_id]["reason_code"]
            == DenialReason.PRODUCT_NOT_ADMITTED.value
        )


def test_check_or_raise_passes_a_workspace_only_when_one_is_given(monkeypatch):
    """Existing callers (jev_models, optimization, ...) still call
    check(feature_id, org_id=...) exactly; the workspace goes through only when
    a caller names one."""
    calls = []

    def check(feature_id, **options):
        calls.append((feature_id, options))
        return service.CapabilityDecision(allowed=True, feature_id=feature_id)

    monkeypatch.setattr(service, "check", check)

    service.check_or_raise("jev_models", org_id="org-a")
    service.check_or_raise("omega_hub", org_id="org-a", workspace_id="ws-1")

    assert calls == [
        ("jev_models", {"org_id": "org-a"}),
        ("omega_hub", {"org_id": "org-a", "workspace_id": "ws-1"}),
    ]
