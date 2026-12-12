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
