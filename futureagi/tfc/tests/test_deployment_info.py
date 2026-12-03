"""GET /api/deployment-info/: the mode the frontend gates Cloud and EE UI on."""

import pytest
from rest_framework.test import APIRequestFactory

from tfc.views.deployment import DeploymentInfoView

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "deployment, license_key, mode",
    [
        ("US", "", "cloud"),
        (" us ", "", "cloud"),
        ("false", "key", "ee"),
        ("false", "", "oss"),
        ("", "", "oss"),
    ],
)
def test_reads_the_region_as_is_cloud_env_does(
    monkeypatch, deployment, license_key, mode
):
    monkeypatch.setenv("CLOUD_DEPLOYMENT", deployment)
    monkeypatch.setenv("EE_LICENSE_KEY", license_key)

    request = APIRequestFactory().get("/api/deployment-info/")
    response = DeploymentInfoView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"]["mode"] == mode


@pytest.mark.parametrize(
    "kubernetes, cloud_region, supported",
    [(False, "", True), (True, "", False), (False, "US", False)],
    ids=["standalone", "kubernetes", "cloud"],
)
def test_host_update_status_capability(
    monkeypatch, settings, kubernetes, cloud_region, supported
):
    settings.CLOUD_DEPLOYMENT = cloud_region
    settings.EE_LICENSE_KEY = ""
    monkeypatch.setenv("CLOUD_DEPLOYMENT", cloud_region)
    monkeypatch.delenv("EE_LICENSE_KEY", raising=False)
    monkeypatch.setenv("FI_EMBEDDED_TEMPORAL_WORKER", "true")
    if kubernetes:
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    else:
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    # Exercise the OSS distribution without an optional EE package.
    monkeypatch.setattr("tfc.host_updates.permissions.find_spec", lambda name: None)

    response = DeploymentInfoView.as_view()(
        APIRequestFactory().get("/api/deployment-info/")
    )

    assert response.status_code == 200
    assert response.data["result"]["host_update_status"] is supported


class TestBrowserAnalytics:
    """The browser starts product analytics only when this says so
    (frontend/src/utils/PostHog/selfHosted.js); analytics/self_hosted.py
    decides, from the server's own settings."""

    @pytest.fixture
    def self_hosted(self, monkeypatch):
        import analytics.self_hosted as self_hosted
        import tfc.deployment_telemetry.config as telemetry_config

        monkeypatch.setattr(telemetry_config, "is_self_hosted_deployment", lambda: True)
        monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)
        monkeypatch.delenv("POSTHOG_API_KEY", raising=False)
        monkeypatch.delenv("POSTHOG_HOST", raising=False)
        monkeypatch.setattr(self_hosted, "SELF_HOSTED_POSTHOG_KEY", "phc_selfhosted")
        return monkeypatch

    def _analytics(self):
        response = DeploymentInfoView.as_view()(
            APIRequestFactory().get("/api/deployment-info/")
        )
        assert response.status_code == 200
        return response.data["result"]["analytics"]

    def test_on_with_the_self_hosted_project(self, self_hosted):
        import analytics.self_hosted as self_hosted_module

        assert self._analytics() == {
            "enabled": True,
            "key": "phc_selfhosted",
            "host": self_hosted_module.SELF_HOSTED_POSTHOG_HOST,
        }

    def test_the_switch_turns_the_browser_off_too(self, self_hosted):
        self_hosted.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
        self_hosted.setenv("POSTHOG_API_KEY", "phc_own")

        assert self._analytics() == {"enabled": False, "key": "", "host": ""}

    def test_the_installs_own_project_key(self, self_hosted):
        self_hosted.setenv("POSTHOG_API_KEY", "phc_own")
        self_hosted.setenv("POSTHOG_HOST", "https://eu.i.posthog.com")

        assert self._analytics() == {
            "enabled": True,
            "key": "phc_own",
            "host": "https://eu.i.posthog.com",
        }

    def test_a_key_that_is_not_a_project_key_never_reaches_the_browser(
        self, self_hosted
    ):
        self_hosted.setenv("POSTHOG_API_KEY", "phx_personal_synthetic")

        analytics = self._analytics()

        assert analytics["enabled"] is False
        assert "phx_personal_synthetic" not in repr(analytics)

    def test_off_while_the_release_has_no_project_key(self, self_hosted):
        import analytics.self_hosted as self_hosted_module

        self_hosted.setattr(self_hosted_module, "SELF_HOSTED_POSTHOG_KEY", "")

        assert self._analytics()["enabled"] is False

    def test_the_hosted_service_gets_nothing_here(self, monkeypatch):
        import tfc.deployment_telemetry.config as telemetry_config

        monkeypatch.setattr(
            telemetry_config, "is_self_hosted_deployment", lambda: False
        )
        monkeypatch.setenv("POSTHOG_API_KEY", "phc_cloud")

        assert self._analytics() == {"enabled": False, "key": "", "host": ""}

    def test_off_when_the_settings_cannot_be_read(self, monkeypatch):
        def broken():
            raise RuntimeError("synthetic")

        monkeypatch.setattr(
            "analytics.self_hosted.browser_analytics_settings", broken
        )

        assert self._analytics() == {"enabled": False, "key": "", "host": ""}
