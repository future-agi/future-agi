"""Tests for resumable PostgreSQL concurrent index migrations."""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

import pytest
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.operations import (
    AddIndexConcurrently,
    RemoveIndexConcurrently,
)
from django.db import (
    IntegrityError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    connections,
    migrations,
    models,
)
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ModelState, ProjectState
from django.db.models.fields.json import KeyTextTransform

from tfc.db import concurrent_indexes

APP = "tfc_concurrent_index_probe"


# ---------------------------------------------------------------------------
# Pure unit tests (no database required)
# ---------------------------------------------------------------------------


def test_installed_at_startup_and_idempotent():
    wrapped = (
        AddIndexConcurrently.database_forwards,
        AddIndexConcurrently.database_backwards,
        RemoveIndexConcurrently.database_forwards,
        RemoveIndexConcurrently.database_backwards,
    )
    assert all(getattr(method, concurrent_indexes._MARK, False) for method in wrapped)
    assert concurrent_indexes.install_resumable_concurrent_indexes() is True
    assert (
        AddIndexConcurrently.database_forwards,
        AddIndexConcurrently.database_backwards,
        RemoveIndexConcurrently.database_forwards,
        RemoveIndexConcurrently.database_backwards,
    ) == wrapped


@pytest.mark.parametrize(
    ("actual", "expected", "is_unique", "method", "nkey", "natt", "table"),
    [
        (
            "CREATE INDEX score_proj_created_live_idx ON public.model_hub_score "
            "USING btree (tracer_project_id, created_at, id) WHERE (NOT deleted)",
            'CREATE INDEX "score_proj_created_live_idx" ON "model_hub_score" '
            '("tracer_project_id", "created_at", "id") WHERE NOT "deleted"',
            False,
            "btree",
            3,
            3,
            "model_hub_score",
        ),
        (
            "CREATE INDEX agentcc_req_metadata_gin ON public.agentcc_request_log "
            "USING gin (metadata jsonb_path_ops)",
            'CREATE INDEX "agentcc_req_metadata_gin" ON "agentcc_request_log" '
            'USING gin ("metadata" jsonb_path_ops)',
            False,
            "gin",
            1,
            1,
            "agentcc_request_log",
        ),
        (
            "CREATE INDEX agentcc_apikey_live_id_idx ON public.agentcc_api_key "
            "USING btree (id) INCLUDE (expires_at, key_hash) "
            "WHERE ((NOT deleted) AND ((status)::text = 'active'::text))",
            'CREATE INDEX "agentcc_apikey_live_id_idx" ON "agentcc_api_key" '
            '("id") INCLUDE ("expires_at", "key_hash") '
            'WHERE (NOT "deleted" AND "status" = \'active\')',
            False,
            "btree",
            1,
            3,
            "agentcc_api_key",
        ),
        (
            "CREATE INDEX idx_sbx_slot_rel_owner ON public.simulate_sandboxslot "
            "USING btree (kind, owner_id, released_at DESC) "
            "WHERE ((NOT deleted) AND ((state)::text = 'released'::text))",
            'CREATE INDEX "idx_sbx_slot_rel_owner" ON "simulate_sandboxslot" '
            '("kind", "owner_id", "released_at" DESC) '
            'WHERE (NOT "deleted" AND "state" = \'released\')',
            False,
            "btree",
            3,
            3,
            "simulate_sandboxslot",
        ),
        (
            "CREATE INDEX idx_hevent_attempt_scen_lseq "
            "ON public.simulate_hosted_harness_event "
            "USING btree (attempt_id, ((payload ->> 'scenario_key'::text)), live_seq) "
            "WHERE (live_seq IS NOT NULL)",
            'CREATE INDEX "idx_hevent_attempt_scen_lseq" '
            'ON "simulate_hosted_harness_event" '
            '("attempt_id", ("payload" ->> \'scenario_key\'), "live_seq") '
            'WHERE "live_seq" IS NOT NULL',
            False,
            "btree",
            3,
            3,
            "simulate_hosted_harness_event",
        ),
        (
            "CREATE INDEX att_derivative_dispatch_due "
            "ON public.tracer_attachmentrecordingderivative "
            "USING btree (available_at, id) "
            "WHERE ((((state)::text = ANY ((ARRAY['queued'::character varying, "
            "'recovering'::character varying, 'writing'::character varying, "
            "'cleanup'::character varying, 'failed'::character varying])::text[])) "
            "OR (((state)::text = 'ready'::text) "
            "AND (unowned_cleanup_due_at IS NOT NULL))))",
            'CREATE INDEX "att_derivative_dispatch_due" '
            'ON "tracer_attachmentrecordingderivative" ("available_at", "id") '
            "WHERE (\"state\" IN ('queued', 'recovering', 'writing', 'cleanup', "
            "'failed') OR (\"state\" = 'ready' "
            'AND "unowned_cleanup_due_at" IS NOT NULL))',
            False,
            "btree",
            2,
            2,
            "tracer_attachmentrecordingderivative",
        ),
        (
            "CREATE INDEX eval_log_pending_due_idx ON public.tracer_evallogger "
            "USING btree (eval_task_id, next_attempt_at NULLS FIRST, created_at, id) "
            "WHERE ((status)::text = 'pending'::text)",
            'CREATE INDEX "eval_log_pending_due_idx" ON "tracer_evallogger" '
            '("eval_task_id", "next_attempt_at" NULLS FIRST, "created_at", "id") '
            "WHERE \"status\" = 'pending'",
            False,
            "btree",
            4,
            4,
            "tracer_evallogger",
        ),
        (
            "CREATE INDEX idx_ff ON public.t USING btree (a) WITH (fillfactor='70')",
            'CREATE INDEX "idx_ff" ON "t" ("a") WITH (fillfactor = 70)',
            False,
            "btree",
            1,
            1,
            "t",
        ),
    ],
)
def test_index_definitions_match_for_equivalent_pg_and_django_sql(
    actual, expected, is_unique, method, nkey, natt, table
):
    info = concurrent_indexes.ExistingIndexInfo(
        schema_name="public",
        is_valid=True,
        is_ready=True,
        is_unique=is_unique,
        access_method=method,
        num_key_atts=nkey,
        num_atts=natt,
        indexdef=actual,
    )
    assert concurrent_indexes._index_definitions_match(info, expected, table_name=table)


@pytest.mark.parametrize(
    ("actual", "expected", "is_unique", "method", "nkey", "natt"),
    [
        (
            "CREATE INDEX idx ON public.t USING btree (b)",
            'CREATE INDEX "idx" ON "t" ("a")',
            False,
            "btree",
            1,
            1,
        ),
        (
            "CREATE INDEX idx ON public.t USING btree (b, a)",
            'CREATE INDEX "idx" ON "t" ("a", "b")',
            False,
            "btree",
            2,
            2,
        ),
        (
            "CREATE INDEX idx ON public.t USING btree (a DESC)",
            'CREATE INDEX "idx" ON "t" ("a")',
            False,
            "btree",
            1,
            1,
        ),
        (
            "CREATE INDEX idx ON public.t USING btree (a NULLS FIRST)",
            'CREATE INDEX "idx" ON "t" ("a")',
            False,
            "btree",
            1,
            1,
        ),
        (
            "CREATE UNIQUE INDEX idx ON public.t USING btree (a)",
            'CREATE INDEX "idx" ON "t" ("a")',
            True,
            "btree",
            1,
            1,
        ),
        (
            "CREATE INDEX idx ON public.t USING hash (a)",
            'CREATE INDEX "idx" ON "t" ("a")',
            False,
            "hash",
            1,
            1,
        ),
        (
            "CREATE INDEX idx ON public.t USING gin (metadata)",
            'CREATE INDEX "idx" ON "t" USING gin ("metadata" jsonb_path_ops)',
            False,
            "gin",
            1,
            1,
        ),
        (
            "CREATE INDEX idx ON public.t USING btree (a) INCLUDE (b)",
            'CREATE INDEX "idx" ON "t" ("a") INCLUDE ("c")',
            False,
            "btree",
            1,
            2,
        ),
        (
            "CREATE INDEX idx ON public.t USING btree (a)",
            'CREATE INDEX "idx" ON "t" ("a") WHERE NOT "deleted"',
            False,
            "btree",
            1,
            1,
        ),
        (
            "CREATE INDEX idx ON public.t USING btree (a) "
            "WHERE ((status)::text = 'archived'::text)",
            'CREATE INDEX "idx" ON "t" ("a") WHERE "status" = \'active\'',
            False,
            "btree",
            1,
            1,
        ),
        (
            "CREATE INDEX idx ON public.t USING btree (((payload ->> 'other'::text)))",
            'CREATE INDEX "idx" ON "t" (("payload" ->> \'scenario_key\'))',
            False,
            "btree",
            1,
            1,
        ),
        (
            "CREATE INDEX idx ON public.t USING btree (a) WITH (fillfactor='80')",
            'CREATE INDEX "idx" ON "t" ("a") WITH (fillfactor = 70)',
            False,
            "btree",
            1,
            1,
        ),
        (
            "UNPARSEABLE DEFINITION",
            'CREATE INDEX "idx" ON "t" ("a")',
            False,
            "btree",
            1,
            1,
        ),
    ],
)
def test_index_definitions_reject_mismatches_and_unparseable_sql(
    actual, expected, is_unique, method, nkey, natt
):
    info = concurrent_indexes.ExistingIndexInfo(
        schema_name="public",
        is_valid=True,
        is_ready=True,
        is_unique=is_unique,
        access_method=method,
        num_key_atts=nkey,
        num_atts=natt,
        indexdef=actual,
    )
    assert not concurrent_indexes._index_definitions_match(
        info, expected, table_name="t"
    )


def test_without_timeouts_lifts_and_restores_on_success_and_error():
    executed: list[tuple[str, list[str] | None]] = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, list(params) if params is not None else None))

        def fetchone(self):
            return ("20s", "15min")

    fake_conn = SimpleNamespace(
        connection=SimpleNamespace(closed=False),
        cursor=lambda: FakeCursor(),
    )

    with concurrent_indexes._without_timeouts(fake_conn):
        pass

    assert executed == [
        (
            "SELECT current_setting('lock_timeout'), "
            "current_setting('statement_timeout')",
            None,
        ),
        ("SELECT set_config(%s, '0', false)", ["lock_timeout"]),
        ("SELECT set_config(%s, '0', false)", ["statement_timeout"]),
        ("SELECT set_config(%s, %s, false)", ["lock_timeout", "20s"]),
        ("SELECT set_config(%s, %s, false)", ["statement_timeout", "15min"]),
    ]

    executed.clear()
    with pytest.raises(RuntimeError, match="boom"):
        with concurrent_indexes._without_timeouts(fake_conn):
            raise RuntimeError("boom")

    assert executed[-2:] == [
        ("SELECT set_config(%s, %s, false)", ["lock_timeout", "20s"]),
        ("SELECT set_config(%s, %s, false)", ["statement_timeout", "15min"]),
    ]


def test_without_timeouts_noops_when_already_zero_and_skips_closed_connection():
    executed: list[tuple[str, list[str] | None]] = []

    class ZeroCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, list(params) if params is not None else None))

        def fetchone(self):
            return ("0", "0")

    zero_conn = SimpleNamespace(
        connection=SimpleNamespace(closed=False),
        cursor=lambda: ZeroCursor(),
    )
    with concurrent_indexes._without_timeouts(zero_conn):
        pass
    assert len(executed) == 1

    # On a fatal error that closes the underlying connection, restore must not
    # mask the original exception.
    raw = SimpleNamespace(closed=False)
    calls = 0

    class ClosingCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            nonlocal calls
            calls += 1

        def fetchone(self):
            return ("20s", "0")

    closing_conn = SimpleNamespace(connection=raw, cursor=lambda: ClosingCursor())
    with pytest.raises(OperationalError, match="server closed"):
        with concurrent_indexes._without_timeouts(closing_conn):
            raw.closed = True
            raise OperationalError("server closed")
    assert calls == 2  # SELECT current_setting + set_config('lock_timeout', '0')


def test_collect_sql_bypasses_catalog_and_timeouts():
    called = []

    def fake_orig(self, app_label, schema_editor, from_state, to_state):
        called.append((app_label, self.model_name))
        return "delegated"

    wrapped = concurrent_indexes._wrap_add_concurrent(fake_orig)
    op = SimpleNamespace(
        model_name="Widget",
        index=SimpleNamespace(name="idx_widget_a"),
        allow_migrate_model=lambda alias, model: True,
    )
    schema_editor = SimpleNamespace(
        connection=SimpleNamespace(vendor="postgresql", alias="default"),
        collect_sql=True,
    )
    state = SimpleNamespace(
        apps=SimpleNamespace(
            get_model=lambda app, name: SimpleNamespace(
                _meta=SimpleNamespace(db_table="t")
            )
        )
    )
    with mock.patch.object(concurrent_indexes, "_inspect_index") as inspect_mock:
        assert wrapped(op, APP, schema_editor, state, state) == "delegated"
    inspect_mock.assert_not_called()
    assert called == [(APP, "Widget")]


# ---------------------------------------------------------------------------
# Live PostgreSQL integration tests
# ---------------------------------------------------------------------------


def _pg_timeouts(connection) -> dict[str, str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('lock_timeout'), "
            "current_setting('statement_timeout')"
        )
        lock_t, stmt_t = cursor.fetchone()
    return {"lock_timeout": lock_t, "statement_timeout": stmt_t}


def _set_pg_timeouts(connection, *, lock_timeout: str, statement_timeout: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('lock_timeout', %s, false)", [lock_timeout])
        cursor.execute(
            "SELECT set_config('statement_timeout', %s, false)", [statement_timeout]
        )


def _index_catalog_row(
    connection, *, table_name: str, index_name: str, schema: str | None = None
):
    with connection.cursor() as cursor:
        if schema is None:
            cursor.execute(
                """
                SELECT i.indisvalid, i.indisready, pg_get_indexdef(c.oid)
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_class t ON t.oid = i.indrelid
                WHERE c.relname = %s
                  AND t.relname = %s
                  AND n.nspname = current_schema()
                  AND t.relnamespace = n.oid
                """,
                [index_name, table_name],
            )
        else:
            cursor.execute(
                """
                SELECT i.indisvalid, i.indisready, pg_get_indexdef(c.oid)
                FROM pg_index i
                JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_class t ON t.oid = i.indrelid
                WHERE c.relname = %s
                  AND t.relname = %s
                  AND n.nspname = %s
                  AND t.relnamespace = n.oid
                """,
                [index_name, table_name, schema],
            )
        return cursor.fetchone()


def _probe_project_state(
    table_name: str, *, include_indexes: list | None = None
) -> ProjectState:
    state = ProjectState()
    state.add_model(
        ModelState(
            app_label=APP,
            name="ProbeRow",
            fields=[
                ("id", models.BigAutoField(primary_key=True)),
                ("code", models.CharField(max_length=64)),
                ("state", models.CharField(max_length=32, default="queued")),
                ("deleted", models.BooleanField(default=False)),
                ("payload", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(null=True)),
            ],
            options={
                "db_table": table_name,
                "indexes": list(include_indexes or []),
            },
        )
    )
    return state


@contextmanager
def _probe_table(alias: str = "default"):
    suffix = uuid.uuid4().hex[:10]
    table_name = f"tfc_cic_probe_{suffix}"
    conn = connections[alias]
    with conn.cursor() as cursor:
        cursor.execute(
            f'CREATE TABLE "{table_name}" ('
            '"id" bigserial PRIMARY KEY, '
            '"code" varchar(64) NOT NULL, '
            "\"state\" varchar(32) NOT NULL DEFAULT 'queued', "
            '"deleted" boolean NOT NULL DEFAULT false, '
            "\"payload\" jsonb NOT NULL DEFAULT '{}'::jsonb, "
            '"created_at" timestamptz NULL'
            ")"
        )
    try:
        yield table_name
    finally:
        with conn.cursor() as cursor:
            cursor.execute(f'DROP TABLE IF EXISTS "{table_name}" CASCADE')


def _apply_non_atomic(
    migration: migrations.Migration,
    state: ProjectState,
    *,
    alias: str = "default",
) -> ProjectState:
    conn = connections[alias]
    try:
        # MigrationExecutor.apply_migration mutates the ProjectState in place;
        # clone it so callers can safely replay migrations against the same state.
        return MigrationExecutor(conn).apply_migration(state.clone(), migration)
    finally:
        MigrationRecorder(conn).record_unapplied(APP, migration.name)


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
@pytest.mark.parametrize("alias", ["default", "default_direct"])
def test_normal_first_run_builds_index_and_restores_timeouts(alias):
    conn = connections[alias]
    original_timeouts = _pg_timeouts(conn)
    with _probe_table(alias) as table_name:
        idx_name = f"{table_name}_code_idx"
        index = models.Index(
            fields=["code", "-created_at"],
            condition=models.Q(deleted=False, state="queued"),
            name=idx_name,
        )
        migration = migrations.Migration("0001_normal_first_run", APP)
        migration.atomic = False
        migration.operations = [
            AddIndexConcurrently(model_name="proberow", index=index)
        ]

        _set_pg_timeouts(conn, lock_timeout="250ms", statement_timeout="30s")
        try:
            _apply_non_atomic(migration, _probe_project_state(table_name), alias=alias)
            assert _pg_timeouts(conn) == {
                "lock_timeout": "250ms",
                "statement_timeout": "30s",
            }
            row = _index_catalog_row(conn, table_name=table_name, index_name=idx_name)
            assert row is not None
            assert row[0] is True and row[1] is True
        finally:
            _set_pg_timeouts(conn, **original_timeouts)


@pytest.mark.django_db(transaction=True, databases=["default", "default_direct"])
def test_invalid_index_from_lock_timeout_recovers_while_reader_open_and_restores_timeouts():
    """Reproduce the hosted lock_timeout + open REPEATABLE READ failure mode.

    1. An open REPEATABLE READ transaction causes a raw concurrent index build
       under a 100ms lock_timeout to fail with LockNotAvailable, stranding an
       INVALID pg_index row.
    2. Re-running the Django AddIndexConcurrently migration while a second
       REPEATABLE READ reader is still open (longer than lock_timeout) lifts
       the timeouts, drops the INVALID index concurrently, rebuilds it validly,
       and restores lock_timeout and statement_timeout afterward.
    """
    conn = connections["default"]
    original_timeouts = _pg_timeouts(conn)
    with _probe_table("default") as table_name:
        idx_name = f"{table_name}_recover_idx"

        thread_errors: list[BaseException] = []

        def _hold_repeatable_read(ready: threading.Event, release: threading.Event):
            blocker = connections["default_direct"]
            try:
                with blocker.cursor() as cur:
                    cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                    cur.execute(f'SELECT count(*) FROM "{table_name}"')
                    ready.set()
                    release.wait(timeout=15)
                    cur.execute("COMMIT")
            except BaseException as exc:  # pragma: no cover - defensive test guard
                thread_errors.append(exc)
                ready.set()
            finally:
                blocker.close()

        # Step 1: strand an INVALID index via lock_timeout behind an open reader.
        ready1 = threading.Event()
        release1 = threading.Event()
        t1 = threading.Thread(
            target=_hold_repeatable_read, args=(ready1, release1), daemon=True
        )
        t1.start()
        assert ready1.wait(timeout=10)
        _set_pg_timeouts(conn, lock_timeout="100ms", statement_timeout="30s")
        try:
            with pytest.raises(OperationalError, match="lock timeout"):
                with conn.cursor() as cur:
                    cur.execute(
                        f'CREATE INDEX CONCURRENTLY "{idx_name}" '
                        f'ON "{table_name}" ("code") WHERE NOT "deleted"'
                    )
        finally:
            release1.set()
            t1.join(timeout=10)

        broken = _index_catalog_row(conn, table_name=table_name, index_name=idx_name)
        assert broken is not None
        assert broken[0] is False  # indisvalid = false

        # Step 2: hold another REPEATABLE READ reader open for 350ms (> 100ms
        # lock_timeout) and run the migration. Our wrapper must lift timeouts,
        # drop the INVALID index, wait cleanly for the reader, rebuild, and
        # restore timeouts.
        ready2 = threading.Event()
        release2 = threading.Event()
        t2 = threading.Thread(
            target=_hold_repeatable_read, args=(ready2, release2), daemon=True
        )
        t2.start()
        assert ready2.wait(timeout=10)
        releaser = threading.Timer(0.35, release2.set)
        releaser.start()

        index = models.Index(
            fields=["code"],
            condition=models.Q(deleted=False),
            name=idx_name,
        )
        migration = migrations.Migration("0002_recover_invalid", APP)
        migration.atomic = False
        migration.operations = [
            AddIndexConcurrently(model_name="proberow", index=index)
        ]

        try:
            _apply_non_atomic(migration, _probe_project_state(table_name))
            assert _pg_timeouts(conn) == {
                "lock_timeout": "100ms",
                "statement_timeout": "30s",
            }
            fixed = _index_catalog_row(conn, table_name=table_name, index_name=idx_name)
            assert fixed is not None
            assert fixed[0] is True and fixed[1] is True
        finally:
            releaser.cancel()
            release2.set()
            t2.join(timeout=10)
            _set_pg_timeouts(conn, **original_timeouts)
        assert not thread_errors


@pytest.mark.django_db(transaction=True)
def test_existing_valid_matching_index_is_kept_across_all_supported_index_shapes():
    """A finished-but-unrecorded valid index matching the expected definition is kept."""
    conn = connections["default"]
    with _probe_table("default") as table_name:
        indexes = [
            models.Index(
                fields=["code", "-created_at"],
                include=["state"],
                condition=models.Q(deleted=False, state__in=["queued", "running"]),
                name=f"{table_name}_partial_inc_idx",
            ),
            models.Index(
                models.F("code"),
                KeyTextTransform("scenario_key", "payload"),
                condition=models.Q(deleted=False),
                name=f"{table_name}_expr_idx",
            ),
            GinIndex(
                fields=["payload"],
                opclasses=["jsonb_path_ops"],
                name=f"{table_name}_gin_idx",
            ),
        ]
        state = _probe_project_state(table_name)
        first = migrations.Migration("0003_first_build", APP)
        first.atomic = False
        first.operations = [
            AddIndexConcurrently(model_name="proberow", index=idx) for idx in indexes
        ]
        # Build all three indexes once, then unrecord (simulating SIGKILL after
        # index creation committed but before django_migrations was written).
        _apply_non_atomic(first, state)

        # Re-applying the exact same migration must succeed and keep all three.
        retry = migrations.Migration("0003_retry_keep", APP)
        retry.atomic = False
        retry.operations = [
            AddIndexConcurrently(model_name="proberow", index=idx) for idx in indexes
        ]
        _apply_non_atomic(retry, state)

        for idx in indexes:
            row = _index_catalog_row(conn, table_name=table_name, index_name=idx.name)
            assert row is not None and row[0] is True and row[1] is True


@pytest.mark.django_db(transaction=True)
def test_existing_valid_different_index_is_refused_and_left_untouched():
    """A valid index with the same name but a different definition must fail clearly."""
    conn = connections["default"]
    original_timeouts = _pg_timeouts(conn)
    with _probe_table("default") as table_name:
        idx_name = f"{table_name}_conflict_idx"
        # Pre-create a valid UNIQUE index on ("state") instead of non-unique ("code").
        with conn.cursor() as cur:
            cur.execute(f'CREATE UNIQUE INDEX "{idx_name}" ON "{table_name}" ("state")')

        index = models.Index(fields=["code"], name=idx_name)
        migration = migrations.Migration("0004_conflict_refused", APP)
        migration.atomic = False
        migration.operations = [
            AddIndexConcurrently(model_name="proberow", index=index)
        ]

        _set_pg_timeouts(conn, lock_timeout="200ms", statement_timeout="15s")
        try:
            with pytest.raises(RuntimeError, match="does not match"):
                _apply_non_atomic(migration, _probe_project_state(table_name))
            # Timeouts remain untouched/restored and the existing index was NOT dropped.
            assert _pg_timeouts(conn) == {
                "lock_timeout": "200ms",
                "statement_timeout": "15s",
            }
            row = _index_catalog_row(conn, table_name=table_name, index_name=idx_name)
            assert row is not None and row[0] is True and "UNIQUE" in row[2]
        finally:
            _set_pg_timeouts(conn, **original_timeouts)


@pytest.mark.django_db(transaction=True)
def test_never_touches_invalid_index_on_another_table_or_another_schema():
    """Same-name INVALID indexes on another table or schema must never be dropped."""
    conn = connections["default"]
    with _probe_table("default") as table_a, _probe_table("default") as table_b:
        # 1. Invalid index with the same name on ANOTHER table in public schema.
        shared_name = f"{table_a}_other_tbl_idx"
        with conn.cursor() as cur:
            cur.execute(f"INSERT INTO \"{table_b}\" (\"code\") VALUES ('dup'), ('dup')")
            with pytest.raises(IntegrityError):
                cur.execute(
                    f'CREATE UNIQUE INDEX CONCURRENTLY "{shared_name}" '
                    f'ON "{table_b}" ("code")'
                )

        other_row = _index_catalog_row(conn, table_name=table_b, index_name=shared_name)
        assert other_row is not None and other_row[0] is False

        migration_other_tbl = migrations.Migration("0005_other_table", APP)
        migration_other_tbl.atomic = False
        migration_other_tbl.operations = [
            AddIndexConcurrently(
                model_name="proberow",
                index=models.Index(fields=["code"], name=shared_name),
            )
        ]
        # Must fail with ProgrammingError (DuplicateTable) without dropping table_b's index.
        with pytest.raises(ProgrammingError):
            _apply_non_atomic(migration_other_tbl, _probe_project_state(table_a))

        still_there = _index_catalog_row(
            conn, table_name=table_b, index_name=shared_name
        )
        assert still_there is not None and still_there[0] is False

        # 2. Invalid index with the same name on a table in ANOTHER schema.
        other_schema = f"tfc_cic_ns_{uuid.uuid4().hex[:8]}"
        cross_schema_idx = f"{table_a}_other_schema_idx"
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{other_schema}"')
            cur.execute(
                f'CREATE TABLE "{other_schema}"."{table_a}" '
                '("id" bigserial PRIMARY KEY, "code" varchar(64) NOT NULL)'
            )
            cur.execute(
                f'INSERT INTO "{other_schema}"."{table_a}" ("code") '
                "VALUES ('dup'), ('dup')"
            )
        try:
            with pytest.raises(IntegrityError):
                with conn.cursor() as cur:
                    cur.execute(
                        f'CREATE UNIQUE INDEX CONCURRENTLY "{cross_schema_idx}" '
                        f'ON "{other_schema}"."{table_a}" ("code")'
                    )
            other_ns_row = _index_catalog_row(
                conn,
                table_name=table_a,
                index_name=cross_schema_idx,
                schema=other_schema,
            )
            assert other_ns_row is not None and other_ns_row[0] is False

            # Building cross_schema_idx in current_schema() succeeds and leaves
            # other_schema's index untouched.
            migration_other_ns = migrations.Migration("0006_other_schema", APP)
            migration_other_ns.atomic = False
            migration_other_ns.operations = [
                AddIndexConcurrently(
                    model_name="proberow",
                    index=models.Index(fields=["code"], name=cross_schema_idx),
                )
            ]
            _apply_non_atomic(migration_other_ns, _probe_project_state(table_a))

            assert (
                _index_catalog_row(
                    conn,
                    table_name=table_a,
                    index_name=cross_schema_idx,
                    schema=other_schema,
                )
                is not None
            )
            local_row = _index_catalog_row(
                conn, table_name=table_a, index_name=cross_schema_idx
            )
            assert local_row is not None and local_row[0] is True
        finally:
            with conn.cursor() as cur:
                cur.execute(f'DROP SCHEMA IF EXISTS "{other_schema}" CASCADE')


@pytest.mark.django_db(transaction=True)
def test_remove_index_concurrently_is_idempotent_when_already_dropped_and_rejects_atomic():
    conn = connections["default"]
    original_timeouts = _pg_timeouts(conn)
    with _probe_table("default") as table_name:
        idx_name = f"{table_name}_rm_idx"
        index = models.Index(fields=["code"], name=idx_name)
        state_before = _probe_project_state(table_name)
        state_with_idx = _probe_project_state(table_name, include_indexes=[index])

        # Removing an index that was already dropped succeeds cleanly.
        rm_mig = migrations.Migration("0007_remove_absent", APP)
        rm_mig.atomic = False
        rm_mig.operations = [
            RemoveIndexConcurrently(model_name="proberow", name=idx_name)
        ]
        _apply_non_atomic(rm_mig, state_with_idx)

        # Building then removing an existing index lifts/restores timeouts and removes it.
        add_mig = migrations.Migration("0007_add_then_remove", APP)
        add_mig.atomic = False
        add_mig.operations = [AddIndexConcurrently(model_name="proberow", index=index)]
        _apply_non_atomic(add_mig, state_before)
        assert (
            _index_catalog_row(conn, table_name=table_name, index_name=idx_name)
            is not None
        )

        _set_pg_timeouts(conn, lock_timeout="150ms", statement_timeout="20s")
        try:
            _apply_non_atomic(rm_mig, state_with_idx)
            assert _pg_timeouts(conn) == {
                "lock_timeout": "150ms",
                "statement_timeout": "20s",
            }
            assert (
                _index_catalog_row(conn, table_name=table_name, index_name=idx_name)
                is None
            )
        finally:
            _set_pg_timeouts(conn, **original_timeouts)

        # Running AddIndexConcurrently inside an atomic migration still raises
        # Django's NotSupportedError.
        atomic_mig = migrations.Migration("0008_atomic_refused", APP)
        atomic_mig.atomic = True
        atomic_mig.operations = [
            AddIndexConcurrently(model_name="proberow", index=index)
        ]
        with pytest.raises(NotSupportedError):
            _apply_non_atomic(atomic_mig, state_before)
