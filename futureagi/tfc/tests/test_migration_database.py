"""Unit and live PostgreSQL 16 tests for ``tfc.migration_database`` and ``migrate``.

Covers:
- ``migration_execution_scope`` for ``default``, ``default_direct``, and
  non-primary aliases.
- Restoration on normal exit, exceptions, ``KeyboardInterrupt``/``SIGINT``, and
  default ``SIGTERM`` (including LIFO unwinding of inner ``transaction.atomic()``).
- Preservation of custom ``SIGTERM`` handlers and ``SIG_IGN``.
- Reentrancy (including nested entry while ``default_direct`` holds an atomic
  transaction) and open-``in_atomic_block`` guard on ``default``.
- Thread isolation and asyncio task isolation under Django's
  ``asgiref.local.Local(thread_critical=True)`` connection handler.
- Management command override (``tfc.management.commands.migrate``),
  ``.ci/e2e_db_migrate.py`` ``emit_post_migrate_signal`` patching compatibility,
  and ``TfcConfig.ready()`` ``MigrationExecutor.migrate`` guard.
- Real PostgreSQL 16 verification of ``simulate.0047``-style DDL + unqualified
  ORM lock-wait prevention, ``simulate.0139``-style unqualified
  ``transaction.atomic()`` + ``select_for_update()``, raw
  ``django.db.connection`` session identity, and post-scope restoration.
"""

from __future__ import annotations

import asyncio
import os
import signal
import threading
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.core.management import get_commands, load_command_class
from django.core.management.commands import migrate as django_migrate
from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor

from simulate.models import AgentDefinition
from tfc.db import fast_migrate
from tfc.migration_database import (
    delegated_database_alias,
    install_migration_database_guard,
    is_migration_database_guard_installed,
    migration_execution_scope,
)
from tfc.routers import ReadReplicaRouter

User = get_user_model()
_MISSING = object()


@pytest.fixture
def replica_configured(settings):
    sentinel = object()
    prior = settings.DATABASES.get("replica", sentinel)
    settings.DATABASES["replica"] = {
        **settings.DATABASES["default"],
        "TEST": {"MIRROR": "default"},
    }
    yield
    if prior is sentinel:
        settings.DATABASES.pop("replica", None)
    else:
        settings.DATABASES["replica"] = prior


def _pg_backend_pid(conn) -> int:
    with conn.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        row = cursor.fetchone()
    assert row is not None
    return int(row[0])


# -- Pure-unit scope, reentrancy, exception, and signal tests ------------


def test_default_scope_pins_router_without_aliasing_connection(replica_configured):
    router = ReadReplicaRouter(opt_in=["ALL_MODELS_USE_READ_REPLICA"])
    default_before = connections["default"]
    direct_conn = connections["default_direct"]
    assert default_before is not direct_conn

    with migration_execution_scope("default"):
        assert delegated_database_alias() == "default"
        assert router.db_for_read(User) == "default"
        assert router.db_for_write(User) == "default"
        assert connections["default"] is default_before

    assert delegated_database_alias() is None
    assert router.db_for_read(User) == "replica"
    assert connections["default"] is default_before


@pytest.mark.parametrize("alias", [None, "replica", "analytics"])
def test_non_primary_aliases_are_noop(replica_configured, alias):
    router = ReadReplicaRouter(opt_in=["User"])
    default_before = connections["default"]

    with migration_execution_scope(alias):
        assert delegated_database_alias() is None
        assert router.db_for_read(User) == "replica"
        assert connections["default"] is default_before

    assert delegated_database_alias() is None
    assert connections["default"] is default_before


def test_default_direct_scope_aliases_and_restores_both_default_states(
    replica_configured,
):
    router = ReadReplicaRouter(opt_in=["ALL_MODELS_USE_READ_REPLICA"])
    direct_conn = connections["default_direct"]

    # Case 1: `default` already initialized -> closed before aliasing and restored after.
    prior_default = connections["default"]
    assert prior_default is not direct_conn
    with (
        mock.patch.object(prior_default, "connection", object()),
        mock.patch.object(prior_default, "close") as close_spy,
    ):
        with migration_execution_scope("default_direct"):
            assert delegated_database_alias() == "default_direct"
            assert connections["default"] is direct_conn
            assert router.db_for_read(User) == "default_direct"
            assert router.db_for_write(User) == "default_direct"
            close_spy.assert_called_once_with()

    assert delegated_database_alias() is None
    assert connections["default"] is prior_default
    assert router.db_for_read(User) == "replica"

    # Case 2: `default` uninitialized before entry -> absent again after exit.
    del connections["default"]
    try:
        assert not hasattr(connections._connections, "default")
        with migration_execution_scope("default_direct"):
            assert connections["default"] is direct_conn
        assert not hasattr(connections._connections, "default")
        assert delegated_database_alias() is None
    finally:
        connections["default"] = prior_default


def test_default_direct_scope_restores_on_exception(replica_configured):
    router = ReadReplicaRouter(opt_in=["User"])
    prior_default = connections["default"]
    direct_conn = connections["default_direct"]

    with pytest.raises(ValueError, match="migration failed"):
        with migration_execution_scope("default_direct"):
            assert connections["default"] is direct_conn
            raise ValueError("migration failed")

    assert delegated_database_alias() is None
    assert connections["default"] is prior_default
    assert router.db_for_read(User) == "replica"


def test_default_direct_scope_restores_on_keyboard_interrupt_and_sigint(
    replica_configured,
):
    router = ReadReplicaRouter(opt_in=["User"])
    prior_default = connections["default"]
    direct_conn = connections["default_direct"]

    # Direct KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        with migration_execution_scope("default_direct"):
            assert connections["default"] is direct_conn
            raise KeyboardInterrupt

    assert delegated_database_alias() is None
    assert connections["default"] is prior_default
    assert router.db_for_read(User) == "replica"

    # Real SIGINT delivered to current process (default_int_handler -> KeyboardInterrupt)
    saved_sigint = signal.getsignal(signal.SIGINT)
    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with pytest.raises(KeyboardInterrupt):
            with migration_execution_scope("default_direct"):
                assert connections["default"] is direct_conn
                os.kill(os.getpid(), signal.SIGINT)
    finally:
        signal.signal(signal.SIGINT, saved_sigint)

    assert delegated_database_alias() is None
    assert connections["default"] is prior_default
    assert router.db_for_read(User) == "replica"


def test_default_direct_scope_restores_on_sigterm_when_sig_dfl(replica_configured):
    router = ReadReplicaRouter(opt_in=["User"])
    prior_default = connections["default"]
    direct_conn = connections["default_direct"]

    saved_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        with pytest.raises(SystemExit) as exc_info:
            with migration_execution_scope("default_direct"):
                assert connections["default"] is direct_conn
                assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
                os.kill(os.getpid(), signal.SIGTERM)

        assert exc_info.value.code == 128 + signal.SIGTERM
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        assert delegated_database_alias() is None
        assert connections["default"] is prior_default
        assert router.db_for_read(User) == "replica"
    finally:
        signal.signal(signal.SIGTERM, saved_sigterm)


def test_default_direct_scope_preserves_custom_sigterm_and_sig_ign():
    saved_sigterm = signal.getsignal(signal.SIGTERM)
    seen: list[int] = []

    def custom_handler(signum, _frame):
        seen.append(signum)

    try:
        signal.signal(signal.SIGTERM, custom_handler)
        with migration_execution_scope("default_direct"):
            assert signal.getsignal(signal.SIGTERM) is custom_handler
        assert signal.getsignal(signal.SIGTERM) is custom_handler

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with migration_execution_scope("default_direct"):
            assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
        assert seen == []
    finally:
        signal.signal(signal.SIGTERM, saved_sigterm)


def test_default_direct_scope_is_reentrant_and_restores_on_outer_exit(
    replica_configured,
):
    prior_default = connections["default"]
    direct_conn = connections["default_direct"]

    with migration_execution_scope("default_direct"):
        assert connections["default"] is direct_conn
        assert delegated_database_alias() == "default_direct"

        # Simulate nested entry while direct_conn is inside an atomic block.
        with mock.patch.object(direct_conn, "in_atomic_block", True):
            with migration_execution_scope("default_direct"):
                assert connections["default"] is direct_conn
                assert delegated_database_alias() == "default_direct"
            # Inner exit must keep outer aliasing intact.
            assert connections["default"] is direct_conn
            assert delegated_database_alias() == "default_direct"

        # Nested `default` scope restores `default_direct` on inner exit.
        with migration_execution_scope("default"):
            assert delegated_database_alias() == "default"
            assert connections["default"] is direct_conn
        assert delegated_database_alias() == "default_direct"
        assert connections["default"] is direct_conn

    assert delegated_database_alias() is None
    assert connections["default"] is prior_default


def test_default_direct_scope_refuses_open_atomic_block_unit():
    prior_default = connections["default"]
    direct_conn = connections["default_direct"]

    with mock.patch.object(prior_default, "in_atomic_block", True):
        with pytest.raises(RuntimeError, match="open atomic transaction"):
            with migration_execution_scope("default_direct"):
                pytest.fail("Should have refused open atomic transaction on default")

    assert delegated_database_alias() is None
    assert connections["default"] is prior_default
    assert connections["default"] is not direct_conn


# -- Thread and async isolation tests ------------------------------------


def test_default_direct_scope_thread_isolation_and_worker_entry():
    main_direct = connections["default_direct"]
    main_entered = threading.Event()
    worker_checked = threading.Event()
    worker_results: dict[str, object] = {}

    def worker():
        try:
            main_entered.wait(timeout=5)
            # While main thread holds default_direct alias, worker thread sees
            # its own unaliased connections and empty ContextVar.
            worker_results["outside_delegated"] = delegated_database_alias()
            worker_default = connections["default"]
            worker_direct = connections["default_direct"]
            worker_results["distinct_from_main_direct"] = (
                worker_default is not main_direct
            )
            worker_results["distinct_from_worker_direct"] = (
                worker_default is not worker_direct
            )

            # Worker thread can also enter its own scope safely without
            # failing on signal.signal() (main-thread-only in Python).
            with migration_execution_scope("default_direct"):
                worker_results["inside_delegated"] = delegated_database_alias()
                worker_results["inside_aliased"] = (
                    connections["default"] is worker_direct
                )
            worker_results["after_delegated"] = delegated_database_alias()
            worker_results["after_restored"] = connections["default"] is worker_default
        finally:
            connections.close_all()
            worker_checked.set()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        with migration_execution_scope("default_direct"):
            assert connections["default"] is main_direct
            main_entered.set()
            assert worker_checked.wait(timeout=5)
            assert connections["default"] is main_direct
    finally:
        main_entered.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert worker_results == {
        "outside_delegated": None,
        "distinct_from_main_direct": True,
        "distinct_from_worker_direct": True,
        "inside_delegated": "default_direct",
        "inside_aliased": True,
        "after_delegated": None,
        "after_restored": True,
    }


def test_default_direct_scope_async_task_isolation(replica_configured):
    router = ReadReplicaRouter(opt_in=["User"])

    async def run():
        scoped_entered = asyncio.Event()
        sibling_checked = asyncio.Event()
        results: dict[str, object] = {}

        async def scoped_task():
            prior_task_default = connections["default"]
            with migration_execution_scope("default_direct"):
                task_direct = connections["default_direct"]
                results["scoped_direct"] = task_direct
                results["scoped_aliased_before"] = connections["default"] is task_direct
                results["scoped_delegated_before"] = delegated_database_alias()
                scoped_entered.set()
                await sibling_checked.wait()
                results["scoped_aliased_after"] = connections["default"] is task_direct
                results["scoped_delegated_after"] = delegated_database_alias()
            results["scoped_restored"] = (
                delegated_database_alias() is None
                and connections["default"] is prior_task_default
            )

        async def sibling_task():
            await scoped_entered.wait()
            results["sibling_delegated"] = delegated_database_alias()
            results["sibling_read_route"] = router.db_for_read(User)
            sibling_default = getattr(connections._connections, "default", _MISSING)
            results["sibling_not_aliased_to_scoped"] = (
                sibling_default is not results["scoped_direct"]
            )
            sibling_checked.set()

        await asyncio.gather(scoped_task(), sibling_task())
        return results

    results = asyncio.run(run())
    assert results["scoped_aliased_before"] is True
    assert results["scoped_delegated_before"] == "default_direct"
    assert results["scoped_aliased_after"] is True
    assert results["scoped_delegated_after"] == "default_direct"
    assert results["scoped_restored"] is True
    assert results["sibling_delegated"] is None
    assert results["sibling_read_route"] == "replica"
    assert results["sibling_not_aliased_to_scoped"] is True


# -- Entry-point wiring tests (migrate command + TfcConfig.ready guard) --


def test_migrate_command_override_and_post_migrate_patch_compatibility():
    assert get_commands()["migrate"] == "tfc"
    cmd = load_command_class("tfc", "migrate")
    assert isinstance(cmd, django_migrate.Command)

    observed: dict[str, object] = {}

    def fake_super_handle(self, *args, **options):
        observed["delegated"] = delegated_database_alias()
        observed["aliased"] = connections["default"] is connections["default_direct"]
        # `.ci/e2e_db_migrate.py` patches `emit_post_migrate_signal` on the
        # stock django.core.management.commands.migrate module; verify it works.
        django_migrate.emit_post_migrate_signal(0, False, options["database"])
        return "ok"

    patched_calls: list[tuple[object, ...]] = []
    with (
        mock.patch.object(django_migrate.Command, "handle", fake_super_handle),
        mock.patch.object(
            django_migrate,
            "emit_post_migrate_signal",
            side_effect=lambda *a, **kw: patched_calls.append(a),
        ),
    ):
        result = cmd.handle(database="default_direct")

    assert result == "ok"
    assert observed == {"delegated": "default_direct", "aliased": True}
    assert patched_calls == [(0, False, "default_direct")]
    assert delegated_database_alias() is None
    assert connections["default"] is not connections["default_direct"]


def test_migrate_command_defaults_to_default_direct_when_pg_direct_host_is_set(
    monkeypatch,
):
    from tfc.management.commands.migrate import preferred_migration_database

    cmd = load_command_class("tfc", "migrate")

    monkeypatch.delenv("PG_DIRECT_HOST", raising=False)
    assert preferred_migration_database() == "default"
    parser_default = cmd.create_parser("manage.py", "migrate")
    assert parser_default.parse_args([]).database == "default"

    monkeypatch.setenv("PG_DIRECT_HOST", "   ")
    assert preferred_migration_database() == "default"

    monkeypatch.setenv("PG_DIRECT_HOST", "pg-direct.internal")
    assert preferred_migration_database() == "default_direct"
    parser_direct = cmd.create_parser("manage.py", "migrate")
    assert parser_direct.parse_args([]).database == "default_direct"
    # Explicit --database=default still overrides the automatic direct choice.
    assert parser_direct.parse_args(["--database", "default"]).database == "default"

    observed: dict[str, object] = {}

    def fake_super_handle(self, *args, **options):
        observed["database"] = options["database"]
        observed["delegated"] = delegated_database_alias()
        return "ok"

    with mock.patch.object(django_migrate.Command, "handle", fake_super_handle):
        assert cmd.handle() == "ok"

    assert observed == {
        "database": "default_direct",
        "delegated": "default_direct",
    }
    assert delegated_database_alias() is None


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
def test_executor_guard_installed_idempotent_and_independent_of_fast_migrate():
    assert is_migration_database_guard_installed() is True
    assert install_migration_database_guard() is True

    # `MigrationExecutor(None)` (used by dry-run/makemigrations checks) stays safe.
    none_executor = MigrationExecutor(None)
    with (
        mock.patch.object(none_executor.recorder, "ensure_schema"),
        mock.patch.object(none_executor.recorder, "has_table", return_value=False),
    ):
        assert none_executor.migrate([]) is not None
    assert delegated_database_alias() is None

    # Direct `MigrationExecutor(connections["default_direct"]).migrate(...)`
    # activates `migration_execution_scope("default_direct")` even when
    # `FI_FAST_MIGRATE=0`.
    observed: dict[str, object] = {}
    direct_conn = connections["default_direct"]

    executor = MigrationExecutor(direct_conn)
    orig_ensure_schema = executor.recorder.ensure_schema

    def spy_ensure_schema():
        observed["delegated"] = delegated_database_alias()
        observed["aliased"] = connections["default"] is direct_conn
        return orig_ensure_schema()

    with (
        mock.patch.dict(os.environ, {fast_migrate.ENV_VAR: "0"}),
        mock.patch.object(
            executor.recorder,
            "ensure_schema",
            side_effect=spy_ensure_schema,
        ),
    ):
        executor.migrate([])

    assert observed == {"delegated": "default_direct", "aliased": True}
    assert delegated_database_alias() is None
    assert connections["default"] is not direct_conn


# -- Real PostgreSQL 16 integration tests --------------------------------


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
def test_pg16_default_direct_prevents_0047_style_ddl_orm_self_deadlock(
    replica_configured, settings
):
    """Holding ACCESS EXCLUSIVE on default_direct + unqualified ORM read succeeds."""
    settings.READ_REPLICA_OPT_IN = ["ALL_MODELS_USE_READ_REPLICA"]
    direct_conn = connections["default_direct"]

    with migration_execution_scope("default_direct"):
        with transaction.atomic(using="default_direct"):
            direct_pid = _pg_backend_pid(direct_conn)
            with direct_conn.cursor() as cursor:
                cursor.execute(
                    'LOCK TABLE "simulate_agent_definition" IN ACCESS EXCLUSIVE MODE'
                )
            # Unqualified ORM query (simulate.0047 pattern) must execute on the
            # exact same PG session holding the AccessExclusiveLock.
            _ = list(AgentDefinition.objects.all()[:1])
            default_pid_inside = _pg_backend_pid(connections["default"])
            assert default_pid_inside == direct_pid

    assert delegated_database_alias() is None
    assert connections["default"] is not direct_conn


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
def test_pg16_default_direct_supports_0139_style_atomic_select_for_update(
    replica_configured, settings
):
    """Unqualified transaction.atomic() + select_for_update() works without error,
    and SIGTERM unwinds inner atomic() cleanly in LIFO order."""
    settings.READ_REPLICA_OPT_IN = ["ALL_MODELS_USE_READ_REPLICA"]
    direct_conn = connections["default_direct"]

    with migration_execution_scope("default_direct"):
        direct_pid = _pg_backend_pid(direct_conn)
        with transaction.atomic():
            assert direct_conn.in_atomic_block is True
            rows = list(AgentDefinition._base_manager.select_for_update()[:1])
            assert isinstance(rows, list)
            assert _pg_backend_pid(connections["default"]) == direct_pid
        assert direct_conn.in_atomic_block is False

    # Verify SIGTERM inside an unqualified transaction.atomic() rolls back
    # cleanly on direct_conn without TransactionManagementError.
    saved_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        with pytest.raises(SystemExit) as exc_info:
            with migration_execution_scope("default_direct"):
                with transaction.atomic():
                    assert direct_conn.in_atomic_block is True
                    os.kill(os.getpid(), signal.SIGTERM)
        assert exc_info.value.code == 128 + signal.SIGTERM
        assert direct_conn.in_atomic_block is False
        assert connections["default"] is not direct_conn
        assert delegated_database_alias() is None
    finally:
        signal.signal(signal.SIGTERM, saved_sigterm)


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
def test_pg16_raw_django_db_connection_shares_session_and_restores_post_scope(
    replica_configured,
):
    """Raw ``from django.db import connection`` (model_hub.0115 / tracer.0087)
    uses the single default_direct PG backend, then restores distinct sessions."""
    router = ReadReplicaRouter(opt_in=["ALL_MODELS_USE_READ_REPLICA"])
    direct_conn = connections["default_direct"]

    with migration_execution_scope("default_direct"):
        direct_pid = _pg_backend_pid(direct_conn)
        raw_conn_pid = _pg_backend_pid(connection)
        assert raw_conn_pid == direct_pid
        assert router.db_for_read(User) == "default_direct"

    assert connections["default"] is not direct_conn
    assert delegated_database_alias() is None
    assert router.db_for_read(User) == "replica"

    # After exiting, `default` and `default_direct` are distinct PG sessions again.
    post_direct_pid = _pg_backend_pid(connections["default_direct"])
    post_default_pid = _pg_backend_pid(connections["default"])
    assert post_default_pid != post_direct_pid


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
def test_pg16_open_atomic_block_on_default_refused():
    """Entering default_direct scope while default has a live PG transaction raises."""
    with transaction.atomic(using="default"):
        assert connections["default"].in_atomic_block is True
        with pytest.raises(RuntimeError, match="open atomic transaction"):
            with migration_execution_scope("default_direct"):
                pytest.fail("Must refuse aliasing while default has an open tx")
        # Outer transaction on `default` remains intact and usable.
        assert connections["default"].in_atomic_block is True
        assert _pg_backend_pid(connections["default"]) > 0


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
def test_pg16_direct_migration_executor_on_default_direct():
    """Direct ``MigrationExecutor(connections["default_direct"]).migrate([])``
    runs cleanly on live PG16 and restores connection state afterward."""
    direct_conn = connections["default_direct"]
    executor = MigrationExecutor(direct_conn)
    state = executor.migrate([])
    assert state is not None
    assert delegated_database_alias() is None
    assert connections["default"] is not direct_conn
