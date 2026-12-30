"""Startup authorization of the trajectory store operator commands.

``manage.py <command>`` runs ``ModelHubConfig.ready()`` before the command;
``call_command`` in the command tests does not, so these tests drive the real
``ready()`` with the command's argv.

Placement (model_hub.apps), by write surface:

- ``trajectory_store_preflight`` and ``trajectory_audit`` write no Postgres,
  ClickHouse or Redis state (the preflight writes only the ``--snapshot`` file
  the operator names), so they start in any process;
- ``trajectory_store_gate``, ``trajectory_seen_reset`` and
  ``trajectory_canary_report`` write the collectors' Redis, so they start only
  in a one-shot ``SERVICE_TYPE=bootstrap`` ``STARTUP_DB_MUTATION_MODE=operator``
  process;
- any other ``trajectory_*`` name stays refused.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
    ModelHubConfig,
    explicit_management_mutation_authorized,
    guarded_management_command,
)

BACKEND = Path(__file__).resolve().parents[2]

SAFE = {
    "trajectory_store_preflight": ["--snapshot", "spans-parts.json", "--cluster", "c"],
    "trajectory_audit": ["--since", "2026-12-01T00:00:00"],
}
OPERATOR = {
    "trajectory_store_gate": ["--open", "--expect-collectors", "3"],
    "trajectory_seen_reset": [],
    "trajectory_canary_report": ["--projects", "00000000-0000-0000-0000-000000000001"],
}
PREFIXES = [["manage.py"], ["django-admin"], ["python", "-m", "django"]]
STARTUP_ENV = (
    "ENV_TYPE",
    "CLOUD_DEPLOYMENT",
    "NO_STARTUP_DB_MUTATIONS",
    "SERVICE_TYPE",
    "STARTUP_DB_MUTATION_MODE",
)
SELECT_ONLY = re.compile(r"^\s*SELECT\b", re.I)


@pytest.fixture(autouse=True)
def _ordinary_backend(monkeypatch):
    """The production chart's backend env: hosted and mutation-free."""
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
    monkeypatch.setenv("SERVICE_TYPE", "backend")
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "disabled")


def _ready(monkeypatch, argv: list[str]) -> Mock:
    monkeypatch.setattr(sys, "argv", argv)
    connect = Mock()
    monkeypatch.setattr("model_hub.apps.post_migrate.connect", connect)
    ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()
    return connect


def _operator_one_shot(monkeypatch) -> None:
    monkeypatch.setenv("SERVICE_TYPE", "bootstrap")
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "operator")


def test_each_command_has_exactly_one_placement():
    assert set(SAFE) <= STARTUP_SAFE_MANAGEMENT_COMMANDS
    assert not set(SAFE) & OPERATOR_STARTUP_MUTATION_COMMANDS
    assert set(OPERATOR) <= OPERATOR_STARTUP_MUTATION_COMMANDS
    assert not set(OPERATOR) & STARTUP_SAFE_MANAGEMENT_COMMANDS


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("command", sorted(SAFE))
def test_read_only_checks_start_in_an_ordinary_backend(monkeypatch, command, prefix):
    argv = [*prefix, command, *SAFE[command]]
    assert guarded_management_command(argv) is None

    connect = _ready(monkeypatch, argv)

    connect.assert_not_called()


@pytest.mark.parametrize("command", sorted(SAFE))
def test_read_only_checks_start_without_any_deployment_env(monkeypatch, command):
    for name in STARTUP_ENV:
        monkeypatch.delenv(name, raising=False)

    _ready(monkeypatch, ["manage.py", command, *SAFE[command]])


@pytest.mark.parametrize(
    ("service", "mode"),
    [
        ("backend", "disabled"),
        ("worker", "disabled"),
        ("temporal-worker", "disabled"),
        # Half of the operator pair is not the operator one-shot.
        ("bootstrap", "disabled"),
        ("backend", "operator"),
    ],
)
@pytest.mark.parametrize("command", sorted(OPERATOR))
def test_redis_writing_commands_are_refused_outside_the_operator_one_shot(
    monkeypatch, command, service, mode
):
    monkeypatch.setenv("SERVICE_TYPE", service)
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", mode)
    argv = ["manage.py", command, *OPERATOR[command]]

    assert guarded_management_command(argv) == command
    assert explicit_management_mutation_authorized(argv) is False
    with pytest.raises(
        RuntimeError, match=f"^{command} is disabled during mutation-free startup"
    ):
        _ready(monkeypatch, argv)


@pytest.mark.parametrize(
    "options",
    [
        ["trajectory_store_gate", "--status"],
        ["trajectory_store_gate", "--close"],
        ["trajectory_canary_report", "--no-state", "--no-alerts"],
    ],
)
def test_no_option_form_of_an_operator_command_starts_in_a_backend(
    monkeypatch, options
):
    """Placement is by command name: no read-only option form is admitted."""
    command = options[0]

    with pytest.raises(RuntimeError, match=f"^{command} is disabled"):
        _ready(monkeypatch, ["manage.py", *options])


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("command", sorted(OPERATOR))
def test_redis_writing_commands_start_in_the_operator_one_shot(
    monkeypatch, command, prefix
):
    _operator_one_shot(monkeypatch)
    argv = [*prefix, command, *OPERATOR[command]]

    assert explicit_management_mutation_authorized(argv) is True
    connect = _ready(monkeypatch, argv)

    # Like ch25_apply_schema: authorized, and no AppConfig mutation hook.
    connect.assert_not_called()


@pytest.mark.parametrize(
    "environment",
    [
        {},
        {"SERVICE_TYPE": "bootstrap", "STARTUP_DB_MUTATION_MODE": "operator"},
        {"ENV_TYPE": "local", "NO_STARTUP_DB_MUTATIONS": "false"},
    ],
)
@pytest.mark.parametrize(
    "command", ["trajectory_store_wipe", "trajectory_items_drop", "trajectory"]
)
def test_an_unlisted_trajectory_command_stays_refused(
    monkeypatch, command, environment
):
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    argv = ["manage.py", command]

    assert command not in STARTUP_SAFE_MANAGEMENT_COMMANDS
    assert command not in OPERATOR_STARTUP_MUTATION_COMMANDS
    assert explicit_management_mutation_authorized(argv) is False
    with pytest.raises(
        RuntimeError, match=f"^{command} is disabled during mutation-free startup"
    ):
        _ready(monkeypatch, argv)


# --------------------------------------------------------------------------- #
# The write surface behind each placement
# --------------------------------------------------------------------------- #


def test_audit_opens_no_redis_connection():
    """Its ClickHouse statements are SELECT literals only
    (test_trajectory_lifecycle_ch25 pins that); it touches no Redis."""
    for relative in (
        "tracer/management/commands/trajectory_audit.py",
        "tracer/services/clickhouse/v2/trajectory_lifecycle.py",
    ):
        source = (BACKEND / relative).read_text()
        assert "open_seen_redis" not in source, relative
        assert not re.search(r"^\s*(?:from|import) redis\b", source, re.M), relative


