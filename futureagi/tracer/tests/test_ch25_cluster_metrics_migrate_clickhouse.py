"""Pinned metrics migration on two real single-node databases, not a live 3x2.

Use the native core plus the exact 028/029/030 SQL, without seeding expensive
span projections. The full compiled distributed plan supplies the inventory;
copy, inspection, fingerprints, checkpoint and committed view SQL are real.
"""

import os
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID

import pytest

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from tracer.services.clickhouse import oss_native_bootstrap as native
from tracer.services.clickhouse.v2 import cluster_migrate as migrate
from tracer.services.clickhouse.v2 import cluster_schema as schema
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements

pytestmark = pytest.mark.integration
FIXTURES = Path(__file__).parent / "fixtures" / "cluster_metrics_43d15fe7"
TABLES = ("derived_metric_inputs", "derived_metric_results", "derived_metric_commits")
PROJECTS = (UUID(int=101), UUID(int=102))
TIME = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)


def _install(client, database):
    native.bootstrap_native(
        client,
        database=database,
        ch_user=os.environ.get("CH25_USER") or os.environ.get("CH_USERNAME", "default"),
        ch_password=os.environ.get("CH25_PASSWORD")
        or os.environ.get("CH_PASSWORD", ""),
    )
    # The native bootstrap omits the baseline eval table which 028 evolves.
    baseline = Path(schema.__file__).with_name("cluster_schema") / "001_native.sql"
    (logger,) = [
        sql
        for sql in split_statements(baseline.read_text())
        if sql.startswith("CREATE TABLE IF NOT EXISTS tracer_eval_logger_v2\n")
    ]
    client.command(logger.rstrip(";"))
    for path in sorted(FIXTURES.glob("*.sql")):
        for sql in split_statements(path.read_text()):
            client.command(sql.rstrip(";"))


def _seed(client, database):
    inputs, results, commits = [], [], []
    for project in PROJECTS:
        # Old, published and pending attempts share the run, but not result_id.
        for attempt in (1, 2, 3):
            input_row = {
                "org_id": UUID(int=1),
                "workspace_id": UUID(int=2),
                "project_id": project,
                "snapshot_id": UUID(int=attempt),
                "unit_id": "unit-a",
                "session_id": "session-a",
                "user_id": "user-a",
                "cohort": "cohort-a",
                "day": date(2020, 1, 1),
                "input_values": {"valid": 0.25, "missing": None},
                "probability": 0.5 if attempt == 2 else None,
                "invalid_probability": int(attempt == 3),
                "source_rows": 4,
                "sampling_scope": "scope-a",
                "sampling_stratum": "stratum-a",
                "sampling_design": "bernoulli",
                "population_size": 10,
            }
            inputs.append(input_row)
            # Plain MergeTree rows are not identities to collapse: preserve a
            # duplicate sorting key (and an exact duplicate row) too.
            if attempt == 2:
                inputs.append(dict(input_row))
            result = {
                "org_id": UUID(int=1),
                "workspace_id": UUID(int=2),
                "project_id": project,
                "metric_id": UUID(int=3),
                "metric_version": 7,
                "run_id": UUID(int=4),
                "result_id": UUID(int=attempt),
                "rollup": "overall",
                "group_key": "all",
                "value": 0.25 if attempt == 2 else None,
                "numerator": 1.0,
                "denominator": 4.0,
                "status": "ready",
                "unit_count": 4,
                "valid_count": 3,
                "missing_count": 1,
                "invalid_probability_count": 0,
                "window_start": TIME,
                "window_end": TIME,
                "as_of": TIME,
                "source_run_id": "source-a",
                "definition_hash": "definition-a",
                "sampling_scope": "scope-a",
                "std_error": 0.125,
                "ci_low": 0.1,
                "ci_high": 0.9,
                "effective_n": 2.5,
                "ci_df": 2,
                "ci_method": "normal",
                "ci_status": "available",
                "ci_reason": "",
                "ci_interval": "two_sided",
            }
            results.append(result)
            if attempt == 3:  # pending attempt rows must survive, not be published
                results.append(dict(result))
            if attempt < 3:
                commits.append(
                    {
                        "org_id": UUID(int=1),
                        "workspace_id": UUID(int=2),
                        "project_id": project,
                        "metric_id": UUID(int=3),
                        "run_id": UUID(int=4),
                        "result_id": UUID(int=attempt),
                        "committed_at": TIME,
                        "version": attempt,
                    }
                )
    for table, rows in zip(TABLES, (inputs, results, commits), strict=True):
        columns = list(rows[0])
        client.insert(
            f"{database}.{table}",
            [[row[c] for c in columns] for row in rows],
            column_names=columns,
        )


@pytest.fixture
def databases():
    prefix = os.environ.get("FI_CH_TEST_DATABASE_PREFIX", "test_cluster_metrics_")
    with (
        _ch_test_owned_database(prefix + "src_") as src,
        _ch_test_owned_database(prefix + "dst_") as dst,
    ):
        source = _open_ch_test_http_client(database=src)
        target = _open_ch_test_http_client(database=dst)
        try:
            _install(source, src)
            _install(target, dst)
            # Keep both versions visible physically to prove latest-manifest
            # selection rather than depending on a background merge's timing.
            source.command(f"SYSTEM STOP MERGES {src}.derived_metric_commits")
            _seed(source, src)
            steps = schema.native_plan(
                schema.ClusterTopology(dst, "unused_cluster", "/unused"),
                schema_dir=FIXTURES,
            )
            yield source, target, src, dst, steps
        finally:
            source.close()
            target.close()


def _plan(databases, **kwargs):
    source, target, src, dst, steps = databases
    return migrate.build_plan(
        migrate.ReadOnlySource(source),
        target,
        steps=steps,
        source_database=src,
        target_database=dst,
        batch_rows=100,
        **kwargs,
    )


def _rows(client, database, table, *, latest=False):
    # JSONEachRow preserves all insertable columns including NULL, Maps, UUIDs,
    # microsecond timestamps, uncertainty fields and duplicate rows.
    final = " FINAL" if latest else ""
    return sorted(
        client.raw_query(
            f"SELECT * FROM {database}.{table}{final}", fmt="JSONEachRow"
        ).splitlines()
    )


def _assert_preserved(databases, plan, before):
    source, target, src, dst, _ = databases
    reader = migrate.ReadOnlySource(source)
    reconciled = migrate.reconcile(reader, target, plan)
    assert len(reconciled) == 6 and all(eq for *_, eq in reconciled), reconciled
    for table in TABLES:
        assert _rows(source, src, table) == before[table]  # source untouched
        assert _rows(target, dst, table) == _rows(
            source, src, table, latest=table == "derived_metric_commits"
        )
    visible = _rows(target, dst, "derived_metrics")
    assert visible == _rows(source, src, "derived_metrics") and len(visible) == 2
    assert target.query(
        f"SELECT DISTINCT result_id FROM {dst}.derived_metrics"
    ).result_rows == [(UUID(int=2),)]
    assert target.query(
        f"SELECT count(), min(version), max(version) FROM {dst}.derived_metric_commits"
    ).first_row == (2, 2, 2)
    assert target.query(
        f"SELECT count() FROM {dst}.derived_metric_inputs"
    ).first_row == (8,)
    assert target.query(
        f"SELECT count() FROM {dst}.derived_metric_results"
    ).first_row == (8,)


def test_full_combined_copy_preserves_inputs_results_and_latest_manifests(
    databases, tmp_path
):
    source, target, src, dst, _ = databases
    # Date filters must not fragment retained attempts/manifests. Baseline tables
    # are empty, so the only windows belong to these three untimed base tables.
    plan = _plan(databases, since="2030-01-01", until="2030-01-02")
    assert set(TABLES) <= set(plan.tables) and "spans" in plan.tables
    assert {w.table for w in plan.windows} == set(TABLES)
    for table in TABLES:
        spec = plan.tables[table]
        assert spec.project_column == "project_id" and spec.time_column is None
        assert not spec.mv_source
        assert (spec.mode, spec.version, spec.replay_safe) == (
            ("latest", "version", True)
            if table == "derived_metric_commits"
            else ("all", None, False)
        )
    selected = _plan(databases, tables=["spans"])
    assert set(selected.tables) == {"spans"} and not selected.windows
    scoped = _plan(databases, tables=list(TABLES), projects=[str(PROJECTS[0])])
    assert len(scoped.windows) == 3
    assert {w.project for w in scoped.windows} == {str(PROJECTS[0])}
    before = {table: _rows(source, src, table) for table in TABLES}
    reader = migrate.ReadOnlySource(source)
    stats = migrate.backfill(
        reader,
        target,
        plan,
        migrate.Checkpoint(tmp_path / "copy.jsonl", plan.identity),
        log=lambda _: None,
    )
    assert stats["rows"] == 18 and stats["inserted_chunks"] == 6
    assert all(sql.lstrip().startswith(("SELECT", "WITH")) for sql in reader.statements)
    _assert_preserved(databases, plan, before)
    # A lost checkpoint cannot duplicate a plain MergeTree row.
    again = migrate.backfill(
        reader,
        target,
        plan,
        migrate.Checkpoint(tmp_path / "lost.jsonl", plan.identity),
        log=lambda _: None,
    )
    assert again["inserted_chunks"] == 0 and again["already_present"] == 6
    _assert_preserved(databases, plan, before)


@pytest.mark.parametrize("interrupted", TABLES)
def test_resume_after_ack_before_checkpoint_preserves_every_metric_row(
    databases, tmp_path, monkeypatch, interrupted
):
    source, target, src, dst, _ = databases
    plan = _plan(databases, tables=list(TABLES))
    before = {table: _rows(source, src, table) for table in TABLES}
    reader = migrate.ReadOnlySource(source)
    real_insert = migrate.durable_raw_insert
    path = tmp_path / "resume.jsonl"
    interrupted_once = []

    def lose_ack(client, table, **kwargs):
        result = real_insert(client, table, **kwargs)
        if table == f"{dst}.{interrupted}" and not interrupted_once:
            interrupted_once.append(table)
            raise ConnectionError(
                "injected failure after real insert before checkpoint"
            )
        return result

    monkeypatch.setattr(migrate, "durable_raw_insert", lose_ack)
    with pytest.raises(ConnectionError, match="after real insert"):
        migrate.backfill(
            reader,
            target,
            plan,
            migrate.Checkpoint(path, plan.identity),
            log=lambda _: None,
        )
    done = len(migrate.Checkpoint(path, plan.identity).done)
    # Preserve the source physical rows while rebuilding the exact same plan.
    resumed = _plan(databases, tables=list(TABLES))
    assert resumed.identity == plan.identity and resumed.windows == plan.windows
    monkeypatch.setattr(migrate, "durable_raw_insert", real_insert)
    stats = migrate.backfill(
        reader,
        target,
        resumed,
        migrate.Checkpoint(path, plan.identity),
        log=lambda _: None,
    )
    assert stats["skipped_done"] == done and stats["already_present"] == 1
    _assert_preserved(databases, resumed, before)


@pytest.mark.parametrize("table", TABLES[:2])
def test_partial_plain_metrics_chunk_is_refused_without_duplicating(
    databases, tmp_path, table
):
    source, target, src, dst, _ = databases
    plan = _plan(databases, tables=[table])
    target.command(f"INSERT INTO {dst}.{table} SELECT * FROM {src}.{table} LIMIT 1")
    before = _rows(target, dst, table)
    with pytest.raises(migrate.MigrationError, match="already holds part"):
        migrate.backfill(
            migrate.ReadOnlySource(source),
            target,
            plan,
            migrate.Checkpoint(tmp_path / "partial.jsonl", plan.identity),
            log=lambda _: None,
        )
    assert _rows(target, dst, table) == before
    assert any(
        not eq
        for *_, eq in migrate.reconcile(migrate.ReadOnlySource(source), target, plan)
    )
