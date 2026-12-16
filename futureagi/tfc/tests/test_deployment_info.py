"""GET /api/deployment-info/: the mode the frontend gates Cloud and EE UI on."""

from unittest.mock import patch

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
    monkeypatch.setattr("tfc.views.deployment._account_exists", lambda: False)

    with patch("ee.usage.deployment._validate_cloud_secret", return_value=True):
        request = APIRequestFactory().get("/api/deployment-info/")
        response = DeploymentInfoView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"]["mode"] == mode


@pytest.mark.parametrize(
    "deployment, secret, license_key, expected_mode",
    [
        ("DEV", "", "", "oss"),
        ("US", "wrong-secret", "", "oss"),
        ("EU", "", "ee-key", "ee"),
        ("US", "wrong-secret", "ee-key", "ee"),
        ("DEV", "invalid-secret", "ee-license-123", "ee"),
    ],
)
def test_cloud_deployment_fails_closed_when_secret_missing_or_invalid(
    monkeypatch, settings, deployment, secret, license_key, expected_mode
):
    """CLOUD_DEPLOYMENT without a valid CLOUD_DEPLOYMENT_SECRET must never
    advertise cloud mode or enforced total-spend budgets (billing routes are
    not mounted without a valid secret, even when an EE license key is set)."""
    monkeypatch.setenv("CLOUD_DEPLOYMENT", deployment)
    monkeypatch.setenv("CLOUD_DEPLOYMENT_SECRET", secret)
    monkeypatch.setenv("EE_LICENSE_KEY", license_key)
    settings.CLOUD_DEPLOYMENT = deployment
    settings.CLOUD_DEPLOYMENT_SECRET = secret
    monkeypatch.setattr("tfc.views.deployment._account_exists", lambda: True)

    response = DeploymentInfoView.as_view()(
        APIRequestFactory().get("/api/deployment-info/")
    )

    assert response.status_code == 200
    result = response.data["result"]
    assert result["mode"] == expected_mode
    assert result["total_spend_budgets_enforced"] is False
    assert result["budget_notices_delivered"] is False
    assert result["account_exists"] is True


def test_wrong_secret_with_ee_license_and_ee_cloud_package_still_disables_budgets(
    monkeypatch, settings
):
    """Even when the optional Cloud billing package is importable and an EE
    license key is configured, an invalid CLOUD_DEPLOYMENT_SECRET must report
    mode='ee' and total_spend_budgets_enforced=False / budget_notices_delivered=False."""
    monkeypatch.setenv("CLOUD_DEPLOYMENT", "US")
    monkeypatch.setenv("CLOUD_DEPLOYMENT_SECRET", "wrong-secret")
    monkeypatch.setenv("EE_LICENSE_KEY", "ee-license-key")
    settings.CLOUD_DEPLOYMENT = "US"
    settings.CLOUD_DEPLOYMENT_SECRET = "wrong-secret"
    monkeypatch.setattr("tfc.views.deployment._account_exists", lambda: True)
    monkeypatch.setattr(
        "tfc.views.deployment.budget_support",
        lambda: {
            "total_spend_budgets_enforced": True,
            "budget_notices_delivered": True,
        },
    )

    response = DeploymentInfoView.as_view()(
        APIRequestFactory().get("/api/deployment-info/")
    )

    assert response.status_code == 200
    result = response.data["result"]
    assert result["mode"] == "ee"
    assert result["total_spend_budgets_enforced"] is False
    assert result["budget_notices_delivered"] is False


def test_valid_cloud_secret_reports_budget_enforcement_from_billing_package(
    monkeypatch, settings
):
    """When CLOUD_DEPLOYMENT_SECRET validates, deployment-info delegates budget
    support reporting to the installed Cloud billing package."""
    monkeypatch.setenv("CLOUD_DEPLOYMENT", "US")
    settings.CLOUD_DEPLOYMENT = "US"
    monkeypatch.setattr(
        "tfc.views.deployment.budget_support",
        lambda: {
            "total_spend_budgets_enforced": True,
            "budget_notices_delivered": True,
        },
    )

    with patch("ee.usage.deployment._validate_cloud_secret", return_value=True):
        response = DeploymentInfoView.as_view()(
            APIRequestFactory().get("/api/deployment-info/")
        )

    assert response.status_code == 200
    result = response.data["result"]
    assert result["mode"] == "cloud"
    assert result["total_spend_budgets_enforced"] is True
    assert result["budget_notices_delivered"] is True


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
    monkeypatch.setattr("tfc.views.deployment._account_exists", lambda: False)
    if kubernetes:
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    else:
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    # Exercise the OSS distribution without an optional EE package.
    monkeypatch.setattr("tfc.host_updates.permissions.find_spec", lambda name: None)

    with patch("ee.usage.deployment._validate_cloud_secret", return_value=True):
        response = DeploymentInfoView.as_view()(
            APIRequestFactory().get("/api/deployment-info/")
        )

    assert response.status_code == 200
    assert response.data["result"]["host_update_status"] is supported


def test_self_hosted_hands_out_the_sdk_urls_before_sign_in(monkeypatch, settings):
    """The first run screen shows FI_BASE_URL and FI_TRACES_URL to someone
    with no account yet, so the public endpoint carries them."""
    monkeypatch.setenv("CLOUD_DEPLOYMENT", "")
    monkeypatch.delenv("EE_LICENSE_KEY", raising=False)
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "https://fi.acme.test/"
    settings.FI_COLLECTOR_PUBLIC_URL = "https://otlp.acme.test"
    monkeypatch.setattr("tfc.views.deployment._account_exists", lambda: False)

    response = DeploymentInfoView.as_view()(
        APIRequestFactory().get("/api/deployment-info/")
    )

    assert response.status_code == 200
    assert response.data["result"]["sdk_urls"] == {
        "api_url": "https://fi.acme.test",
        "traces_url": "https://otlp.acme.test",
    }
    assert response.data["result"]["account_exists"] is False


@pytest.mark.parametrize("env_region, settings_region", [("US", "US"), ("EU", "")])
def test_cloud_hands_out_no_sdk_urls(
    monkeypatch, settings, env_region, settings_region
):
    """The SDK defaults are right on Cloud, and FI_COLLECTOR_PUBLIC_URL keeps
    its localhost default there. A Cloud mode never carries URLs."""
    monkeypatch.setenv("CLOUD_DEPLOYMENT", env_region)
    settings.CLOUD_DEPLOYMENT = settings_region
    settings.FI_COLLECTOR_PUBLIC_URL = "http://localhost:4318"

    with patch("ee.usage.deployment._validate_cloud_secret", return_value=True):
        response = DeploymentInfoView.as_view()(
            APIRequestFactory().get("/api/deployment-info/")
        )

    assert response.status_code == 200
    assert response.data["result"]["mode"] == "cloud"
    assert response.data["result"]["sdk_urls"] is None
    assert response.data["result"]["account_exists"] is None


def test_dev_cloud_hands_out_api_url_without_localhost_collector(monkeypatch, settings):
    """Non-production Cloud keeps mode='cloud' while advertising its own API URL."""
    monkeypatch.setenv("CLOUD_DEPLOYMENT", "DEV")
    settings.CLOUD_DEPLOYMENT = "DEV"
    settings.FI_API_PUBLIC_URL = "https://dev.api.futureagi.com/"
    settings.FI_COLLECTOR_PUBLIC_URL = "http://localhost:4318"

    with patch("ee.usage.deployment._validate_cloud_secret", return_value=True):
        response = DeploymentInfoView.as_view()(
            APIRequestFactory().get("/api/deployment-info/")
        )

    assert response.status_code == 200
    assert response.data["result"]["mode"] == "cloud"
    assert response.data["result"]["sdk_urls"] == {
        "api_url": "https://dev.api.futureagi.com",
        "traces_url": "",
    }
    assert response.data["result"]["account_exists"] is None


@pytest.mark.parametrize(
    "auth0_client_id, github_client_id, expected",
    [
        ("", "", {"google": False, "github": False}),
        ("   ", "", {"google": False, "github": False}),
        ("google-client-123", "", {"google": True, "github": False}),
        ("", "github-client-456", {"google": False, "github": True}),
        ("google-client-123", "github-client-456", {"google": True, "github": True}),
    ],
)
def test_exposes_configured_oauth_providers(
    monkeypatch, settings, auth0_client_id, github_client_id, expected
):
    monkeypatch.setenv("CLOUD_DEPLOYMENT", "")
    monkeypatch.setenv("EE_LICENSE_KEY", "ee-key")
    monkeypatch.setattr("tfc.views.deployment._account_exists", lambda: False)
    settings.AUTH0_CLIENT_ID = auth0_client_id
    settings.GITHUB_CLIENT_ID = github_client_id

    request = APIRequestFactory().get("/api/deployment-info/")
    response = DeploymentInfoView.as_view()(request)

    assert response.status_code == 200
    assert response.data["result"]["oauth_providers"] == expected
