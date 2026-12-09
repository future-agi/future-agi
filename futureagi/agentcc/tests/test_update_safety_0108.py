"""Exercise all release-runner outcomes on the PostgreSQL test database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
from io import BytesIO, StringIO
from queue import Queue
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from psycopg import sql
from psycopg.conninfo import make_conninfo

from agentcc import update_safety_0108 as runner
from agentcc.management.commands.update_safety_0108 import Command
from agentcc.tests.test_upstream_client_fk_remedy_0108 import (
    COLUMN,
    MIGRATION,
    REMEDY,
    TABLE,
    _first_body,
    _put_the_leaf_schema_back,
    _run_0108,
    _snapshot,
)
from mcp_server.tests.test_database_probe import test_database_connection
from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS

pytestmark = pytest.mark.django_db(transaction=True)


def _command(capsys, word, *, source=REMEDY):
    stdout, stderr = StringIO(), StringIO()
    if word.startswith("stopped-"):
        with pytest.raises(SystemExit) as stopped:
            call_command(
                "update_safety_0108", "--sql", str(source), stdout=stdout, stderr=stderr
            )
        assert stopped.value.code == 3
    else:
        assert call_command(
            "update_safety_0108", "--sql", str(source), stdout=stdout, stderr=stderr
        ) is None
    assert stdout.getvalue() == f"UPDATE-SAFETY-0108 outcome={word}\n"
    assert stderr.getvalue() == ""
    assert capsys.readouterr() == ("", "")
    return stdout.getvalue()


def _inject_connect(monkeypatch, connect):
    monkeypatch.setattr(runner, "run_remedy", partial(runner.run_remedy, connect=connect))


@contextmanager
def _without_record():
    recorder = MigrationRecorder(connection)
    old_entry = recorder.migration_qs.get(app=MIGRATION[0], name=MIGRATION[1])
    # The guarded ORM collector refuses Django's unregistered recorder model.
    # Remove only this fixture entry via the checked native test connection.
    with test_database_connection() as native:
        native.execute("DELETE FROM django_migrations WHERE id = %s", (old_entry.pk,))
    try:
        yield
    finally:
        old_entry.save(force_insert=True)


@pytest.fixture
def first_body():
    current, _, _ = _snapshot()
    first = _first_body()
    installed = None
    _run_0108("unapply_migration")
    try:
        _run_0108("apply_migration", first)
        installed = first
        before = _snapshot()
        assert before[0]["constraints"][before[2]]["confdeltype"] == "a"
        yield before
    finally:
        _put_the_leaf_schema_back(current, installed, [])


def _fk_rows():
    with test_database_connection() as native:
        return native.execute(
            """
            SELECT c.* FROM pg_constraint c
              JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
             WHERE c.conrelid = %s::regclass AND c.contype = 'f' AND a.attname = %s
             ORDER BY c.oid
            """,
            (TABLE, COLUMN),
        ).fetchall()


def test_already_cascades_is_rechecked_without_schema_change(capsys):
    before = _snapshot()
    assert before[0]["constraints"][before[2]]["confdeltype"] == "c"
    for _ in range(2):
        _command(capsys, "already-cascades")
        assert _snapshot() == before


def test_applied_from_stdin_then_already_cascades(capsys, monkeypatch, first_body):
    assert "update_safety_0108" in OPERATOR_STARTUP_MUTATION_COMMANDS
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(REMEDY.read_bytes())))
    # Exercise Django's real argv handler (including its success exit behavior).
    Command().run_from_argv(["manage.py", "update_safety_0108", "--sql", "-"])
    assert capsys.readouterr() == ("UPDATE-SAFETY-0108 outcome=applied\n", "")
    repaired = _snapshot()
    assert repaired[0]["constraints"][first_body[2]]["confdeltype"] == "c"
    assert repaired[1] != first_body[1]
    _command(capsys, "already-cascades")
    assert _snapshot() == repaired


def test_not_applicable_when_0108_is_unapplied(capsys):
    current, _, _ = _snapshot()
    _run_0108("unapply_migration")
    try:
        with _without_record():
            assert _fk_rows() == []
            _command(capsys, "not-applicable")
            assert _fk_rows() == []
    finally:
        _put_the_leaf_schema_back(current, None, [])


@pytest.mark.parametrize("word", ["stopped-sql-changed", "stopped-sql-shape"])
def test_untrusted_or_malformed_sql_does_not_connect(capsys, monkeypatch, tmp_path, word):
    before = _fk_rows()
    contents = REMEDY.read_bytes()[:-2] + b"!\n"
    path = tmp_path / "untrusted.sql"
    path.write_bytes(contents)
    if word == "stopped-sql-shape":
        monkeypatch.setattr(runner, "SQL_SHA256", sha256(contents).hexdigest())
    attempted = []
    _inject_connect(monkeypatch, lambda: attempted.append(True))
    _command(capsys, word, source=path)
    assert attempted == []
    assert _fk_rows() == before


def test_stopped_applied_state_mismatch(capsys):
    with _without_record():
        before = _fk_rows()
        _command(capsys, "stopped-applied-state-mismatch")
        assert _fk_rows() == before
        assert not MigrationRecorder(connection).migration_qs.filter(
            app=MIGRATION[0], name=MIGRATION[1]
        ).exists()


@pytest.mark.parametrize(
    "setup, word",
    [
        ("SET search_path TO pg_catalog", "stopped-tables-not-found"),
        ("CREATE TEMP TABLE django_migrations (id integer)", "stopped-schema-mismatch"),
        ("SET default_transaction_read_only TO on", "stopped-database-error"),
        ("SET client_min_messages TO warning", "stopped-no-outcome"),
    ],
)
def test_stopped_in_dedicated_session(capsys, monkeypatch, first_body, setup, word):
    def connect():
        native = test_database_connection()
        try:
            native.execute(setup)
        except BaseException:
            native.close()
            raise
        return native

    before = _fk_rows()
    _inject_connect(monkeypatch, connect)
    _command(capsys, word)
    # In particular, suppressed NOTICEs must roll back a completed ALTER.
    assert _fk_rows() == before
    assert _snapshot() == first_body


@pytest.mark.parametrize(
    "replace, clause, word",
    [
        (False, "DEFERRABLE INITIALLY DEFERRED", "stopped-key-count"),
        (True, "NOT DEFERRABLE", "stopped-key-shape"),
        (True, "ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED", "stopped-key-action"),
    ],
)
def test_stopped_on_foreign_key_drift(capsys, first_body, replace, clause, word):
    schema, _, name = first_body
    original = schema["constraints"][name]["definition"]
    key = sql.Identifier(name)
    offender = key if replace else sql.Identifier("synthetic_duplicate_0108_fk")
    drop = sql.SQL("ALTER TABLE agentcc_mcp_upstream_client DROP CONSTRAINT {}")
    add = sql.SQL("ALTER TABLE agentcc_mcp_upstream_client ADD CONSTRAINT {} {}")
    definition = sql.SQL(
        "FOREIGN KEY (app_organization_id) REFERENCES accounts_organization(id) " + clause
    )
    with test_database_connection() as native:
        with native.transaction():
            if replace:
                native.execute(drop.format(key))
            native.execute(add.format(offender, definition))
        try:
            before = _fk_rows()
            _command(capsys, word)
            assert _fk_rows() == before
        finally:
            with native.transaction():
                native.execute(drop.format(offender))
                if replace:
                    native.execute(add.format(key, sql.SQL(original)))


def test_stopped_lock_timeout(capsys, first_body):
    before = _fk_rows()
    with test_database_connection() as holder, holder.transaction():
        holder.execute("LOCK TABLE agentcc_mcp_upstream_client IN ACCESS SHARE MODE")
        _command(capsys, "stopped-lock-timeout")
    assert _fk_rows() == before
    assert _snapshot() == first_body


def _take_advisory_lock(native):
    native.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (runner.ADVISORY_LOCK_KEY,))


def test_stopped_statement_timeout_on_advisory_lock(capsys, monkeypatch, first_body):
    before = _fk_rows()
    monkeypatch.setattr(runner, "STATEMENT_TIMEOUT", "50ms")
    with test_database_connection() as holder, holder.transaction():
        _take_advisory_lock(holder)
        _command(capsys, "stopped-statement-timeout")
    assert _fk_rows() == before
    assert _snapshot() == first_body


def test_concurrent_runners_apply_exactly_once(first_body):
    start = Barrier(3, timeout=10)
    pids = Queue()
    contents = REMEDY.read_bytes()

    def connect():
        native = test_database_connection(lock_timeout="0")
        pids.put(native.info.backend_pid)
        return native

    def run():
        start.wait()
        return runner.run_remedy(contents, connect=connect)

    with ThreadPoolExecutor(max_workers=2) as pool, test_database_connection() as holder:
        with holder.transaction():
            _take_advisory_lock(holder)
            futures = [pool.submit(run) for _ in range(2)]
            start.wait()
            waiting_pids = [pids.get(timeout=10) for _ in futures]
            deadline = monotonic() + 10
            while True:
                (blocked,) = holder.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
                    " AND NOT granted AND pid = ANY(%s)",
                    (waiting_pids,),
                ).fetchone()
                if blocked == 2:
                    break
                assert monotonic() < deadline, "both runners must reach the advisory lock"
                sleep(0.01)
        assert sorted(future.result(timeout=10) for future in futures) == [
            "already-cascades",
            "applied",
        ]
    repaired = _snapshot()
    assert repaired[0]["constraints"][first_body[2]]["confdeltype"] == "c"
    assert repaired[1] != first_body[1]


def test_stopped_errors_never_expose_a_synthetic_dsn(capsys, caplog, monkeypatch):
    marker = "synthetic-PW-MARKER-0108"
    role = f"synthetic_0108_{uuid4().hex}"
    search_path_marker = "synthetic_search_path_marker_0108"
    before = _fk_rows()
    with test_database_connection() as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(marker)
            )
        )
        try:
            for password, word in (
                (marker, "stopped-tables-not-found"),
                (f"wrong-{marker}", "stopped-connection-failed"),
            ):
                dsn = make_conninfo(
                    admin.info.dsn,
                    user=role,
                    password=password,
                    options=f"-c search_path={search_path_marker},pg_catalog",
                )
                connect = partial(psycopg.connect, dsn, autocommit=True)
                with monkeypatch.context() as patch, caplog.at_level("DEBUG"):
                    caplog.clear()
                    outcome = runner.run_remedy(REMEDY.read_bytes(), connect=connect)
                    assert outcome == word
                    _inject_connect(patch, connect)
                    line = _command(capsys, word)
                    observed = outcome + line + caplog.text
                    assert marker not in observed
                    assert dsn not in observed
                    assert admin.info.host not in observed
                    assert search_path_marker not in observed
                    assert not caplog.records
                assert _fk_rows() == before
        finally:
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


class _LostCommitAcknowledgement:
    """Delegate to a real session; lose the reply to the pinned COMMIT."""

    def __init__(self, native, *, after_commit):
        object.__setattr__(self, "_native", native)
        object.__setattr__(self, "_after_commit", after_commit)
        object.__setattr__(self, "commits", [])

    def __getattr__(self, name):
        return getattr(self._native, name)

    def __setattr__(self, name, value):
        setattr(self._native, name, value)

    def execute(self, query, *args, **kwargs):
        if query == b"COMMIT;":
            self.commits.append(query)
            if self._after_commit:
                self._native.execute(query, *args, **kwargs)
            raise psycopg.OperationalError("synthetic-PW-MARKER-0108 lost acknowledgement")
        return self._native.execute(query, *args, **kwargs)


@pytest.mark.parametrize("after_commit", [True, False], ids=["committed", "not-committed"])
def test_lost_commit_acknowledgement_reports_unknown(capsys, monkeypatch, first_body, after_commit):
    sessions = []

    def connect():
        sessions.append(
            _LostCommitAcknowledgement(test_database_connection(), after_commit=after_commit)
        )
        return sessions[-1]

    _inject_connect(monkeypatch, connect)
    line = _command(capsys, "stopped-commit-unknown")
    assert "synthetic-PW-MARKER-0108" not in line
    assert [len(session.commits) for session in sessions] == [1]
    # Whether or not the server committed, the word must not claim "not changed".
    expected = "c" if after_commit else "a"
    after = _snapshot()
    assert after[0]["constraints"][first_body[2]]["confdeltype"] == expected

