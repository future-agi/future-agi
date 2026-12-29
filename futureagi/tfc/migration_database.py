"""Connection affinity and execution scoping for Django migrations.

Django's model validation, serializer relation fields, many-to-many managers,
unqualified ORM calls, ``transaction.atomic()`` blocks without ``using=``, raw
``django.db.connection`` usage, and ``post_migrate`` receivers resolve the
``default`` alias (or ``replica`` via ``ReadReplicaRouter``) even when
``manage.py migrate --database=default_direct`` is running DDL on
``default_direct``.

In an atomic migration, DDL on ``default_direct`` holds an
``AccessExclusiveLock`` in an uncommitted transaction. Any unqualified ORM read
or write that opens a second PostgreSQL session on ``default`` blocks forever
behind that lock (self-deadlock), while unqualified ``transaction.atomic()``
paired with router-delegated ``select_for_update()`` raises
``TransactionManagementError``.

This module provides two cooperating layers:

1. ContextVar delegation (``delegated_database_alias``, ``migration_database``,
   ``executor_alias_scope``) consulted by ``ReadReplicaRouter.db_for_read`` and
   ``db_for_write`` so router-mediated ORM calls stay on the active writable
   migration alias (and never hit ``replica``).
2. Reentrant ``migration_execution_scope(database)`` wired at both
   ``tfc.management.commands.migrate.Command`` and
   ``MigrationExecutor.migrate`` (via ``install_migration_database_guard``).
   For ``default_direct``, it aliases ``connections._connections.default`` to
   ``connections["default_direct"]`` for the duration of the scope so every
   code path in the migration shares the single ``default_direct`` PostgreSQL
   session.

Thread and async safety:
    Django's ``connections._connections`` is an ``asgiref.local.Local`` with
    ``thread_critical=True``. In synchronous threads it uses
    ``threading.local()`` storage, so aliasing ``default`` affects only the
    calling thread (background threads keep their own unaliased connections and
    never share a non-thread-safe psycopg handle). In async event-loop threads
    ``Local(thread_critical=True)`` switches to a per-thread ``ContextVar``
    mirroring ``_alias``, so sibling coroutines remain isolated as well.

Signal safety:
    ``SIGINT`` raises ``KeyboardInterrupt``, which runs Python ``finally``
    blocks normally. Default ``SIGTERM`` (``signal.SIG_DFL``) would terminate
    the process without unwinding ``finally`` blocks; on the main thread when
    ``SIGTERM`` is ``SIG_DFL``, ``migration_execution_scope("default_direct")``
    temporarily converts ``SIGTERM`` into ``SystemExit(128 + SIGTERM)`` (after
    restoring ``SIG_DFL`` so a second ``SIGTERM`` exits immediately) so inner
    ``transaction.atomic()`` blocks and the outer scope unwind in LIFO order.
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper

_WRITABLE_MIGRATION_ALIASES: frozenset[str] = frozenset({"default", "default_direct"})

_alias: ContextVar[str | None] = ContextVar("migration_delegate_database", default=None)


@dataclass
class _GuardState:
    installed: bool = False
    orig_executor_migrate: Any = None
    guard_wrapper: Any = None


_GUARD_LOCK = threading.Lock()
_GUARD = _GuardState()


def _patch_attr(target: Any, attr_name: str, replacement: Any) -> Any:
    original = getattr(target, attr_name)
    setattr(target, attr_name, replacement)
    return original


def _get_initialized_connection(handler: Any, alias: str) -> BaseDatabaseWrapper | None:
    local_store = getattr(handler, "_connections", None)
    if local_store is None:
        return None
    conn: BaseDatabaseWrapper | None = getattr(local_store, alias, None)
    return conn


def delegated_database_alias() -> str | None:
    """Return the active migration database alias for the current context, or None."""
    return _alias.get()


def migration_database(function):
    """Honor a helper's keyword-only ``using=None`` without changing live calls."""

    @wraps(function)
    def bound(*args, **kwargs):
        using = kwargs.get("using")
        if using is None:
            return function(*args, **kwargs)
        if using not in _WRITABLE_MIGRATION_ALIASES:
            raise ValueError("Migration helpers require a writable migration alias")
        token = _alias.set(using)
        try:
            return function(*args, **kwargs)
        finally:
            _alias.reset(token)

    return bound


@contextmanager
def executor_alias_scope(schema_editor) -> Iterator[None]:
    """Keep a RunPython body's implicit ORM on its executor connection.

    Direct callers passing None retain their existing routing. This scope adds
    no transaction boundary and does not override explicit ORM aliases.
    """
    if schema_editor is None:
        yield
        return
    using = schema_editor.connection.alias
    if using not in _WRITABLE_MIGRATION_ALIASES:
        raise ValueError("Migration helpers require a writable migration alias")
    token = _alias.set(using)
    try:
        yield
    finally:
        _alias.reset(token)


@contextmanager
def migration_execution_scope(database: str | None) -> Iterator[None]:
    """Scope migration execution to ``database`` without editing migrations.

    - For ``"default"``: sets ``delegated_database_alias()`` to ``"default"`` so
      ``ReadReplicaRouter`` never routes migration reads to ``replica``.
    - For ``"default_direct"``: sets ``delegated_database_alias()`` to
      ``"default_direct"`` AND aliases ``connections._connections.default`` to
      ``connections["default_direct"]`` for the duration of the scope so raw
      ``django.db.connection``, unqualified ``transaction.atomic()``, explicit
      ``.using("default")``, and ORM calls all share the single
      ``default_direct`` session. Reentrant and restored in ``finally`` on
      normal exit, exceptions, ``KeyboardInterrupt``/``SIGINT``, and default
      ``SIGTERM``. Refuses with ``RuntimeError`` if ``connections["default"]``
      already has an open ``in_atomic_block`` transaction.
    - For ``None`` or any other alias: complete no-op (preserves multi-DB
      isolation).
    """
    if database not in _WRITABLE_MIGRATION_ALIASES:
        yield
        return

    if database == "default":
        token = _alias.set("default")
        try:
            yield
        finally:
            _alias.reset(token)
        return

    from django.db import connections

    direct_conn = connections["default_direct"]
    prior_default = _get_initialized_connection(connections, "default")
    if prior_default is direct_conn:
        # Reentrant entry inside an already-aliased scope in this thread/task:
        # keep the outer alias and signal disposition intact.
        token = _alias.set("default_direct")
        try:
            yield
        finally:
            _alias.reset(token)
        return

    if prior_default is not None and getattr(prior_default, "in_atomic_block", False):
        raise RuntimeError(
            "Cannot enter migration_execution_scope('default_direct') while "
            "connections['default'] has an open atomic transaction."
        )

    if (
        prior_default is not None
        and getattr(prior_default, "connection", None) is not None
    ):
        prior_default.close()

    token = _alias.set("default_direct")
    installed_sigterm_handler: Any = None
    prior_sigterm: Any = None

    try:
        connections["default"] = direct_conn
        if threading.current_thread() is threading.main_thread():
            current_sigterm = signal.getsignal(signal.SIGTERM)
            if current_sigterm is signal.SIG_DFL:
                prior_sigterm = current_sigterm

                def _on_sigterm(signum: int, _frame: Any) -> None:
                    # Restore SIG_DFL immediately so a second SIGTERM during
                    # teardown terminates promptly, then unwind via SystemExit
                    # so inner atomic blocks and our finally block restore state
                    # in LIFO order.
                    signal.signal(signum, signal.SIG_DFL)
                    raise SystemExit(128 + signum)

                installed_sigterm_handler = _on_sigterm
                signal.signal(signal.SIGTERM, _on_sigterm)
        yield
    finally:
        if (
            installed_sigterm_handler is not None
            and threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) is installed_sigterm_handler
        ):
            signal.signal(signal.SIGTERM, prior_sigterm)
        if prior_default is None:
            if _get_initialized_connection(connections, "default") is direct_conn:
                try:
                    del connections["default"]
                except AttributeError:
                    pass
        else:
            connections["default"] = prior_default
        _alias.reset(token)


def is_migration_database_guard_installed() -> bool:
    """Return True when ``MigrationExecutor.migrate`` is wrapped by this guard."""
    return _GUARD.installed


def install_migration_database_guard() -> bool:
    """Wrap ``MigrationExecutor.migrate`` in ``migration_execution_scope``.

    Idempotent and independent of ``FI_FAST_MIGRATE``. Protects direct
    ``MigrationExecutor(connections["default_direct"]).migrate(...)`` callers
    in addition to the ``manage.py migrate`` command wrapper.
    """
    from django.db.migrations.executor import MigrationExecutor

    with _GUARD_LOCK:
        if _GUARD.installed:
            return True

        orig_migrate = MigrationExecutor.migrate

        @wraps(orig_migrate)
        def _guarded_executor_migrate(self, *args, **kwargs):
            connection = getattr(self, "connection", None)
            database = (
                getattr(connection, "alias", None) if connection is not None else None
            )
            with migration_execution_scope(database):
                return orig_migrate(self, *args, **kwargs)

        _patch_attr(MigrationExecutor, "migrate", _guarded_executor_migrate)
        _GUARD.orig_executor_migrate = orig_migrate
        _GUARD.guard_wrapper = _guarded_executor_migrate
        _GUARD.installed = True
        return True


def uninstall_migration_database_guard() -> None:
    """Restore the prior ``MigrationExecutor.migrate`` when our wrapper is topmost."""
    from django.db.migrations.executor import MigrationExecutor

    with _GUARD_LOCK:
        if not _GUARD.installed:
            return
        if getattr(MigrationExecutor, "migrate", None) is _GUARD.guard_wrapper:
            _patch_attr(MigrationExecutor, "migrate", _GUARD.orig_executor_migrate)
        _GUARD.orig_executor_migrate = None
        _GUARD.guard_wrapper = None
        _GUARD.installed = False
