"""Tests for self-hosted operator recovery shell authorization under ENV_TYPE=production."""

import sys
from unittest.mock import Mock

import pytest

from model_hub.apps import (
    ModelHubConfig,
    explicit_management_mutation_authorized,
    guarded_management_command,
    operator_shell_authorized,
)


@pytest.mark.unit
@pytest.mark.parametrize(
    "argv",
    [
        ["manage.py", "shell"],
        ["manage.py", "shell", "-c", "print(1)"],
        ["python", "-m", "django", "shell"],
    ],
)
def test_selfhost_operator_shell_allowed_with_explicit_opt_in(monkeypatch, argv):
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")
    monkeypatch.setenv("ALLOW_OPERATOR_SHELL", "true")
    monkeypatch.setattr("model_hub.apps.is_cloud_env", lambda: False)
    monkeypatch.setattr(sys, "argv", argv)
    connect = Mock()
    monkeypatch.setattr("model_hub.apps.post_migrate.connect", connect)

    assert guarded_management_command(argv) == "shell"
    assert operator_shell_authorized(argv) is True
    assert explicit_management_mutation_authorized(argv) is True

    ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()
    connect.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    "env,cloud,argv",
    [
        # Cloud deployment must never allow operator shell even with flags.
        (
            {
                "ENV_TYPE": "production",
                "NO_STARTUP_DB_MUTATIONS": "false",
                "ALLOW_OPERATOR_SHELL": "true",
            },
            True,
            ["manage.py", "shell"],
        ),
        # Ordinary production container without NO_STARTUP_DB_MUTATIONS=false.
        (
            {
                "ENV_TYPE": "production",
                "NO_STARTUP_DB_MUTATIONS": "true",
                "ALLOW_OPERATOR_SHELL": "true",
            },
            False,
            ["manage.py", "shell"],
        ),
        # Production bootstrap job without ALLOW_OPERATOR_SHELL=true stays denied.
        (
            {
                "ENV_TYPE": "production",
                "NO_STARTUP_DB_MUTATIONS": "false",
                "SERVICE_TYPE": "bootstrap",
                "STARTUP_DB_MUTATION_MODE": "operator",
            },
            False,
            ["manage.py", "shell"],
        ),
        # Non-exact ALLOW_OPERATOR_SHELL values are rejected.
        (
            {
                "ENV_TYPE": "production",
                "NO_STARTUP_DB_MUTATIONS": "false",
                "ALLOW_OPERATOR_SHELL": "1",
            },
            False,
            ["manage.py", "shell"],
        ),
        # ALLOW_OPERATOR_SHELL never unlocks makemigrations under production.
        (
            {
                "ENV_TYPE": "production",
                "NO_STARTUP_DB_MUTATIONS": "false",
                "ALLOW_OPERATOR_SHELL": "true",
            },
            False,
            ["manage.py", "makemigrations"],
        ),
    ],
)
def test_operator_shell_guard_fails_closed(monkeypatch, env, cloud, argv):
    for key in (
        "ENV_TYPE",
        "NO_STARTUP_DB_MUTATIONS",
        "ALLOW_OPERATOR_SHELL",
        "SERVICE_TYPE",
        "STARTUP_DB_MUTATION_MODE",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("model_hub.apps.is_cloud_env", lambda: cloud)

    assert explicit_management_mutation_authorized(argv) is False


@pytest.mark.unit
def test_documented_standalone_operator_commands_pass_guard(monkeypatch):
    """Parse documented manage.py commands from INSTALLATION.md and verify each passes the Standalone production guard."""
    import pathlib
    import re

    repo_root = pathlib.Path(__file__).resolve().parents[3]
    doc = (repo_root / "INSTALLATION.md").read_text(encoding="utf-8")
    assert "ALLOW_OPERATOR_SHELL=true" in doc

    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
    monkeypatch.delenv("ALLOW_OPERATOR_SHELL", raising=False)
    monkeypatch.setattr("model_hub.apps.is_cloud_env", lambda: False)

    # Every documented operator bootstrap command without shell opt-in must pass the guard.
    for cmd in ("create_user", "omega_rollout"):
        assert re.search(rf"manage\.py\s+{cmd}\b", doc), (
            f"{cmd} missing from INSTALLATION.md"
        )
        assert guarded_management_command(["manage.py", cmd]) is None

    # Refusal message for bare manage.py shell under ENV_TYPE=production names ALLOW_OPERATOR_SHELL=true.
    monkeypatch.setattr(sys, "argv", ["manage.py", "shell"])
    with pytest.raises(RuntimeError, match="ALLOW_OPERATOR_SHELL=true"):
        ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()
