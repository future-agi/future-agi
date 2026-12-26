"""Each atomic migration bounds its lock and statement waits with SET LOCAL."""

from __future__ import annotations

import time

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connections, migrations, transaction
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState

from tfc.db import migration_timeouts

APP = "tfc_migration_timeouts_probe"
LIMITS_SQL = (
    "SELECT name, setting FROM pg_settings "
    "WHERE name IN ('lock_timeout', 'statement_timeout')"
)


def _limits(connection) -> dict[str, str]:
    with connection.cursor() as cursor:
        cursor.execute(LIMITS_SQL)
        return dict(cursor.fetchall())


def _probe(name: str, seen: dict, *, atomic: bool = True, then_sql: str = ""):
    def probe(apps, schema_editor):
        seen.update(_limits(schema_editor.connection))
        if then_sql:
            with schema_editor.connection.cursor() as cursor:
                cursor.execute(then_sql)

    migration = migrations.Migration(name, APP)
    migration.operations = [migrations.RunPython(probe, migrations.RunPython.noop)]
    migration.atomic = atomic
    return migration


def _apply(migration, alias: str = "default") -> None:
    connection = connections[alias]
    try:
        MigrationExecutor(connection).apply_migration(ProjectState(), migration)
    finally:
        MigrationRecorder(connection).record_unapplied(APP, migration.name)


def test_limits_come_from_the_environment(monkeypatch):
    monkeypatch.delenv(migration_timeouts.LOCK_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(migration_timeouts.STATEMENT_TIMEOUT_ENV, raising=False)
    assert migration_timeouts.migration_timeouts() == {
        "lock_timeout": 20000,
        "statement_timeout": 0,
    }

    monkeypatch.setenv(migration_timeouts.LOCK_TIMEOUT_ENV, " 0 ")
    monkeypatch.setenv(migration_timeouts.STATEMENT_TIMEOUT_ENV, "900000")
    assert migration_timeouts.migration_timeouts() == {
        "lock_timeout": 0,
        "statement_timeout": 900000,
    }

    for bad in ("-1", "5s", "1.5"):
        monkeypatch.setenv(migration_timeouts.LOCK_TIMEOUT_ENV, bad)
        with pytest.raises(ImproperlyConfigured, match="whole number of milliseconds"):
            migration_timeouts.migration_timeouts()


def test_installed_at_startup_and_idempotent():
    wrapped = (
        MigrationExecutor.apply_migration,
        MigrationExecutor.unapply_migration,
        BaseDatabaseSchemaEditor.__enter__,
    )
    assert all(getattr(method, migration_timeouts._MARK, False) for method in wrapped)
    assert migration_timeouts.install_migration_timeouts() is True
    assert (
        MigrationExecutor.apply_migration,
        MigrationExecutor.unapply_migration,
        BaseDatabaseSchemaEditor.__enter__,
    ) == wrapped


@pytest.mark.django_db(transaction=True)
def test_an_atomic_migration_sets_the_limits_for_its_own_transaction_only(
    monkeypatch,
):
    monkeypatch.delenv(migration_timeouts.LOCK_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(migration_timeouts.STATEMENT_TIMEOUT_ENV, raising=False)
    connection = connections["default"]
    outside = _limits(connection)
    seen: dict[str, str] = {}

    _apply(_probe("0001_default_limits", seen))

    assert seen == {
        "lock_timeout": "20000",
        "statement_timeout": outside["statement_timeout"],
    }
    # SET LOCAL ended with the migration's transaction: nothing stays on the
    # session (or, behind PgBouncer, on the pooled server connection).
    assert _limits(connection) == outside


@pytest.mark.django_db(transaction=True)
def test_the_environment_overrides_both_limits(monkeypatch):
    monkeypatch.setenv(migration_timeouts.LOCK_TIMEOUT_ENV, "1500")
    monkeypatch.setenv(migration_timeouts.STATEMENT_TIMEOUT_ENV, "60000")
    seen: dict[str, str] = {}

    _apply(_probe("0002_env_limits", seen))

    assert seen == {"lock_timeout": "1500", "statement_timeout": "60000"}


@pytest.mark.django_db(transaction=True)
def test_a_non_atomic_migration_keeps_the_connection_settings(monkeypatch):
    monkeypatch.setenv(migration_timeouts.LOCK_TIMEOUT_ENV, "1500")
    connection = connections["default"]
    outside = _limits(connection)
    seen: dict[str, str] = {}

    _apply(_probe("0003_non_atomic", seen, atomic=False))

    assert seen == outside


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
def test_a_migration_blocked_on_a_lock_fails_within_the_limit(monkeypatch):
    """Another session holds a table; the migration gives up instead of
    queueing every later query on that table behind it."""
    monkeypatch.setenv(migration_timeouts.LOCK_TIMEOUT_ENV, "300")
    blocker = connections["default_direct"]
    seen: dict[str, str] = {}
    migration = _probe(
        "0004_blocked",
        seen,
        then_sql="LOCK TABLE django_content_type IN ACCESS SHARE MODE",
    )

    with transaction.atomic(using="default_direct"):
        with blocker.cursor() as cursor:
            cursor.execute("LOCK TABLE django_content_type IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        with pytest.raises(OperationalError, match="lock timeout"):
            _apply(migration)
        waited = time.monotonic() - started

    assert seen["lock_timeout"] == "300"
    assert waited < 10
    assert (APP, migration.name) not in MigrationRecorder(
        connections["default"]
    ).applied_migrations()


@pytest.mark.django_db(transaction=True)
def test_a_bad_limit_fails_before_the_migration_opens_a_transaction(monkeypatch):
    monkeypatch.setenv(migration_timeouts.LOCK_TIMEOUT_ENV, "20s")
    seen: dict[str, str] = {}

    with pytest.raises(ImproperlyConfigured, match="whole number of milliseconds"):
        _apply(_probe("0005_bad_limit", seen))

    assert seen == {}
    assert connections["default"].in_atomic_block is False
