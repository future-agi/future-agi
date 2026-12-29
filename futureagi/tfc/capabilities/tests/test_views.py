from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib import reload
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import Resolver404, clear_url_caches, resolve
from rest_framework.test import APIRequestFactory

from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.capabilities.contracts import CapabilitiesResponseSerializer
from tfc.capabilities.views import CapabilitiesView
from tfc.licensing.types import (
    DeploymentFlavor,
    DeploymentLocation,
    LicenseSnapshot,
    LicenseState,
    LicenseType,
)

preserve_capability_service = capability_testing.preserve_capability_service


class _FakeResolver:
    def __init__(self, snapshot: LicenseSnapshot):
        self._snapshot = snapshot

    def get_snapshot(self) -> LicenseSnapshot:
        return self._snapshot


@pytest.fixture
def active_license(preserve_capability_service):
    snapshot = LicenseSnapshot(
        state=LicenseState.ACTIVE,
        license_type=LicenseType.PRODUCTION,
        license_id="lic_view",
        issued_to="View Corp",
        band="business",
        features=frozenset({"voice_sim"}),
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=_FakeResolver(snapshot),
    )


def test_capabilities_view_handles_missing_organization_for_staff_user(active_license):
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=True)

    response = CapabilitiesView().get(request)

    assert response.status_code == 200
    assert response.data["deployment_flavor"] == "self_hosted_ee_image"
    assert response.data["display_mode"] == "enterprise"
    assert response.data["license"]["issued_to"] == "View Corp"


@pytest.mark.parametrize(
    ("at_the_start", "grace_days", "now", "display_mode"),
    [
        (LicenseState.ACTIVE, 30, "grace", "enterprise"),
        (LicenseState.ACTIVE, 0, "expired", "oss_locked"),
        (LicenseState.GRACE, 1, "expired", "oss_locked"),
        (LicenseState.TRIAL_ACTIVE, 0, "trial_expired", "oss_locked"),
    ],
)
def test_a_license_that_ended_since_the_start_is_not_shown_as_active(
    preserve_capability_service, at_the_start, grace_days, now, display_mode
):
    """The license is read once, when the server starts, and ends while it runs."""
    ended = datetime.now(UTC) - timedelta(days=2)
    trial = at_the_start == LicenseState.TRIAL_ACTIVE
    snapshot = LicenseSnapshot(
        state=at_the_start,
        license_type=LicenseType.TRIAL if trial else LicenseType.PRODUCTION,
        license_id="lic_view",
        band="business",
        features=frozenset({"falcon_ai"}),
        expires_at=ended,
        grace_ends_at=ended + timedelta(days=grace_days) if grace_days else None,
    )
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=_FakeResolver(snapshot),
    )
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=True)

    data = CapabilitiesView().get(request).data

    assert (data["license_state"], data["license"]["state"]) == (now, now)
    assert data["display_mode"] == display_mode
    # The page and the features agree.
    assert data["features"]["falcon_ai"]["allowed"] is (now == "grace")


def test_capabilities_view_hides_license_details_for_non_admin_user(active_license):
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)

    response = CapabilitiesView().get(request)

    assert response.status_code == 200
    assert "license" not in response.data
    assert "instance_id" not in response.data


@pytest.mark.parametrize("enabled", [False, True])
def test_capabilities_view_exposes_the_coding_agent_attempts_setting(
    active_license, enabled
):
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)

    with override_settings(AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED=enabled):
        response = CapabilitiesView().get(request)

    assert response.status_code == 200
    assert response.data["coding_agent_attempts_enabled"] is enabled
    assert CapabilitiesResponseSerializer(data=response.data).is_valid()


def _licensed(features):
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=_FakeResolver(
            LicenseSnapshot(
                state=LicenseState.ACTIVE,
                license_type=LicenseType.PRODUCTION,
                license_id="lic_grant",
                issued_to="Grant Corp",
                band="business",
                features=frozenset(features),
                expires_at=datetime.now(UTC) + timedelta(days=30),
            )
        ),
    )
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)
    return CapabilitiesView().get(request).data["features"]


def test_capabilities_report_topics_as_insights_grants_it(
    preserve_capability_service,
):
    """Topics is entitled with Insights (check_ee_feature lets it through on
    an Insights grant), so the payload says so instead of a denial that is
    never enforced."""
    features = _licensed({"insights"})
    assert features["insights"]["allowed"] is True
    assert features["topics"]["allowed"] is True
    assert features["topics"]["reason_code"] is None
    # Without Insights, Topics keeps its own answer.
    features = _licensed({"voice_sim"})
    assert features["insights"]["allowed"] is False
    assert features["topics"]["allowed"] is False
    assert features["topics"]["reason_code"]
    # A licence naming Topics alone still opens it.
    features = _licensed({"topics"})
    assert features["topics"]["allowed"] is True


def test_a_grant_never_overrides_a_denied_granter():
    from tfc.capabilities.views import apply_grants

    denied = {"allowed": False, "reason_code": "LICENSE_FEATURE_MISSING"}
    features = {"topics": dict(denied), "insights": dict(denied)}
    assert apply_grants(features)["topics"] == denied
    features = {"topics": dict(denied), "insights": {"allowed": True}}
    assert apply_grants(features)["topics"] == {
        "allowed": True,
        "reason_code": None,
    }
    # A payload without the granter is left as it is.
    assert apply_grants({"topics": dict(denied)})["topics"] == denied


@pytest.mark.parametrize("enabled", [False, True])
def test_capabilities_view_exposes_voice_provider_import_from_collector_grants(
    active_license, monkeypatch, enabled
):
    from tfc.capabilities import views

    monkeypatch.setattr(views, "collector_grants_enabled", lambda: enabled)
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)

    response = CapabilitiesView().get(request)

    assert response.status_code == 200
    assert response.data["voice_provider_import_enabled"] is enabled
    assert CapabilitiesResponseSerializer(data=response.data).is_valid()


@pytest.mark.parametrize(
    ("location", "setting_value", "expected"),
    [
        (DeploymentLocation.SELF_HOSTED, None, False),
        (DeploymentLocation.SELF_HOSTED, True, True),
        (DeploymentLocation.SELF_HOSTED, False, False),
        (DeploymentLocation.CLOUD, None, True),
        (DeploymentLocation.CLOUD, False, False),
    ],
)
def test_capabilities_view_voice_provider_import_respects_deployment_and_setting(
    preserve_capability_service, monkeypatch, location, setting_value, expected
):
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    flavor = (
        DeploymentFlavor.CLOUD
        if location == DeploymentLocation.CLOUD
        else DeploymentFlavor.OSS
    )
    service.configure(flavor=flavor, location=location)

    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=setting_value):
        response = CapabilitiesView().get(request)

    assert response.status_code == 200
    assert response.data["voice_provider_import_enabled"] is expected
    assert CapabilitiesResponseSerializer(data=response.data).is_valid()


@override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=307)
def test_capabilities_report_deployed_execution_ceiling(active_license):
    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)

    response = CapabilitiesView().get(request)

    assert response.data["run_limits"] == {"max_executions_per_run": 307}


def test_self_hosted_routes_expose_status_not_control_plane():
    import tfc.urls

    try:
        with patch(
            "tfc.deployment_telemetry.config.is_cloud_deployment",
            return_value=False,
        ):
            urls = reload(tfc.urls)
            clear_url_caches()
            assert (
                resolve("/api/capabilities/", urlconf=urls).view_name == "capabilities"
            )
            for path in (
                "/usage/ee/licenses/",
                "/v1/self-hosted/activations",
                "/v1/internal/licenses",
            ):
                with pytest.raises(Resolver404):
                    resolve(path, urlconf=urls)
    finally:
        reload(tfc.urls)
        clear_url_caches()


def test_simulate_live_view_registered_in_feature_registry_without_simulate_import(
    active_license,
):
    from pathlib import Path

    from tfc.capabilities.registry import FEATURE_REGISTRY

    assert "simulate.liveView" in FEATURE_REGISTRY
    views_source = (Path(__file__).resolve().parents[1] / "views.py").read_text(
        encoding="utf-8"
    )
    assert "from simulate" not in views_source
    assert "import simulate" not in views_source

    request = APIRequestFactory().get("/api/capabilities/")
    request.user = SimpleNamespace(is_authenticated=True, is_staff=False)
    request.organization = SimpleNamespace(id="org-allowlisted")

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
    ):
        resp_off = CapabilitiesView().get(request)
    assert resp_off.data["features"]["simulate.liveView"] == {
        "display_name": "Simulation Live View",
        "allowed": False,
        "reason_code": None,
        "requires_network": False,
        "oss_baseline": True,
    }

    with override_settings(
        SIMULATE_LIVE_VIEW_ENABLED=False,
        SIMULATE_LIVE_VIEW_ORG_IDS=frozenset({"org-allowlisted"}),
    ):
        resp_org = CapabilitiesView().get(request)
    assert resp_org.data["features"]["simulate.liveView"]["allowed"] is True

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        resp_on = CapabilitiesView().get(request)
    assert resp_on.data["features"]["simulate.liveView"]["allowed"] is True
