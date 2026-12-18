"""Tests for collector_grants_enabled() deployment and env/settings resolution."""

import pytest
from django.test import override_settings

from tfc.capabilities import service as capabilities_service
from tfc.capabilities import testing as capability_testing
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation
from tracer.services.collector_ingest import collector_grants_enabled

preserve_capability_service = capability_testing.preserve_capability_service


@pytest.mark.unit
def test_collector_grants_defaults_off_on_self_hosted(
    preserve_capability_service, monkeypatch
):
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        assert collector_grants_enabled() is False


@pytest.mark.unit
def test_collector_grants_defaults_on_for_cloud(
    preserve_capability_service, monkeypatch
):
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    capabilities_service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        assert collector_grants_enabled() is True


@pytest.mark.unit
@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        ("true", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("0", False),
        ("no", False),
    ],
)
def test_collector_grants_reads_env_fallback(
    preserve_capability_service, monkeypatch, env_value, expected
):
    monkeypatch.setenv("COLLECTOR_SERVICE_GRANTS_ENABLED", env_value)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        assert collector_grants_enabled() is expected


@pytest.mark.unit
@pytest.mark.parametrize("setting_value", [True, False])
def test_collector_grants_settings_override_env_and_location(
    preserve_capability_service, monkeypatch, setting_value
):
    monkeypatch.setenv(
        "COLLECTOR_SERVICE_GRANTS_ENABLED", "false" if setting_value else "true"
    )
    capabilities_service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=setting_value):
        assert collector_grants_enabled() is setting_value
