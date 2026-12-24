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

import json
import re
import sys
from pathlib import Path
from unittest.mock import Mock, patch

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


def test_preflight_executor_sends_every_statement_read_only():
    from tracer.services.clickhouse.v2 import trajectory_preflight as preflight

    config = {
        "host": "ch",
        "tcp_port": 9000,
        "user": "u",
        "password": "p",
        "database": "db",
    }
    with (
        patch("clickhouse_driver.Client") as client_class,
        patch("tracer.services.clickhouse.v2.get_v2_config", return_value=config),
    ):
        client_class.return_value.execute.return_value = [(1,)]
        execute, close = preflight.open_readonly_executor()
        assert execute("SELECT 1") == [(1,)]
        close()

    client = client_class.return_value
    assert client.execute.call_args.kwargs["settings"]["readonly"] == 2
    client.disconnect.assert_called_once_with()


def test_preflight_writes_only_the_snapshot_file_and_sends_only_selects(tmp_path):
    from tracer.services.clickhouse.v2 import trajectory_preflight as preflight

    statements: list[str] = []

    def execute(sql, params=None):
        statements.append(sql)
        return []

    snapshot = tmp_path / "spans-parts.json"
    preflight.run_preflight(execute, database="db", snapshot_path=snapshot)
    preflight.run_postflight(execute, snapshot=json.loads(snapshot.read_text()))

    assert list(tmp_path.iterdir()) == [snapshot]
    assert statements
    assert [s for s in statements if not SELECT_ONLY.match(s)] == []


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


@pytest.mark.parametrize("keep_state", [True, False])
def test_canary_report_keeps_its_collector_scrape_in_redis(keep_state):
    """Why the canary report is an operator command: by default it writes."""
    from tracer.services.clickhouse.v2 import trajectory_canary as canary

    redis = Mock()
    redis.get.return_value = None
    state = {"10.0.0.1:13133": {"started": 1}}
    with (
        patch(
            "tracer.services.trajectory_seen_contract.open_seen_redis",
            return_value=redis,
        ),
        patch.object(canary, "open_readonly_executor", return_value=(Mock(), Mock())),
        patch.object(canary, "build_report", return_value=(Mock(), state)),
    ):
        canary.run(
            projects=[], healthz="", cluster="", keep_state=keep_state, alerts=False
        )

    stored = [
        call
        for call in redis.set.call_args_list
        if call.args and call.args[0] == canary.COLLECTOR_STATE_KEY
    ]
    assert bool(stored) is keep_state


@pytest.mark.parametrize("separate", [True, False])
def test_canary_memory_section_reads_the_redis_the_store_fills(separate):
    """The scrape state stays on the collectors' Redis; the memory section
    reads the seen store's own Redis when it has one. Both are closed."""
    from tracer.services.clickhouse.v2 import trajectory_canary as canary

    redis, store = Mock(), Mock()
    redis.get.return_value = None
    captured = {}

    def build(**kwargs):
        captured["memory"] = kwargs["redis_info"]()
        return Mock(), {}

    with (
        patch(
            "tracer.services.trajectory_seen_contract.open_seen_redis",
            return_value=redis,
        ),
        patch(
            "tracer.services.trajectory_seen_contract.open_separate_seen_redis",
            return_value=store if separate else None,
        ),
        patch.object(canary, "open_readonly_executor", return_value=(Mock(), Mock())),
        patch.object(canary, "build_report", side_effect=build),
    ):
        canary.run(projects=[], healthz="", cluster="", keep_state=False, alerts=False)
    reader = store if separate else redis
    assert captured["memory"] is reader.info.return_value
    reader.info.assert_called_once_with("memory")
    assert store.close.called is separate
    assert redis.close.called


def test_canary_marks_memory_unavailable_for_an_unusable_store_url():
    """A bad FI_TRAJECTORY_SEEN_REDIS_URL fails the memory section only."""
    from tracer.services.clickhouse.v2 import trajectory_canary as canary

    redis = Mock()
    redis.get.return_value = None
    captured = {}

    def build(**kwargs):
        captured["memory"] = kwargs["redis_info"]
        return Mock(), {}

    with (
        patch(
            "tracer.services.trajectory_seen_contract.open_seen_redis",
            return_value=redis,
        ),
        patch(
            "tracer.services.trajectory_seen_contract.open_separate_seen_redis",
            side_effect=ValueError("unusable URL"),
        ),
        patch.object(canary, "open_readonly_executor", return_value=(Mock(), Mock())),
        patch.object(canary, "build_report", side_effect=build),
    ):
        canary.run(projects=[], healthz="", cluster="", keep_state=False, alerts=False)
    with pytest.raises(ValueError):
        captured["memory"]()
    redis.info.assert_not_called()
    assert redis.close.called
