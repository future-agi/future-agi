"""Bounded lock and statement waits for each migration the executor runs.

A migration's DDL takes table locks. On a busy table it waits behind open
transactions, and while it waits every new query on that table queues behind
it, so a migration with no ``lock_timeout`` stalls live reads and writes for as
long as the oldest open transaction lasts. ``default_direct`` sets
``lock_timeout`` when it connects (``PG_MIGRATION_LOCK_TIMEOUT_MS``), but
``migrate`` on ``default`` goes through PgBouncer in transaction mode, where a
startup option is refused and a session ``SET`` stays on the pooled server
connection for the next client.

So each atomic migration sets its own limits with ``SET LOCAL`` (as
``set_config(name, value, true)``) as the first statement of its transaction,
on the connection the executor migrates, whatever its alias. The limits end
with that transaction, so nothing reaches the pool.

- ``PG_MIGRATION_LOCK_TIMEOUT_MS`` (default 20000): ``lock_timeout``. A
  migration that cannot take a lock within it fails with ``LockNotAvailable``
  and rolls back whole; run ``migrate`` again once the blocking transaction
  has ended.
- ``PG_MIGRATION_STATEMENT_TIMEOUT_MS`` (default 0): ``statement_timeout``.
  Off by default: a backfill on a large install may run long, and cutting it
  off would fail the same upgrade on every retry.
- ``0`` leaves the server's (or the connection's) own value for that limit; a
  value that is not a whole number of milliseconds fails the migration before
  it changes anything.

A non-atomic migration (``atomic = False``) has no transaction of its own. Each
of its ``RunSQL`` operations gets one here, with the same limits: the operation
applies whole, or it stops at the limit and nothing of it stays. SQL that cannot
run inside a transaction, such as a concurrent index build, runs as it is.

Not covered: every other operation of a non-atomic migration keeps the
connection's settings, and databases other than PostgreSQL are left alone.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from contextvars import ContextVar
from functools import wraps
from typing import Any

from django.core.exceptions import ImproperlyConfigured

LOCK_TIMEOUT_ENV = "PG_MIGRATION_LOCK_TIMEOUT_MS"
STATEMENT_TIMEOUT_ENV = "PG_MIGRATION_STATEMENT_TIMEOUT_MS"
DEFAULT_LOCK_TIMEOUT_MS = 20000
DEFAULT_STATEMENT_TIMEOUT_MS = 0

_MARK = "_bounded_by_migration_timeouts"
# The limits of the migration being applied or unapplied, else None.
_running_migration: ContextVar[dict[str, int] | None] = ContextVar(
    "migration_timeouts_running_migration", default=None
)
_LOCK = threading.Lock()
# PostgreSQL refuses these inside a transaction, or they end one themselves.
_NEEDS_NO_TRANSACTION = re.compile(r"\b(?:CONCURRENTLY|VACUUM|REINDEX|COMMIT)\b", re.I)


def _milliseconds(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isdigit():
        raise ImproperlyConfigured(
            f"{name} must be a whole number of milliseconds (0 keeps the "
            f"server's value), not {raw!r}"
        )
    return int(raw)


def migration_timeouts() -> dict[str, int]:
    """The limits, in milliseconds, each atomic migration sets (0 = unchanged)."""
    return {
        "lock_timeout": _milliseconds(LOCK_TIMEOUT_ENV, DEFAULT_LOCK_TIMEOUT_MS),
        "statement_timeout": _milliseconds(
            STATEMENT_TIMEOUT_ENV, DEFAULT_STATEMENT_TIMEOUT_MS
        ),
    }


def set_local_timeouts(
    schema_editor: Any, limits: dict[str, int] | None = None
) -> dict[str, int]:
    """``SET LOCAL`` the limits inside the editor's open migration transaction.

    Returns what was set; nothing outside an atomic PostgreSQL migration.
    """
    connection = schema_editor.connection
    if (
        connection.vendor != "postgresql"
        or not schema_editor.atomic_migration
        or getattr(schema_editor, "collect_sql", False)
        or not connection.in_atomic_block
    ):
        return {}
    return _set_local(connection, migration_timeouts() if limits is None else limits)


def _set_local(connection: Any, limits: dict[str, int]) -> dict[str, int]:
    limits = {name: ms for name, ms in limits.items() if ms}
    if limits:
        with connection.cursor() as cursor:
            for name, ms in limits.items():
                cursor.execute("SELECT set_config(%s, %s, true)", [name, str(ms)])
    return limits


def _during_migration(method: Any) -> Any:
    @wraps(method)
    def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Read (and validate) the limits before the migration opens anything.
        token = _running_migration.set(migration_timeouts())
        try:
            return method(self, *args, **kwargs)
        finally:
            _running_migration.reset(token)

    setattr(run, _MARK, True)
    return run


def _bounded_enter(enter: Any) -> Any:
    @wraps(enter)
    def run(self: Any) -> Any:
        editor = enter(self)
        limits = _running_migration.get()
        if limits is not None:
            try:
                set_local_timeouts(self, limits)
            except BaseException:
                # __exit__ never runs when __enter__ raises: close the
                # migration's transaction here so the connection is not left
                # inside it.
                self.__exit__(*sys.exc_info())
                raise
        return editor

    setattr(run, _MARK, True)
    return run


def _fits_a_transaction(sqls: Any) -> bool:
    """Whether ``sqls`` (text, or a list of texts and ``(text, params)``) may run
    inside a transaction; ``RunSQL.noop`` needs none."""
    statements = [
        item if isinstance(item, str) else item[0]
        for item in ([sqls] if isinstance(sqls, str) else sqls)
    ]
    return any(statements) and not any(map(_NEEDS_NO_TRANSACTION.search, statements))


def _bounded_run_sql(run_sql: Any) -> Any:
    @wraps(run_sql)
    def run(self: Any, schema_editor: Any, sqls: Any) -> Any:
        from django.db import transaction

        connection = schema_editor.connection
        limits = _running_migration.get()
        if (
            limits is None
            or connection.vendor != "postgresql"
            or schema_editor.atomic_migration
            or getattr(schema_editor, "collect_sql", False)
            or connection.in_atomic_block
            or not _fits_a_transaction(sqls)
        ):
            return run_sql(self, schema_editor, sqls)
        with transaction.atomic(using=connection.alias):
            _set_local(connection, limits)
            return run_sql(self, schema_editor, sqls)

    setattr(run, _MARK, True)
    return run


def install_migration_timeouts() -> bool:
    """Wrap Django's executor, schema editor and ``RunSQL`` once (idempotent)."""
    from django.db.backends.base.schema import BaseDatabaseSchemaEditor
    from django.db.migrations.executor import MigrationExecutor
    from django.db.migrations.operations import RunSQL

    targets = (
        (MigrationExecutor, "apply_migration", _during_migration),
        (MigrationExecutor, "unapply_migration", _during_migration),
        (BaseDatabaseSchemaEditor, "__enter__", _bounded_enter),
        # Both directions of the operation run through it.
        (RunSQL, "_run_sql", _bounded_run_sql),
    )
    with _LOCK:
        for owner, name, wrap in targets:
            current = getattr(owner, name)
            if not getattr(current, _MARK, False):
                setattr(owner, name, wrap(current))
    return True
