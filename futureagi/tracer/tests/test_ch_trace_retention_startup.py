"""Startup authorization of ``manage.py ch_trace_retention``.

``manage.py ch_trace_retention`` runs ``ModelHubConfig.ready()`` before the
command; ``call_command`` in test_ch_trace_retention_command does not, so
these tests drive the real ``ready()`` with the command's argv.

- The plan (bare or ``--check``) only reads, so it starts in any process.
- ``--apply`` drops or deletes ClickHouse partitions, so it starts only in a
  one-shot ``SERVICE_TYPE=bootstrap`` ``STARTUP_DB_MUTATION_MODE=operator``
  process or the explicit local mode.
- Any other option form (abbreviations, ``=`` forms, unknown flags) stays
  refused outside those two.
"""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest
from django.core.management.base import BaseCommand

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
    ModelHubConfig,
    explicit_management_mutation_authorized,
    guarded_management_command,
)
from tracer.management.commands.ch_trace_retention import Command

COMMAND = "ch_trace_retention"
ORG = "6f1c2a4e-1b2c-4d5e-8f90-123456789abc"
PREFIXES = [["manage.py"], ["django-admin"], ["python", "-m", "django"]]
STARTUP_ENV = (
    "ENV_TYPE",
    "CLOUD_DEPLOYMENT",
    "NO_STARTUP_DB_MUTATIONS",
    "SERVICE_TYPE",
    "STARTUP_DB_MUTATION_MODE",
)
PLAN_FORMS = [
    [],
    ["--check"],
    # The go-live probe's scoped run.
    ["--check", "--table", "spans", "--table", "traces"],
    [
        "--check",
        "--table",
        "spans",
        "--partition",
        "20200101",
        "--org",
        ORG,
        "--max-gb",
        "10",
        "--oldest-first",
        "--cluster",
        "fi_cluster",
    ],
    ["--help"],
]
APPLY = ["--apply", "--table", "spans", "--max-gb", "10"]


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


def _refused(monkeypatch, argv: list[str]) -> None:
    assert guarded_management_command(argv) == COMMAND
    assert explicit_management_mutation_authorized(argv) is False
    with pytest.raises(
        RuntimeError, match=f"^{COMMAND} is disabled during mutation-free startup"
    ):
        _ready(monkeypatch, argv)


def test_placement_is_operator_only():
    assert COMMAND in OPERATOR_STARTUP_MUTATION_COMMANDS
    assert COMMAND not in STARTUP_SAFE_MANAGEMENT_COMMANDS


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("options", PLAN_FORMS)
def test_plan_starts_in_an_ordinary_backend(monkeypatch, options, prefix):
    argv = [*prefix, COMMAND, *options]
    assert guarded_management_command(argv) is None

    connect = _ready(monkeypatch, argv)

    connect.assert_not_called()


@pytest.mark.parametrize(
    "environment",
    [
        # No deployment env at all.
        {},
        # The go-live VM's backend: local, mutation-free.
        {"ENV_TYPE": "local", "NO_STARTUP_DB_MUTATIONS": "true"},
        # A worker pod.
        {"SERVICE_TYPE": "worker"},
    ],
)
@pytest.mark.parametrize("options", PLAN_FORMS)
def test_plan_starts_in_any_process(monkeypatch, options, environment):
    for name in STARTUP_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    _ready(monkeypatch, ["manage.py", COMMAND, *options])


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
def test_apply_is_refused_outside_the_operator_one_shot(monkeypatch, service, mode):
    monkeypatch.setenv("SERVICE_TYPE", service)
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", mode)

    _refused(monkeypatch, ["manage.py", COMMAND, *APPLY])


def test_apply_is_refused_in_a_hosted_local_mode(monkeypatch):
    """NO_STARTUP_DB_MUTATIONS=false is the local mode only off a hosted env."""
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")

    _refused(monkeypatch, ["manage.py", COMMAND, *APPLY])


@pytest.mark.parametrize("prefix", PREFIXES)
def test_apply_starts_in_the_operator_one_shot(monkeypatch, prefix):
    monkeypatch.setenv("SERVICE_TYPE", "bootstrap")
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "operator")
    argv = [*prefix, COMMAND, *APPLY]

    assert guarded_management_command(argv) == COMMAND
    assert explicit_management_mutation_authorized(argv) is True
    connect = _ready(monkeypatch, argv)

    connect.assert_not_called()


def test_apply_starts_in_the_explicit_local_mode(monkeypatch):
    monkeypatch.setenv("ENV_TYPE", "local")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")
    argv = ["manage.py", COMMAND, "--apply"]

    assert explicit_management_mutation_authorized(argv) is True
    _ready(monkeypatch, argv)


@pytest.mark.parametrize(
    "options",
    [
        ["--apply"],
        ["--ap"],
        ["--appl"],
        ["--check", "--apply"],
        ["--apply", "--check"],
        ["--check=1"],
        ["--table=spans"],
        ["--table", "--apply"],
        ["--cluster", "--apply"],
        ["--cluster", ""],
        ["--partition", "--apply"],
        ["--partition", "2020-01"],
        ["--max-gb", "x"],
        ["--max-gb", "-1"],
        ["--max-gb"],
        ["--org", "not-a-uuid"],
        ["--org", "--apply"],
        ["--o", "x"],
        ["--settings", "tfc.settings.settings"],
        ["--unknown"],
        ["spans"],
        ["--", "--apply"],
    ],
)
def test_other_option_forms_are_refused_in_a_backend(monkeypatch, options):
    _refused(monkeypatch, ["manage.py", COMMAND, *options])


def test_guard_covers_every_command_option():
    """A new option must be placed in the guard (read-only form or not)."""

    def option_strings(command: BaseCommand) -> set[str]:
        parser = command.create_parser("manage.py", COMMAND)
        return {
            option for action in parser._actions for option in action.option_strings
        }

    own = option_strings(Command()) - option_strings(BaseCommand())

    assert own == {
        "--apply",
        "--check",
        "--cluster",
        "--max-gb",
        "--oldest-first",
        "--org",
        "--partition",
        "--table",
    }
