"""Unit tests for the single-process Postgres bootstrap command."""

from __future__ import annotations

from io import StringIO
from unittest.mock import Mock, patch

import pytest

from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS
from tfc.management.commands import bootstrap_postgres
from tfc.management.commands.bootstrap_install import BootstrapError


def test_bootstrap_postgres_is_allowlisted_operator_mutation_command():
    assert "bootstrap_postgres" in OPERATOR_STARTUP_MUTATION_COMMANDS


def test_migrate_and_seed_postgres_runs_steps_in_entrypoint_order(monkeypatch):
    seen: list[tuple[str, dict]] = []

    def fake_call(command, log, **options):
        seen.append((command, options))

    monkeypatch.setattr(bootstrap_postgres, "call", fake_call)

    bootstrap_postgres.migrate_and_seed_postgres(lambda _msg: None)

    assert seen == [
        ("createcachetable", {"database": "default"}),
        ("migrate", {"interactive": False, "verbosity": 1}),
        ("sync_billing_config", {}),
        ("migrate_simulate_credit_caps", {}),
        ("seed_system_evals", {}),
        ("seed_system_personas", {}),
        ("seed_ready_environments", {"lock": True}),
        ("seed_rl_catalog", {"download_bundles": True}),
    ]


def test_migrate_and_seed_postgres_treats_createcachetable_and_ready_envs_as_non_fatal(
    monkeypatch,
):
    seen: list[tuple[str, dict]] = []
    logs: list[str] = []

    def fake_call(command, log, **options):
        seen.append((command, options))
        if command in {
            "createcachetable",
            "seed_ready_environments",
            "seed_rl_catalog",
        }:
            raise RuntimeError(f"{command} warning")

    monkeypatch.setattr(bootstrap_postgres, "call", fake_call)

    bootstrap_postgres.migrate_and_seed_postgres(logs.append)

    assert seen == [
        ("createcachetable", {"database": "default"}),
        ("migrate", {"interactive": False, "verbosity": 1}),
        ("sync_billing_config", {}),
        ("migrate_simulate_credit_caps", {}),
        ("seed_system_evals", {}),
        ("seed_system_personas", {}),
        ("seed_ready_environments", {"lock": True}),
        ("seed_rl_catalog", {"download_bundles": True}),
    ]
    assert any("createcachetable failed (continuing)" in line for line in logs)
    assert any("ready environments skipped" in line for line in logs)
    assert any("rl catalog skipped:" in line for line in logs)


def test_seed_ready_environments_reraises_authorization_refusal(monkeypatch):
    def fake_call(command, log, **options):
        raise BootstrapError("not authorized")

    monkeypatch.setattr(bootstrap_postgres, "call", fake_call)

    with pytest.raises(BootstrapError, match="not authorized"):
        bootstrap_postgres.seed_ready_environments(lambda _msg: None)


def test_seed_rl_catalog_reraises_authorization_refusal(monkeypatch):
    def fake_call(command, log, **options):
        raise BootstrapError("not authorized")

    monkeypatch.setattr(bootstrap_postgres, "call", fake_call)

    with pytest.raises(BootstrapError, match="not authorized"):
        bootstrap_postgres.seed_rl_catalog(lambda _msg: None)


def test_migrate_and_seed_postgres_reraises_authorization_refusal(monkeypatch):
    def fake_call(command, log, **options):
        raise BootstrapError("not authorized")

    monkeypatch.setattr(bootstrap_postgres, "call", fake_call)

    with pytest.raises(BootstrapError, match="not authorized"):
        bootstrap_postgres.migrate_and_seed_postgres(lambda _msg: None)


def test_wait_for_postgres_retries_and_redacts_secrets(monkeypatch):
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    attempts = [0]
    conn = Mock()

    def ensure_connection():
        attempts[0] += 1
        if attempts[0] < 3:
            raise RuntimeError("postgres://user:supersecret@db:5432/futureagi")

    conn.ensure_connection.side_effect = ensure_connection
    monkeypatch.setattr(bootstrap_postgres, "wait_tcp", lambda *a, **kw: None)
    monkeypatch.setattr(
        bootstrap_postgres,
        "postgres_endpoints",
        lambda env=None: [("Postgres", "db", 5432)],
    )

    logs: list[str] = []
    with patch.object(bootstrap_postgres, "connections", {"default": conn}):
        bootstrap_postgres.wait_for_postgres(10, logs.append, clock=clock, sleep=sleep)

    assert attempts[0] == 3
    assert all("supersecret" not in line for line in logs)
    assert any("RuntimeError" in line for line in logs)


def test_wait_for_postgres_timeout_raises_without_leaking_dsn(monkeypatch):
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    conn = Mock()
    conn.ensure_connection.side_effect = RuntimeError(
        "password=top-secret-password failed"
    )
    monkeypatch.setattr(bootstrap_postgres, "wait_tcp", lambda *a, **kw: None)
    monkeypatch.setattr(
        bootstrap_postgres,
        "postgres_endpoints",
        lambda env=None: [("Postgres", "db", 5432)],
    )

    logs: list[str] = []
    with (
        patch.object(bootstrap_postgres, "connections", {"default": conn}),
        pytest.raises(BootstrapError, match="RuntimeError") as exc_info,
    ):
        bootstrap_postgres.wait_for_postgres(4, logs.append, clock=clock, sleep=sleep)

    assert "top-secret-password" not in str(exc_info.value)
    assert all("top-secret-password" not in line for line in logs)


def test_validate_deploy_falls_back_to_plain_check_on_warning(monkeypatch):
    seen: list[tuple[str, dict]] = []

    def fake_call(command, log, **options):
        seen.append((command, options))
        if options.get("deploy"):
            raise RuntimeError("deploy warning")

    monkeypatch.setattr(bootstrap_postgres, "call", fake_call)
    logs: list[str] = []

    bootstrap_postgres.validate_deploy(logs.append)

    assert seen == [("check", {"deploy": True}), ("check", {})]
    assert any("RuntimeError" in line for line in logs)


def test_command_handle_refuses_unauthorized_process(monkeypatch):
    monkeypatch.setattr(bootstrap_postgres, "mutations_authorized", lambda _cmd: False)
    cmd = bootstrap_postgres.Command(stdout=StringIO())

    with pytest.raises(BootstrapError, match="not authorized"):
        cmd.handle(
            wait_timeout=10,
            temporal_attempts=1,
            with_temporal_schedules=False,
            validate_deploy=False,
        )


def test_command_handle_wires_optional_validate_and_temporal_schedules(monkeypatch):
    events: list[str] = []
    monkeypatch.setattr(bootstrap_postgres, "mutations_authorized", lambda _cmd: True)
    monkeypatch.setattr(
        bootstrap_postgres,
        "wait_for_postgres",
        lambda timeout, log: events.append(f"wait:{timeout}"),
    )
    monkeypatch.setattr(
        bootstrap_postgres,
        "migrate_and_seed_postgres",
        lambda log: events.append("migrate_and_seed"),
    )
    monkeypatch.setattr(
        bootstrap_postgres,
        "validate_deploy",
        lambda log: events.append("validate_deploy"),
    )
    monkeypatch.setattr(
        bootstrap_postgres,
        "call",
        lambda command, log, **kw: events.append(f"call:{command}"),
    )
    monkeypatch.setattr(
        bootstrap_postgres,
        "with_retries",
        lambda what, action, log, attempts: (
            events.append(f"retries:{what}:{attempts}"),
            action(),
        ),
    )

    out = StringIO()
    cmd = bootstrap_postgres.Command(stdout=out)
    cmd.handle(
        wait_timeout=45,
        temporal_attempts=6,
        with_temporal_schedules=True,
        validate_deploy=True,
    )

    assert events == [
        "wait:45",
        "migrate_and_seed",
        "validate_deploy",
        "retries:Temporal schedules:6",
        "call:register_temporal_schedules",
    ]
    assert "[bootstrap] ready in " in out.getvalue()


def test_migrate_and_seed_postgres_uses_default_direct_when_pg_direct_host_is_set(
    monkeypatch,
):
    seen: list[tuple[str, dict]] = []

    def fake_call(command, log, **options):
        seen.append((command, options))

    monkeypatch.setenv("PG_DIRECT_HOST", "pg-direct.internal")
    monkeypatch.setattr(bootstrap_postgres, "call", fake_call)

    bootstrap_postgres.migrate_and_seed_postgres(lambda _msg: None)

    migrate_calls = [opts for name, opts in seen if name == "migrate"]
    assert migrate_calls == [
        {"interactive": False, "verbosity": 1, "database": "default_direct"}
    ]


def test_postgres_endpoints_and_wait_include_direct_host_when_configured(monkeypatch):
    monkeypatch.setenv("PG_DIRECT_HOST", "pg-direct.internal")
    monkeypatch.setenv("PG_DIRECT_PORT", "5433")

    endpoints = bootstrap_postgres.postgres_endpoints(
        {
            "PG_HOST": "pg-direct.internal",
            "PG_PORT": "5432",
            "PG_DIRECT_HOST": "pg-direct.internal",
            "PG_DIRECT_PORT": "5433",
        }
    )
    assert ("Postgres", "pg-direct.internal", 5433) in endpoints

    default_conn = Mock()
    direct_conn = Mock()
    monkeypatch.setattr(bootstrap_postgres, "wait_tcp", lambda *a, **kw: None)
    monkeypatch.setattr(
        bootstrap_postgres,
        "postgres_endpoints",
        lambda env=None: [("Postgres", "pg-direct.internal", 5433)],
    )
    with patch.object(
        bootstrap_postgres,
        "connections",
        {"default": default_conn, "default_direct": direct_conn},
    ):
        bootstrap_postgres.wait_for_postgres(10, lambda _msg: None)

    default_conn.ensure_connection.assert_called_once()
    direct_conn.ensure_connection.assert_called_once()
