"""``trajectory_store_preflight``: read-only checks around applying 040.

The live tests run on private ClickHouse 25.3 databases through an executor
that sends every statement with ``readonly=2`` and records it:

- before 040, the preflight reports 040 as the only pending file and writes a
  spans parts snapshot; with 040 applied, nothing is pending and it fails;
- applying 040 leaves every snapshot part and the mutation list unchanged,
  and a later spans mutation is reported as a rewrite;
- a dropped pointer column fails the postflight's column check;
- every statement either command sends is a SELECT.

The unit tests pin the Keeper-prefix parsing, merge-versus-rewrite and the
per-replica reads with a cluster.
"""

from __future__ import annotations

import json
import re
import uuid

import pytest

from tracer.services.clickhouse.v2 import trajectory_preflight as preflight
from tracer.tests.trajectory_ops_support import (
    FILE_040,
    apply_schema_files,
    owned_schema_database,
)

SELECT_ONLY = re.compile(r"^\s*SELECT\b", re.I)


class Recorder:
    """The production executor's shape on a test client, read-only."""

    def __init__(self, native):
        self.native = native
        self.statements: list[str] = []

    def __call__(self, sql, params=None):
        self.statements.append(sql)
        return list(self.native.execute(sql, params or {}, settings={"readonly": 2}))


def _add_spans(native, n: int = 3) -> None:
    """``n`` rows in one insert: one part, which no background merge can
    fold into another before the postflight compares it."""
    project = str(uuid.uuid4())
    native.execute(
        "INSERT INTO spans (project_id, id, trace_id, name, start_time, created_at) "
        # trace_id must parse as a UUID: the spans table derives from it.
        "SELECT toUUID(%(p)s), toString(generateUUIDv4(number)), "
        "toString(generateUUIDv4(number + %(n)s)), 'span', "
        "now64(6, 'UTC'), now64(6, 'UTC') FROM numbers(%(n)s)",
        {"p": project, "n": n},
    )


def _check(report, name):
    (check,) = [c for c in report.checks if c.name == name]
    return check


@pytest.mark.integration
def test_preflight_reports_040_only_pending_and_writes_snapshot(tmp_path):
    with owned_schema_database("test_traj_pre_", with_040=False) as (db, _http, native):
        _add_spans(native)
        execute = Recorder(native)
        snapshot = tmp_path / "parts.json"
        report = preflight.run_preflight(execute, database=db, snapshot_path=snapshot)
        pending = _check(report, "only_040_pending")
        assert pending.ok is True, pending.detail
        assert pending.detail["pending"] == [FILE_040]
        assert pending.detail["topology_identity"] == "schema-topology/v1/local"
        assert _check(report, "clickhouse_version").ok is True
        assert _check(report, "spans_engine").ok is True
        assert _check(report, "no_unfinished_spans_mutations").ok is True
        assert _check(report, "distributed_ddl_queue_empty").ok is None
        body = json.loads(snapshot.read_text())
        assert body["database"] == db and len(body["parts"]) >= 1
        assert report.snapshot_path == str(snapshot)

        apply_schema_files(db, [FILE_040])
        again = preflight.run_preflight(
            Recorder(native), database=db, snapshot_path=tmp_path / "again.json"
        )
        done = _check(again, "only_040_pending")
        assert done.ok is False and done.detail["pending"] == []
        assert not again.clean


@pytest.mark.integration
def test_postflight_detects_part_rewrite(tmp_path):
    with owned_schema_database("test_traj_post_", with_040=False) as (
        db,
        _http,
        native,
    ):
        _add_spans(native)
        snapshot_path = tmp_path / "parts.json"
        preflight.run_preflight(
            Recorder(native), database=db, snapshot_path=snapshot_path
        )
        snapshot = json.loads(snapshot_path.read_text())

        apply_schema_files(db, [FILE_040])
        clean = preflight.run_postflight(Recorder(native), snapshot=snapshot)
        assert clean.clean, clean.as_dict()
        parts = _check(clean, "spans_parts_unchanged")
        assert parts.detail["compared"] == len(snapshot["parts"])

        native.execute(
            "ALTER TABLE spans UPDATE name = concat(name, %(pad)s) WHERE 1",
            {"pad": "-rewritten-" + "x" * 64},
            settings={"mutations_sync": 2},
        )
        rewritten = preflight.run_postflight(Recorder(native), snapshot=snapshot)
        assert _check(rewritten, "spans_parts_unchanged").ok is False
        assert _check(rewritten, "spans_parts_unchanged").detail["rewritten"]
        assert _check(rewritten, "spans_mutation_delta_zero").ok is False
        assert not rewritten.clean


@pytest.mark.integration
def test_postflight_detects_missing_column(tmp_path):
    with owned_schema_database("test_traj_col_", with_040=False) as (db, _http, native):
        snapshot_path = tmp_path / "parts.json"
        preflight.run_preflight(
            Recorder(native), database=db, snapshot_path=snapshot_path
        )
        apply_schema_files(db, [FILE_040])
        native.execute(
            "ALTER TABLE spans DROP COLUMN payload_envelope",
            settings={"mutations_sync": 2},
        )
        report = preflight.run_postflight(
            Recorder(native), snapshot=json.loads(snapshot_path.read_text())
        )
        columns = _check(report, "exact_040_columns")
        assert columns.ok is False
        assert any(
            "spans.payload_envelope: missing" in p
            for problems in columns.detail["problems"].values()
            for p in problems
        )
        assert _check(report, "trajectory_items_engine").ok is True
        assert _check(report, "schema_versions_040_sha").ok is True


@pytest.mark.integration
def test_preflight_is_select_only(tmp_path):
    with owned_schema_database("test_traj_ro_", with_040=False) as (db, _http, native):
        _add_spans(native, 1)
        execute = Recorder(native)
        snapshot_path = tmp_path / "parts.json"
        preflight.run_preflight(execute, database=db, snapshot_path=snapshot_path)
        apply_schema_files(db, [FILE_040])
        preflight.run_postflight(
            execute, snapshot=json.loads(snapshot_path.read_text())
        )
        assert execute.statements
        offending = [s for s in execute.statements if not SELECT_ONLY.match(s)]
        assert not offending, offending
        # Every check ran (readonly=2 refuses anything but a read).
        report = preflight.run_preflight(
            execute, database=db, snapshot_path=tmp_path / "b.json"
        )
        errors = [c for c in report.checks if "error" in c.detail]
        assert not errors, [c.detail for c in errors]


# --------------------------------------------------------------------------- #
# Unit
# --------------------------------------------------------------------------- #


def test_spans_keeper_prefix():
    full = (
        "ReplicatedReplacingMergeTree('/clickhouse/tables/ch25/{shard}/spans', "
        "'{replica}', version) PARTITION BY toYYYYMM(start_time) ORDER BY id"
    )
    assert preflight.spans_keeper_prefix(full) == "/clickhouse/tables/ch25"
    assert (
        preflight.spans_keeper_prefix("ReplacingMergeTree(version) ORDER BY id") is None
    )
    assert (
        preflight.spans_keeper_prefix(
            "ReplicatedMergeTree('/x/{shard}/other', '{replica}')"
        )
        is None
    )


def test_compare_parts_tells_merge_from_rewrite():
    def part(level, rows, n_bytes, name, lo=1, hi=1):
        return {
            "host": "h",
            "partition_id": "p",
            "min_block": lo,
            "max_block": hi,
            "level": level,
            "name": name,
            "rows": rows,
            "bytes": n_bytes,
        }

    before = [part(0, 10, 100, "p_1_1_0"), part(0, 5, 50, "p_2_2_0", 2, 2)]
    # Merged into p_1_2_1: no snapshot part is still there; nothing rewritten.
    merged = preflight.compare_parts(before, [part(1, 15, 140, "p_1_2_1", 1, 2)])
    assert merged["rewritten"] == [] and merged["compared"] == 0
    # Same range and level, new data version and bytes: rewritten.
    mutated = preflight.compare_parts(
        before, [part(0, 10, 180, "p_1_1_0_3"), before[1]]
    )
    assert [r["before"] for r in mutated["rewritten"]] == ["p_1_1_0"]
    assert mutated["compared"] == 2


def test_cluster_reads_every_replica(tmp_path):
    """With a cluster, every system-table read goes through clusterAllReplicas
    and a replica that is not on 25.3 fails the version check."""
    statements: list[str] = []
    spans_full = "ReplicatedReplacingMergeTree('/clickhouse/tables/ch25/{shard}/spans', '{replica}', v)"

    def execute(sql, params=None):
        statements.append(sql)
        assert SELECT_ONLY.match(sql), sql
        if "version()" in sql:
            return [("r1", "25.3.6.56"), ("r2", "24.10.1.1")]
        if "engine_full" in sql:
            return [
                ("r1", "ReplicatedReplacingMergeTree", spans_full),
                ("r2", "ReplicatedReplacingMergeTree", spans_full),
            ]
        if "name = 'schema_versions'" in sql:
            return [(0,)]
        if "distributed_ddl_queue" in sql:
            return [(0,)]
        if "system.disks" in sql:
            return [("r1", "default", 50, 100), ("r2", "default", 10, 100)]
        if "system.settings" in sql:
            return [("1", 1)]
        return []

    report = preflight.run_preflight(
        execute, database="db", cluster="prod", snapshot_path=tmp_path / "s.json"
    )
    assert _check(report, "clickhouse_version").ok is False
    assert _check(report, "spans_engine").detail["keeper_prefix"] == [
        "/clickhouse/tables/ch25"
    ]
    assert report.topology_identity == (
        "schema-topology/v1/replicated;cluster=prod;zk_prefix=/clickhouse/tables/ch25"
    )
    assert _check(report, "free_disk_at_least_20pct").ok is False
    system_reads = [
        s
        for s in statements
        if "system." in s
        and "distributed_ddl_queue" not in s
        and "system.settings" not in s
        and "name = 'schema_versions'" not in s
    ]
    assert system_reads and all("clusterAllReplicas" in s for s in system_reads), (
        system_reads
    )
    # A Keeper prefix that differs from the spans table's is refused.
    mismatch = preflight.run_preflight(
        execute,
        database="db",
        cluster="prod",
        zk_prefix="/clickhouse/tables/other",
        snapshot_path=tmp_path / "m.json",
    )
    assert (
        _check(mismatch, "spans_engine").detail["problem"] == "keeper_prefix_mismatch"
    )
