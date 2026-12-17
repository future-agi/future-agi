"""The telemetry activation-step command runs only as an operator one-shot."""

import pytest

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
    explicit_management_mutation_authorized,
    guarded_management_command,
)

COMMAND = "telemetry_record_act_step"
ARGV = ["manage.py", COMMAND, "--region", "us", "--step", "2"]


def test_listed_as_operator_command_only():
    assert COMMAND in OPERATOR_STARTUP_MUTATION_COMMANDS
    assert COMMAND not in STARTUP_SAFE_MANAGEMENT_COMMANDS


@pytest.mark.parametrize(
    "service", ["backend", "worker", "temporal-worker", "bootstrap"]
)
@pytest.mark.parametrize("mode", ["disabled", "operator"])
def test_requires_the_explicit_operator_pair(monkeypatch, service, mode):
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
    monkeypatch.setenv("SERVICE_TYPE", service)
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", mode)
    assert explicit_management_mutation_authorized(ARGV) is (
        service == "bootstrap" and mode == "operator"
    )


def test_startup_guard_still_names_the_command(monkeypatch):
    monkeypatch.setenv("SERVICE_TYPE", "backend")
    assert guarded_management_command(ARGV) == COMMAND
