"""ch25_cluster_migrate against a real ClickHouse: two throwaway databases.

Source and target are single-node native layouts on the test server (the
target cannot be a Replicated/Distributed cluster here: that topology is the
hosted 3x2 job). This proves the copy/reconcile SQL, latest-version and
tombstone semantics, MV-regenerated rollups, idempotence, resume and refusal.
Skips only when the test ClickHouse is unreachable (see conftest).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from conftest import (
    _ch_test_http_port,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse import oss_native_bootstrap as native
from tracer.services.clickhouse.v2 import cluster_migrate as migrate
from tracer.services.clickhouse.v2.cluster_schema import ClusterTopology, native_plan

pytestmark = pytest.mark.integration

PREFIX = os.environ.get("FI_CH_TEST_DATABASE_PREFIX", "test_cluster_migrate_")
P1, P2 = str(uuid.uuid4()), str(uuid.uuid4())
SESSION = str(uuid.uuid4())
DAY = datetime(2026, 9, 1, 3, tzinfo=UTC)
SPAN_COLUMNS = [
    "id",
    "project_id",
    "trace_id",
    "trace_session_id",
    "start_time",
    "_version",
    "is_deleted",
    "created_at",
    "updated_at",
]


def _credentials():
    user = os.environ.get("CH25_USER") or os.environ.get("CH_USERNAME") or "default"
    password = os.environ.get("CH25_PASSWORD") or os.environ.get("CH_PASSWORD") or ""
    return user, password


def _bootstrap(database):
    client = _open_ch_test_http_client(database=database)
    user, password = _credentials()
    native.bootstrap_native(
        client, database=database, ch_user=user, ch_password=password
    )
    return client


def _seed(client, database):
    # Explicit versions: the column default is now64-in-nanoseconds, so a
    # defaulted original would be *newer* than the version-9 rename below.
    traces = [
        [str(uuid.uuid4()), project, DAY + timedelta(days=d), 1]
        for project, d in ((P1, 0), (P1, 1), (P2, 0))
    ]
    client.insert(
        f"{database}.traces",
        traces,
        column_names=["id", "project_id", "created_at", "_version"],
    )
    # A newer version of the first trace (same identity): only it is copied.
    client.insert(
        f"{database}.traces",
        [[traces[0][0], P1, DAY, 9, "renamed"]],
        column_names=["id", "project_id", "created_at", "_version", "name"],
    )
    users = [
        [
            P1,
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            f"user-{n}",
            DAY,
            DAY + timedelta(seconds=n),
        ]
        for n in range(3)
    ]
    client.insert(
        f"{database}.end_users",
        users,
        column_names=[
            "project_id",
            "end_user_id",
            "organization_id",
            "user_id",
            "first_seen",
            "version",
        ],
    )
    client.insert(
        f"{database}.trace_sessions",
        [[P1, SESSION, "s", DAY, DAY]],
        column_names=[
            "project_id",
            "trace_session_id",
            "external_session_id",
            "first_seen",
            "version",
        ],
    )
    client.insert(
        f"{database}.end_user_id_remap",
        [[str(uuid.uuid4()), str(uuid.uuid4())] for _ in range(3)],
        column_names=["old_id", "new_id"],
    )
    spans = []
    for n, (project, day) in enumerate(((P1, 0), (P1, 0), (P1, 1), (P1, 1), (P2, 0))):
        start = DAY + timedelta(days=day, minutes=n)
        spans.append(
            [f"span-{n}", project, traces[0][0], SESSION, start, 1, 0, start, start]
        )
    client.insert(f"{database}.spans", spans, column_names=SPAN_COLUMNS)
    updated = list(spans[0])
    updated[5] = 2
    tombstone = list(spans[1])
    tombstone[5] = 2
    tombstone[6] = 1
    client.insert(f"{database}.spans", [updated, tombstone], column_names=SPAN_COLUMNS)


@pytest.fixture
def databases():
    with (
        _ch_test_owned_database(PREFIX + "src_") as source_db,
        _ch_test_owned_database(PREFIX + "dst_") as target_db,
    ):
        source = _bootstrap(source_db)
        target = _bootstrap(target_db)
        _seed(source, source_db)
        try:
            yield source, target, source_db, target_db
        finally:
            source.close()
            target.close()


@pytest.fixture
def target_database():
    """One bootstrapped database, no source and no seed.

    The replacement proof needs only the target's identity tables. Bootstrapping
    and seeding an unused source costs the shared single-node server more than
    its memory ceiling leaves free (each seeded spans INSERT drives 7
    projections, 27 skip indexes and 3 MVs).
    """
    with _ch_test_owned_database(PREFIX + "dst_") as target_db:
        target = _bootstrap(target_db)
        try:
            yield target, target_db
        finally:
            target.close()


def _plan(source, target, source_db, target_db, **kwargs):
    steps = native_plan(ClusterTopology(target_db, "unused_cluster", "/unused"))
    return migrate.build_plan(
        migrate.ReadOnlySource(source),
        target,
        steps=steps,
        source_database=source_db,
        target_database=target_db,
        window_hours=24,
        batch_rows=kwargs.pop("batch_rows", 2),
        **kwargs,
    )


def _rollup(client, database):
    return client.query(
        f"SELECT countMerge(span_count) FROM {database}.spans_per_session"
    ).first_row[0]


def _all_prints(client, plan, database):
    return {
        window.key: migrate.fingerprint(
            client,
            plan.tables[window.table],
            database,
            plan,
            migrate.Window(window.table, window.project, window.start, window.rows, 1),
        )
        for window in plan.windows
    }


def test_copy_reconcile_and_rollups_regenerate_once(databases, tmp_path, monkeypatch):
    source, target, source_db, target_db = databases
    reader = migrate.ReadOnlySource(source)
    plan = _plan(source, target, source_db, target_db)
    assert set(plan.tables) == {
        "traces",
        "end_users",
        "trace_sessions",
        "end_user_id_remap",
        "trace_session_id_remap",
        "spans",
    }
    assert {"spans_per_session", "spans_hourly_rollup", "trace_count_rollup"} <= set(
        plan.excluded
    )
    assert plan.tables["spans"].mode == "latest" and plan.tables["spans"].mv_source
    before = _all_prints(reader, plan, source_db)
    source_rollup = _rollup(source, source_db)

    checkpoint = migrate.Checkpoint(tmp_path / "ckpt.jsonl", plan.identity)
    stats = migrate.backfill(reader, target, plan, checkpoint, log=lambda line: None)
    assert stats["inserted_chunks"] >= len({w.table for w in plan.windows})
    results = migrate.reconcile(reader, target, plan)
    assert results and all(equal for *_, equal in results), results

    # This isolated single-node test exercises the full-data and receipt gates,
    # not cluster health (covered against the 3x2 fixture). No deployment is switched.
    from tracer.services.clickhouse.v2.cluster_inventory import ROLES

    monkeypatch.setattr(migrate, "cluster_health", lambda *_: [])
    host = os.environ.get("CH25_HOST", "127.0.0.1")
    port = _ch_test_http_port(os.environ).port
    endpoints = dict.fromkeys(ROLES, "disabled")
    endpoints["v2-http"] = [
        {
            "workload": "test-copy",
            "transport": "http",
            "host": host,
            "port": port,
            "database": target_db,
        }
    ]
    ok, report = migrate.cutover_check(
        reader,
        target,
        plan,
        checkpoint,
        watermark="2030-01-01",
        endpoints=endpoints,
        target_endpoint={"host": host, "http_port": port, "database": target_db},
        catalog_database=None,
        topology=None,
    )
    assert ok, report

    # Latest versions only, tombstones preserved, rollups rebuilt by the MV.
    latest = target.query(
        f"SELECT id, _version, is_deleted FROM {target_db}.spans ORDER BY id"
    ).result_rows
    assert latest == [
        ("span-0", 2, 0),
        ("span-1", 2, 1),
        ("span-2", 1, 0),
        ("span-3", 1, 0),
        ("span-4", 1, 0),
    ]
    # Exactly one physical row per trace identity: the newest (renamed) one.
    assert target.query(
        f"SELECT count(), uniqExact(id), countIf(_version = 9), anyIf(name, _version = 9) "
        f"FROM {target_db}.traces"
    ).first_row == (3, 3, 1, "renamed")
    assert source_rollup == 6  # every inserted live version event on the source
    assert _rollup(target, target_db) == 4  # one per copied live identity

    # Idempotent: the same checkpoint skips everything; a lost checkpoint
    # finds every chunk already present and writes nothing.
    again = migrate.backfill(
        reader,
        target,
        plan,
        migrate.Checkpoint(tmp_path / "ckpt.jsonl", plan.identity),
        log=lambda line: None,
    )
    assert again["inserted_chunks"] == 0 and again["skipped_done"] == len(
        list(plan.chunks())
    )
    fresh = migrate.backfill(
        reader,
        target,
        plan,
        migrate.Checkpoint(tmp_path / "lost.jsonl", plan.identity),
        log=lambda line: None,
    )
    assert fresh["inserted_chunks"] == 0 and fresh["already_present"] >= 1
    assert _rollup(target, target_db) == 4

    # Non-destructive: every source statement was a SELECT and nothing changed.
    assert all(
        sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in reader.statements
    )
    assert _all_prints(migrate.ReadOnlySource(source), plan, source_db) == before
    assert _rollup(source, source_db) == source_rollup


@pytest.mark.parametrize(
    "scope",
    [
        {"tables": ["traces"]},
        {"projects": [P1]},
        {"since": (DAY + timedelta(days=1)).isoformat()},
        {"until": (DAY + timedelta(hours=1)).isoformat()},
    ],
)
def test_completed_scoped_copy_never_authorizes_global_cutover(
    databases, tmp_path, scope
):
    # _seed puts spans AND traces in two projects across two days.
    source, target, source_db, target_db = databases
    reader = migrate.ReadOnlySource(source)
    plan = _plan(source, target, source_db, target_db, **scope)
    checkpoint = migrate.Checkpoint(tmp_path / "partial.jsonl", plan.identity)
    migrate.backfill(reader, target, plan, checkpoint, log=lambda _: None)
    assert all(equal for *_, equal in migrate.reconcile(reader, target, plan))
    ok, report = migrate.cutover_check(
        reader,
        target,
        plan,
        checkpoint,
        watermark="2030-01-01",
        endpoints={},
        topology=None,
        target_endpoint={},
        catalog_database=None,
    )
    assert not ok and "unfiltered plan" in report[0]
    full = _plan(source, target, source_db, target_db)
    with pytest.raises(migrate.MigrationError, match="different plan"):
        migrate.Checkpoint(checkpoint.path, full.identity)


def test_resume_refuses_recreated_storage_and_modified_completed_chunk(
    databases, tmp_path
):
    source, target, source_db, target_db = databases
    reader = migrate.ReadOnlySource(source)
    name = "end_user_id_remap"
    plan = _plan(source, target, source_db, target_db, tables=[name])
    receipt = migrate.Checkpoint(tmp_path / "resume.jsonl", plan.identity)
    migrate.backfill(reader, target, plan, receipt, log=lambda _: None)
    # Same schema and name, but a new empty physical table on the same server.
    target.command(f"RENAME TABLE {target_db}.{name} TO {target_db}.saved_remap")
    target.command(f"CREATE TABLE {target_db}.{name} AS {target_db}.saved_remap")
    replacement = _plan(source, target, source_db, target_db, tables=[name])
    with pytest.raises(migrate.MigrationError, match="different plan"):
        migrate.Checkpoint(receipt.path, replacement.identity)
    # An in-process resume (same plan) must also check contents, not skip.
    with pytest.raises(migrate.MigrationError, match="completed chunk differs"):
        migrate.backfill(reader, target, plan, receipt)
    # Restore the original incarnation; change one existing identity without
    # changing the row count. A receipt is not permission to skip these bytes.
    target.command(f"EXCHANGE TABLES {target_db}.{name} AND {target_db}.saved_remap")
    old = target.query(f"SELECT old_id FROM {target_db}.{name} LIMIT 1").first_row[0]
    target.insert(
        f"{target_db}.{name}",
        [[old, str(uuid.uuid4()), datetime(2090, 1, 1, tzinfo=UTC)]],
        column_names=["old_id", "new_id", "version"],
    )
    original = _plan(source, target, source_db, target_db, tables=[name])
    assert original.identity == plan.identity
    with pytest.raises(migrate.MigrationError, match="completed chunk differs"):
        migrate.backfill(
            reader,
            target,
            original,
            migrate.Checkpoint(receipt.path, original.identity),
        )


def test_resume_after_a_failed_chunk_copies_each_row_once(
    databases, tmp_path, monkeypatch
):
    source, target, source_db, target_db = databases
    reader = migrate.ReadOnlySource(source)
    plan = _plan(source, target, source_db, target_db)
    real = migrate.durable_raw_insert
    calls = []

    def flaky(*args, **kwargs):
        calls.append(kwargs["settings"]["insert_deduplication_token"])
        if len(calls) == 3:
            raise ConnectionError("simulated failure before the block was sent")
        return real(*args, **kwargs)

    monkeypatch.setattr(migrate, "durable_raw_insert", flaky)
    path = tmp_path / "resume.jsonl"
    with pytest.raises(ConnectionError):
        migrate.backfill(
            reader,
            target,
            plan,
            migrate.Checkpoint(path, plan.identity),
            log=lambda line: None,
        )
    done_before = len(migrate.Checkpoint(path, plan.identity).done)
    first_run = list(calls)
    retried = []

    def recording(*args, **kwargs):
        retried.append(kwargs["settings"]["insert_deduplication_token"])
        return real(*args, **kwargs)

    monkeypatch.setattr(migrate, "durable_raw_insert", recording)
    stats = migrate.backfill(
        reader,
        target,
        plan,
        migrate.Checkpoint(path, plan.identity),
        log=lambda line: None,
    )
    assert stats["skipped_done"] == done_before
    assert all(equal for *_, equal in migrate.reconcile(reader, target, plan))
    assert _rollup(target, target_db) == 4
    # One distinct token per chunk; the resumed run re-sends the failed chunk
    # with the same token and never re-sends a completed one.
    assert len(set(first_run)) == len(first_run) == 3
    assert retried[0] == first_run[2] and not set(retried) & set(first_run[:2])


def test_partial_target_chunk_is_refused_and_reconcile_reports_it(databases, tmp_path):
    source, target, source_db, target_db = databases
    reader = migrate.ReadOnlySource(source)
    plan = _plan(source, target, source_db, target_db, tables=["spans"], batch_rows=100)
    # A target-only row inside an existing source window (rollup source table).
    start = DAY + timedelta(minutes=30)
    target.insert(
        f"{target_db}.spans",
        [["target-only", P1, str(uuid.uuid4()), SESSION, start, 1, 0, start, start]],
        column_names=SPAN_COLUMNS,
    )
    with pytest.raises(migrate.MigrationError, match="already holds part"):
        migrate.backfill(
            reader,
            target,
            plan,
            migrate.Checkpoint(tmp_path / "p.jsonl", plan.identity),
            log=lambda line: None,
        )
    assert any(not equal for *_, equal in migrate.reconcile(reader, target, plan))


def test_source_readonly_is_enforced_by_the_server(databases):
    source, _, source_db, _ = databases
    with pytest.raises(Exception, match="(?i)readonly"):
        source.command(
            f"INSERT INTO {source_db}.end_user_id_remap (old_id, new_id) VALUES (generateUUIDv4(), generateUUIDv4())",
            settings={"readonly": 2},
        )
    with pytest.raises(migrate.MigrationError):
        migrate.ReadOnlySource(source).query(
            f"ALTER TABLE {source_db}.spans DELETE WHERE 1"
        )


def test_cluster_statements_parse_on_the_pinned_server():
    """Grammar of every generated ON CLUSTER / named-collection statement."""
    from tracer.services.clickhouse.v2 import cluster_runtime as runtime
    from tracer.services.clickhouse.v2.cluster_apply import executed_sql
    from tracer.services.clickhouse.v2.cluster_cdc import salted_sha256_auth

    env = {"CH_CLUSTER_ENABLED": "true", "CH_CLUSTER_NAME": "c1"}
    topology = ClusterTopology("db1", "c1", "/x")
    statements = [
        runtime.optimize_statement("spans", database="db1", deduplicate=True, env=env),
        runtime.mutation_statement(
            "backfill_checkpoints",
            "DELETE WHERE project_id = 'p'",
            database="db1",
            env=env,
        ),
        runtime.mutation_statement(
            "spans", "MATERIALIZE COLUMN trace_name", database="db1", env=env
        ),
        runtime.reload_dictionary_statement("trace_dict", database="db1", env=env),
        f"CREATE USER IF NOT EXISTS u {topology.on_cluster} {salted_sha256_auth('pw')}",
    ]
    statements += [
        executed_sql(step, "futureagi_dictionary_source")
        for step in native_plan(topology)
        if step.engine == "Dictionary"
    ]
    client = _open_ch_test_http_client()
    try:
        for sql in statements:
            formatted = client.query(
                "SELECT formatQuery(%(q)s)", parameters={"q": sql}
            ).first_row[0]
            assert formatted, sql
    finally:
        client.close()


def test_profile_setting_names_exist_on_the_pinned_server():
    """Every setting the cluster writes/reads with is a real 25.3 setting."""
    from tracer.services.clickhouse.v2 import cluster_runtime as runtime
    from tracer.services.clickhouse.v2.cluster_schema import read_settings

    env = {"CH_CLUSTER_ENABLED": "true", "CH_CLUSTER_NAME": "c1"}
    names = (
        set(runtime.durability_settings(env))
        | set(read_settings(env))
        | {"insert_deduplication_token"}
    )
    client = _open_ch_test_http_client()
    try:
        known = {
            row[0]
            for row in client.query(
                "SELECT name FROM system.settings WHERE name IN %(n)s",
                parameters={"n": tuple(names)},
            ).result_rows
        }
        # The server accepts the exact values in a query.
        client.query("SELECT 1", settings={**read_settings(env)})
    finally:
        client.close()
    assert known == names


def test_command_modes_end_to_end(databases, tmp_path, settings, monkeypatch):
    import io

    from django.core.management import call_command
    from django.core.management.base import CommandError

    source, target, source_db, target_db = databases
    user, password = _credentials()
    settings.CLICKHOUSE_V2 = {**settings.CLICKHOUSE_V2, "CH25_DATABASE": target_db}
    monkeypatch.delenv("CH_CLUSTER_ENABLED", raising=False)
    monkeypatch.setenv("CH_MIGRATION_SOURCE_PASSWORD", password)
    base = [
        "--source-host",
        os.environ.get("CH25_HOST", "127.0.0.1"),
        "--source-port",
        str(_ch_test_http_port(os.environ).port),
        "--source-user",
        user,
        "--source-database",
        source_db,
        "--batch-rows",
        "2",
    ]

    def run(*extra):
        out = io.StringIO()
        call_command("ch25_cluster_migrate", *base, *extra, stdout=out)
        return out.getvalue()

    plan = run()
    assert "copy spans: mode=latest" in plan and "skip spans_per_session" in plan
    assert "nothing was written" in plan
    assert target.query(f"SELECT count() FROM {target_db}.spans").first_row[0] == 0
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
    with pytest.raises(CommandError, match="authorized operator"):
        run("--backfill", "--checkpoint", str(tmp_path / "c.jsonl"))
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")
    assert "backfill complete" in run(
        "--backfill", "--checkpoint", str(tmp_path / "c.jsonl")
    )
    assert "window(s) equal" in run("--reconcile")
    rollback = run("--rollback-plan", "--watermark", "2030-01-01T00:00:00Z")
    assert "UNKNOWN / unsafe" in rollback and "Do not switch" in rollback
    assert "no data needs to move back" not in rollback
    start = DAY + timedelta(minutes=45)
    target.insert(
        f"{target_db}.spans",
        [["late", P1, str(uuid.uuid4()), SESSION, start, 1, 0, start, start]],
        column_names=SPAN_COLUMNS,
    )
    with pytest.raises(CommandError, match="differ"):
        run("--reconcile")
    with pytest.raises(CommandError, match="cluster target"):
        run(
            "--cutover-check",
            "--checkpoint",
            str(tmp_path / "c.jsonl"),
            "--watermark",
            "2030-01-01",
        )


def _acceptance():
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[3]
        / "deploy/clickhouse/cluster-acceptance/acceptance.py"
    )
    spec = importlib.util.spec_from_file_location("cluster_acceptance_proofs", path)
    acceptance = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(acceptance)
    return acceptance


def _create_eval_logger(client):
    """The eval logger exactly as the cluster baseline declares it (single-node
    form, before cluster compilation). The single-node native bootstrap does not
    create it, but the hosted cluster does, so its replacement SQL needs a real
    proof too."""
    from pathlib import Path

    from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements

    baseline = Path(native.__file__).parent / "v2" / "cluster_schema" / "001_native.sql"
    (create,) = [
        sql
        for sql in split_statements(baseline.read_text())
        if sql.startswith("CREATE TABLE IF NOT EXISTS tracer_eval_logger_v2\n")
    ]
    client.command(create.rstrip(";"))


def test_acceptance_replacement_statements_run_on_the_pinned_server(target_database):
    """The hosted RMT-replacement proof's generated SQL, on every real single-node
    ReplacingMergeTree identity table (including the nullable-key-enabled eval
    logger, created from the cluster baseline)."""
    acceptance = _acceptance()
    target, target_db = target_database
    _create_eval_logger(target)
    tables = target.query(
        "SELECT name, engine_full, sorting_key FROM system.tables WHERE database = %(db)s "
        "AND engine = 'ReplacingMergeTree' ORDER BY name",
        parameters={"db": target_db},
    ).result_rows
    proven = []
    for table, engine_full, sorting_key in tables:
        arguments = acceptance._engine_arguments(engine_full)
        version = arguments[0]
        deleted = arguments[1] if len(arguments) > 1 else None
        columns = target.query(
            "SELECT name, type FROM system.columns WHERE database = %(db)s AND table = %(t)s "
            "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS', 'EPHEMERAL')",
            parameters={"db": target_db, "t": table},
        ).result_rows
        statements, identity = acceptance.replacement_statements(
            table, columns, sorting_key, version, deleted, database=target_db
        )
        for sql in statements[:2]:
            target.command(sql)
        count, newest = target.query(
            f"SELECT count(), toString(max({version})) FROM {target_db}.{table} FINAL WHERE {identity}"
        ).first_row
        expected = target.query(
            f"SELECT toString(CAST(2 AS {dict(columns)[version]}))"
        ).first_row[0]
        assert (count, newest) == (1, expected), table
        if deleted:
            target.command(statements[2])
            assert (
                target.query(
                    f"SELECT count() FROM {target_db}.{table} FINAL WHERE {identity}"
                ).first_row[0]
                == 0
            ), table
        proven.append(table)
    # Every native identity table present in the target is proven, and every
    # proven table is one the hosted gate requires.
    present = {
        name
        for (name,) in target.query(
            "SELECT name FROM system.tables WHERE database = %(db)s",
            parameters={"db": target_db},
        ).result_rows
    }
    assert present & set(acceptance.NATIVE_IDENTITY_TABLES) <= set(proven), proven
    assert {
        "traces",
        "end_users",
        "trace_sessions",
        "end_user_id_remap",
        "spans",
        "tracer_eval_logger_v2",
    } <= set(proven)
    assert set(proven) <= set(acceptance.NATIVE_IDENTITY_TABLES), proven


def test_salted_digest_login_authenticates_with_the_plain_password():
    """The ON CLUSTER login clause (digest + salt, no plaintext) really
    authenticates: ClickHouse checks sha256(password || salt)."""
    import secrets

    import clickhouse_connect

    from tracer.services.clickhouse.v2.cluster_cdc import salted_sha256_auth

    name = f"{PREFIX}login_{uuid.uuid4().hex[:12]}"
    password = secrets.token_hex(16)
    clause = salted_sha256_auth(password)
    assert password not in clause
    admin = _open_ch_test_http_client()
    port = _ch_test_http_port(os.environ).port
    host = os.environ.get("CH25_HOST", "127.0.0.1")
    try:
        admin.command(f"CREATE USER {name} {clause}")
        session = clickhouse_connect.get_client(
            host=host, port=port, username=name, password=password
        )
        try:
            assert session.query("SELECT currentUser()").first_row[0] == name
        finally:
            session.close()
        with pytest.raises(Exception, match="(?i)authentic|password"):
            clickhouse_connect.get_client(
                host=host, port=port, username=name, password=password + "x"
            ).query("SELECT 1")
    finally:
        admin.command(f"DROP USER IF EXISTS {name}")
        admin.close()


@pytest.mark.parametrize("destinations_exist", [False, True])
def test_principal_validation_runs_on_the_pinned_server(destinations_exist):
    """Per-login preflight on the real server's one-node ``default`` cluster.

    Each login is checked on its own session: one whose profile carries the
    write/read contract AND scoped INSERT grants passes. No-grant, wrong-table,
    revoked and inactive-role cases fail. CHECK GRANT works before the database
    or tables exist, so bootstrap/upgrade can require narrow pre-grants. No
    application data is inserted as an authorization probe.
    """
    import secrets
    from types import SimpleNamespace

    from tracer.services.clickhouse.v2.cluster_apply import (
        Principal,
        http_session_factory,
        read_profile,
        validate_principals,
        write_profile,
    )
    from tracer.services.clickhouse.v2.cluster_cdc import salted_sha256_auth
    from tracer.services.clickhouse.v2.cluster_schema import ClusterSchemaError

    # validate_principals reads only these attributes; ClusterTopology itself
    # refuses fewer than two replicas, which one server cannot provide.
    topology = SimpleNamespace(cluster="default", shards=1, replicas=1, insert_quorum=2)
    required = {**write_profile(topology), **read_profile()}

    def assignments(values):
        return ", ".join(
            f"{name} = {value}" if value.isdigit() else f"{name} = '{value}'"
            for name, value in values.items()
        )

    suffix = uuid.uuid4().hex[:12]
    good_profile, weak_profile = f"{PREFIX}p_{suffix}", f"{PREFIX}pw_{suffix}"
    good, weak = f"{PREFIX}writer_{suffix}", f"{PREFIX}weak_{suffix}"
    from contextlib import ExitStack

    owned = ExitStack()
    database, role = f"{PREFIX}absent_{suffix}", f"{PREFIX}role_{suffix}"
    if destinations_exist:
        database = owned.enter_context(_ch_test_owned_database(PREFIX + "auth_"))
    destinations = ((database, "spans"), (database, "traces"))
    password = secrets.token_hex(16)
    admin = _open_ch_test_http_client()
    connect = http_session_factory(
        os.environ.get("CH25_HOST", "127.0.0.1"), _ch_test_http_port(os.environ).port
    )

    def validate(*principals):
        return validate_principals(admin, topology, principals, connect)

    try:
        if destinations_exist:
            for _, table in destinations:
                admin.command(
                    f"CREATE TABLE {database}.{table} (id UInt64) ENGINE=Memory"
                )
        admin.command(
            f"CREATE SETTINGS PROFILE {good_profile} SETTINGS {assignments(required)}"
        )
        admin.command(
            f"CREATE SETTINGS PROFILE {weak_profile} SETTINGS "
            f"{assignments({**required, 'insert_quorum': '1'})}"
        )
        for user, profile in ((good, good_profile), (weak, weak_profile)):
            admin.command(
                f"CREATE USER {user} {salted_sha256_auth(password)} "
                f"SETTINGS PROFILE '{profile}'"
            )
        writer = Principal(
            "writer", good, password, writes=True, insert_destinations=destinations
        )
        # This was formerly a false positive: settings-only writer with no grant.
        with pytest.raises(ClusterSchemaError, match="INSERT permission"):
            validate(writer)
        admin.command(f"GRANT INSERT ON {database}.wrong_table TO {good}")
        with pytest.raises(ClusterSchemaError, match="INSERT permission"):
            validate(writer)
        admin.command(f"GRANT INSERT ON {database}.spans TO {good}")
        with pytest.raises(ClusterSchemaError, match=f"{database}.traces"):
            validate(writer)
        admin.command(f"GRANT INSERT ON {database}.traces TO {good}")
        assert validate(writer) == ["writer"]
        admin.command(f"REVOKE INSERT ON {database}.spans FROM {good}")
        with pytest.raises(ClusterSchemaError, match=f"{database}.spans"):
            validate(writer)
        # Effective role-derived authority, not an inference from role names.
        admin.command(f"CREATE ROLE {role}")
        admin.command(f"GRANT INSERT ON {database}.spans TO {role}")
        admin.command(f"GRANT {role} TO {good}")
        assert validate(writer) == ["writer"]
        admin.command(f"ALTER USER {good} DEFAULT ROLE NONE")
        with pytest.raises(ClusterSchemaError, match=f"{database}.spans"):
            validate(writer)
        admin.command(f"ALTER USER {good} DEFAULT ROLE ALL")
        assert validate(writer) == ["writer"]
        # Names do not exist: pre-granted first bootstrap and new upgrade tables
        # are supported without deferring the authorization check until after DDL.
        assert admin.query(
            "SELECT count() FROM system.databases WHERE name=%(db)s",
            parameters={"db": database},
        ).first_row == (int(destinations_exist),)
        if destinations_exist:
            for _, table in destinations:
                assert admin.query(
                    f"SELECT count() FROM {database}.{table}"
                ).first_row == (0,)
        with pytest.raises(ClusterSchemaError, match=r"weak-writer.*insert_quorum"):
            validate(
                Principal(
                    "weak-writer",
                    weak,
                    password,
                    writes=True,
                    insert_destinations=destinations,
                )
            )
        with pytest.raises(ClusterSchemaError, match="not defined on every"):
            validate(Principal("missing", f"{PREFIX}absent_{suffix}", password))
        with pytest.raises(ClusterSchemaError, match="declared read-only"):
            validate(Principal("reader", good, password, readonly=True))
    finally:
        for user in (good, weak):
            admin.command(f"DROP USER IF EXISTS {user}")
        admin.command(f"DROP ROLE IF EXISTS {role}")
        for profile in (good_profile, weak_profile):
            admin.command(f"DROP SETTINGS PROFILE IF EXISTS {profile}")
        admin.close()
        owned.close()


def test_cutover_health_queries_run_on_the_pinned_server():
    """--cutover-check's clusterAllReplicas / DDL-queue SQL on the real server's
    single-node ``default`` cluster: a caught-up replicated table is healthy."""
    with _ch_test_owned_database(PREFIX + "health_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            client.command(
                f"CREATE TABLE {database}.t (id UInt64) ENGINE = "
                f"ReplicatedMergeTree('/test_urgent_cluster_health/{database}/t', 'r1') "
                "ORDER BY id"
            )
            client.insert(f"{database}.t", [[1], [2]], column_names=["id"])
            client.command(f"SYSTEM SYNC REPLICA {database}.t")
            # Not vacuous: the replica check really sees this database's table.
            (replicas,) = client.query(
                "SELECT count() FROM clusterAllReplicas('default', system.replicas) "
                "WHERE database = %(db)s",
                parameters={"db": database},
            ).first_row
            problems = migrate.cluster_health(
                client, ClusterTopology(database, "default", "/unused")
            )
        finally:
            client.close()
    assert replicas == 1
    # The DDL queue is shared by everything on this server; the replica and
    # Distributed-queue checks are scoped to this database and must be clean.
    scoped = [p for p in problems if p.startswith("t on ") or "Distributed" in p]
    assert scoped == [], problems


def test_cutover_health_counts_a_real_pending_distributed_file():
    """A held Distributed background send is a real pending file in
    system.distribution_queue: --cutover-check reports it by the server's own
    file counters, and is clean again once the file is gone."""
    with _ch_test_owned_database(PREFIX + "queue_") as database:
        client = _open_ch_test_http_client(database=database)
        topology = ClusterTopology(database, "default", "/unused")

        def distributed_problems():
            problems = migrate.cluster_health(client, topology)
            return [p for p in problems if "Distributed" in p]

        try:
            client.command(
                f"CREATE TABLE {database}.l (id UInt64) ENGINE = MergeTree ORDER BY id"
            )
            client.command(
                f"CREATE TABLE {database}.d AS {database}.l "
                f"ENGINE = Distributed('default', '{database}', 'l', id)"
            )
            clean = distributed_problems()
            # Held sends keep the file whatever the cluster login can do.
            client.command(f"SYSTEM STOP DISTRIBUTED SENDS {database}.d")
            client.command(
                f"INSERT INTO {database}.d (id) VALUES (1), (2)",
                settings={
                    "prefer_localhost_replica": 0,
                    "distributed_foreground_insert": 0,
                },
            )
            (files,) = client.query(
                "SELECT sum(data_files) FROM system.distribution_queue "
                "WHERE database = %(db)s",
                parameters={"db": database},
            ).first_row
            pending = distributed_problems()
            # TRUNCATE on a Distributed table discards its pending files.
            client.command(f"TRUNCATE TABLE {database}.d")
            discarded = distributed_problems()
        finally:
            client.close()
    assert clean == []
    assert files == 1  # not vacuous: the server really holds one file
    assert pending == ["1 pending Distributed background file(s)"]
    assert discarded == []


def test_a_cluster_source_is_copied_through_its_distributed_table(tmp_path):
    """Resharding path: the source is a cluster database's logical Distributed
    table over a ReplicatedReplacingMergeTree *_local (the pinned server's
    one-node ``default`` cluster); the target is a fresh database. The newest
    version of every identity is copied once and reconciles."""
    remap = "(old_id UUID, new_id UUID, version DateTime64(6, 'UTC'))"
    olds = [str(uuid.uuid4()) for _ in range(3)]
    with (
        _ch_test_owned_database(PREFIX + "csrc_") as source_db,
        _ch_test_owned_database(PREFIX + "cdst_") as target_db,
    ):
        client = _open_ch_test_http_client()
        try:
            client.command(
                f"CREATE TABLE {source_db}.end_user_id_remap_local {remap} ENGINE = "
                "ReplicatedReplacingMergeTree("
                f"'/test_urgent_cluster_beyond/{source_db}/end_user_id_remap_local', "
                "'r1', version) ORDER BY old_id"
            )
            client.command(
                f"CREATE TABLE {source_db}.end_user_id_remap AS "
                f"{source_db}.end_user_id_remap_local ENGINE = Distributed("
                f"'default', '{source_db}', 'end_user_id_remap_local', cityHash64(old_id))"
            )
            client.command(
                f"CREATE TABLE {target_db}.end_user_id_remap {remap} "
                "ENGINE = ReplacingMergeTree(version) ORDER BY old_id"
            )
            rows = [[old, str(uuid.uuid4()), DAY] for old in olds]
            newer = [olds[0], str(uuid.uuid4()), DAY + timedelta(hours=1)]
            client.insert(
                f"{source_db}.end_user_id_remap_local",
                [*rows, newer],
                column_names=["old_id", "new_id", "version"],
            )
            reader = migrate.ReadOnlySource(client)
            plan = migrate.build_plan(
                reader,
                client,
                steps=native_plan(
                    ClusterTopology(target_db, "unused_cluster", "/unused")
                ),
                source_database=source_db,
                target_database=target_db,
                tables=["end_user_id_remap"],
            )
            spec = plan.tables["end_user_id_remap"]
            checkpoint = migrate.Checkpoint(tmp_path / "c.jsonl", plan.identity)
            stats = migrate.backfill(
                reader, client, plan, checkpoint, log=lambda _: None
            )
            results = migrate.reconcile(reader, client, plan)
            copied = client.query(
                f"SELECT toString(old_id), toString(new_id) FROM {target_db}.end_user_id_remap "
                "ORDER BY toString(old_id)"
            ).result_rows
        finally:
            client.close()
    # The engine/version/key came from the physical *_local table ...
    assert (spec.mode, spec.version, spec.sorting_key) == (
        "latest",
        "version",
        "old_id",
    )
    assert stats["inserted_chunks"] >= 1
    assert results and all(equal for *_, equal in results), results
    expected = sorted([(newer[0], newer[1]), *[(r[0], r[1]) for r in rows[1:]]])
    assert copied == expected  # one row per identity: the newest version
    # ... while every data statement read the logical (all-shard) table.
    data = [s for s in reader.statements if "system." not in s]
    assert data and all(f"{source_db}.`end_user_id_remap`" in s for s in data)


def test_target_with_a_later_additive_schema_copies_and_defaults(databases, tmp_path):
    """A cluster target carries every packaged schema; a single-node source may
    not have applied 040's additive span columns. The copy names the source
    columns, the target fills its own DEFAULTs, and reconciliation matches."""
    from pathlib import Path

    from tracer.services.clickhouse.v2.cluster_schema import split_statements

    source, target, source_db, target_db = databases
    packaged = (
        Path(migrate.__file__).with_name("schema") / "040_trajectory_items.sql"
    ).read_text()
    for sql in split_statements(packaged):
        target.command(sql)
    added = (
        "input_item_hashes",
        "output_item_hashes",
        "tool_def_hashes",
        "item_scope_id",
        "payload_encoding",
        "payload_envelope",
    )
    reader = migrate.ReadOnlySource(source)
    plan = _plan(source, target, source_db, target_db)
    assert plan.tables["spans"].target_defaults == added
    assert (
        "trajectory_items" not in plan.tables
    )  # absent in the source: nothing to copy
    checkpoint = migrate.Checkpoint(tmp_path / "ckpt.jsonl", plan.identity)
    stats = migrate.backfill(reader, target, plan, checkpoint, log=lambda line: None)
    # One node: every copy is visible at once, and the wait is reported as such.
    assert (stats["visibility_waits"], stats["visibility_wait_max_s"]) == (0, 0.0)
    # Every copied chunk's receipt carries its own visibility evidence.
    copied = [r for r in checkpoint.done.values() if r.get("status") == "copied"]
    assert copied and all(
        (r["visibility_polls"], r["visibility_wait_s"]) == (1, 0.0) for r in copied
    )
    results = migrate.reconcile(reader, target, plan)
    assert results and all(equal for *_, equal in results), results
    # Pre-040 rows read as inline payloads with no item pointers (040's defaults).
    assert target.query(
        f"SELECT count(), countIf(payload_encoding = 'inline' AND payload_envelope = '' "
        f"AND item_scope_id = '' AND empty(input_item_hashes) AND empty(output_item_hashes) "
        f"AND empty(tool_def_hashes)) FROM {target_db}.spans"
    ).first_row == (5, 5)

    # A target-only column without a DEFAULT is still refused.
    target.command(f"ALTER TABLE {target_db}.spans ADD COLUMN unreviewed_flag UInt8")
    with pytest.raises(migrate.MigrationError, match="unreviewed_flag"):
        _plan(source, target, source_db, target_db)
