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
