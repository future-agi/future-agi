from unittest.mock import patch

import pytest

from tfc.deployment_telemetry.config import detect_deployment_type

_CI_VARS = ("CI", "GITHUB_ACTIONS", "BUILDKITE", "GITLAB_CI", "JENKINS_URL")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    # GitHub Actions sets CI=true, so start from a known-empty environment.
    for name in (*_CI_VARS, "FUTURE_AGI_DEPLOYMENT_TYPE", "KUBERNETES_SERVICE_HOST"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("name", _CI_VARS)
def test_ci_variable_marks_deployment_as_ci(monkeypatch, name):
    monkeypatch.setenv(name, "true")
    with patch("tfc.deployment_telemetry.config.os.path.exists", return_value=False):
        assert detect_deployment_type() == "ci"


def test_ci_wins_over_kubernetes_and_docker(monkeypatch):
    monkeypatch.setenv("CI", "1")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "kubernetes")
    with patch("tfc.deployment_telemetry.config.os.path.exists", return_value=True):
        assert detect_deployment_type() == "ci"


@pytest.mark.parametrize("explicit", ["docker", "kubernetes", "Docker"])
def test_ci_wins_over_compose_packaging_type(monkeypatch, explicit):
    # The compose stacks set FUTURE_AGI_DEPLOYMENT_TYPE=docker.
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("FUTURE_AGI_DEPLOYMENT_TYPE", explicit)
    assert detect_deployment_type() == "ci"


def test_other_explicit_deployment_type_wins_over_ci(monkeypatch):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("FUTURE_AGI_DEPLOYMENT_TYPE", "custom")
    assert detect_deployment_type() == "custom"


def test_explicit_docker_without_ci_is_kept(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_DEPLOYMENT_TYPE", "docker")
    assert detect_deployment_type() == "docker"


@pytest.mark.parametrize(
    "value", ["", "0", "false", "FALSE", "no", "No", "off", "OFF", "  "]
)
def test_falsey_ci_values_keep_detection(monkeypatch, value):
    monkeypatch.setenv("CI", value)
    with patch("tfc.deployment_telemetry.config.os.path.exists", return_value=False):
        assert detect_deployment_type() == "bare_metal"
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "kubernetes")
    assert detect_deployment_type() == "kubernetes"


def test_unset_ci_keeps_detection():
    with patch("tfc.deployment_telemetry.config.os.path.exists", return_value=True):
        assert detect_deployment_type() == "docker"
