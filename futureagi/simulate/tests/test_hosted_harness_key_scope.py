"""Which gateway key a hosted sandbox receives.

On a hosted deployment the sandbox gets only the separately scoped harness key,
never the internal key; without a harness key hosted runs refuse to start.
Self-hosted installs and the platform's own model calls keep their fallback.
"""

import pytest

from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import (
    _platform_simulator_material,
    platform_model_gateway,
)


@pytest.fixture(autouse=True)
def gateway_environment(monkeypatch):
    for name in (
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_HARNESS_API_KEY",
        "SIMULATOR_STT_PROVIDER",
        "SIMULATOR_TTS_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")


@pytest.mark.parametrize("deployment", ["US", "EU", "DEV"])
def test_hosted_sandbox_never_receives_the_internal_key(
    settings, monkeypatch, deployment
):
    settings.CLOUD_DEPLOYMENT = deployment
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-key")

    with pytest.raises(HostedHarnessError) as refused:
        _platform_simulator_material()

    assert refused.value.code == "agentcc_not_configured"
    assert "internal-key" not in str(refused.value)


def test_hosted_sandbox_receives_the_harness_key(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "US"
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-key")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-key")

    values = _platform_simulator_material()

    assert values["ALK_CLAUDE_GATEWAY_API_KEY"] == "harness-key"
    assert "internal-key" not in values.values()


def test_self_hosted_sandbox_never_receives_the_internal_key(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-key")

    with pytest.raises(HostedHarnessError) as refused:
        platform_model_gateway(for_sandbox=True)

    assert refused.value.code == "agentcc_not_configured"
    assert refused.value.status_code == 503
    assert "internal-key" not in str(refused.value)


def test_platform_model_calls_keep_the_internal_key_fallback(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "US"
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-key")

    assert platform_model_gateway() == ("https://gateway.example.test", "internal-key")
