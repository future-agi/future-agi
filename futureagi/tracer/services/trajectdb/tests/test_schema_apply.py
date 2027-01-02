"""Live WS-CH-01 schema verification.

The binary is ``TRAJECTDB_BINARY``, ``TRAJECTDB_TEST_BINARY`` or ``trajectdb`` on
``PATH``; without one the live tests are skipped. The test starts a server of its own on a
free port (or ``TDB_SCHEMA_APPLY_PORT``), applies every numbered SQL statement twice, checks
schema history, and runs the retention path. Set ``TRAJECTDB_LIVE=0`` to skip in unit-only jobs.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP, split_statements
from tracer.services.trajectdb.retention import RetentionItem, purge_trace, run_retention

ROOT = Path(__file__).resolve().parents[5]
BINARY = Path(
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
SCHEMA = ROOT / "futureagi/tracer/services/trajectdb/schema"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def live_client():
    if os.getenv("TRAJECTDB_LIVE", "1").lower() in {"0", "false", "no"}:
        pytest.skip("TRAJECTDB_LIVE disabled")
    if not BINARY.is_file():
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    # A port and a folder of its own, so runs side by side leave each other alone.
    port = int(os.environ.get("TDB_SCHEMA_APPLY_PORT") or _free_port())
    folder = Path(tempfile.mkdtemp(prefix="tdb-ch01-", dir="/tmp"))
    log = folder / "server.log"
    with log.open("w") as output:
        proc = subprocess.Popen(
            [str(BINARY), "serve", "--data", str(folder / "db"), "--bind", f"127.0.0.1:{port}", "--health-bind", "127.0.0.1:0"],
            env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    client = TrajectDBHTTP(f"http://127.0.0.1:{port}")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            client.execute("SELECT 1")
            break
        except Exception:
            if proc.poll() is not None:
                said = log.read_text()
                shutil.rmtree(folder, ignore_errors=True)
                raise RuntimeError(f"TrajectDB exited during startup: {said}")
            time.sleep(0.25)
    else:
        proc.kill()
        proc.wait(timeout=5)
        shutil.rmtree(folder, ignore_errors=True)
        raise TimeoutError(f"TrajectDB did not become ready on port {port}")
    try:
        yield client
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(folder, ignore_errors=True)


def test_every_schema_statement_applies_twice(live_client):
    files = SchemaApplier(live_client, SCHEMA).validate()
    first = SchemaApplier(live_client, SCHEMA).apply()
    assert sum(int(row["statements"]) for row in first) == sum(len(split_statements(p.read_text())) for p in sorted(SCHEMA.glob("*.sql")))
    # Explicitly execute every original statement a second time. This checks
    # HTTP 200 idempotency independently of the checksum short-circuit.
    for schema_file in files:
        for number, statement in enumerate(schema_file.statements, 1):
            try:
                live_client.execute(statement)
            except Exception as exc:
                pytest.fail(f"{schema_file.path.name} statement {number} failed on idempotent re-apply: {exc}")
    second = SchemaApplier(live_client, SCHEMA).apply()
    assert all(row["status"] == "skipped" for row in second)

    rows = live_client.execute("SELECT filename, checksum FROM fi_schema_migrations ORDER BY filename")
    assert rows.count("001_builtin_extensions.sql") == 1
    for table in ("spans", "scores", "deleted_traces", "simulation_recording_provenance", "feedbacks", "syn"):
        description = live_client.execute(f"DESCRIBE TABLE {table}")
        assert description.strip(), table
    # CREATE VIEW statements are covered by the per-statement HTTP checks above.


def test_retention_purge_tombstone_and_cleanup(live_client):
    trace_id = "11111111111111111111111111111111"
    result = run_retention(live_client, [RetentionItem("project-live", trace_id)], dry_run=False)
    assert result.purged == result.tombstones == 1
    assert set(result.optimized) == {
        "saved_tags",
        "feedbacks",
        "ground_truths",
        "dataset_embeddings",
        "trace_input_embeddings",
        "error_embeddings",
        "agentcc_semantic_cache",
        "span_search_index",
    }
    # Recorded with dashes, whatever spelling it was asked with: the collector looks
    # a late span up by that text.
    body = live_client.execute("SELECT project_id, trace_id FROM deleted_traces WHERE project_id = 'project-live' FORMAT TSV")
    assert body.splitlines() == ["project-live\t11111111-1111-1111-1111-111111111111"]


def _spans(client, trace_id: str) -> list[tuple[str, str]]:
    body = client.execute(f"SELECT project_id, span_id FROM spans WHERE trace_id = '{trace_id}' ORDER BY project_id, span_id FORMAT TSV")
    return [tuple(line.split("\t")) for line in body.splitlines() if line]


def _store(client, project: str, trace_id: str, *spans: str) -> None:
    rows = "\n".join(json.dumps({"project_id": project, "trace_id": trace_id, "span_id": span, "name": "n", "start_ns": 1_796_083_200_000_000_000, "end_ns": 1_796_083_200_000_000_001, "is_deleted": 0, "_version": 1}) for span in spans)
    client.execute(f"INSERT INTO spans FORMAT JSONEachRow\n{rows}")


def _tombstones(client, trace_id: str) -> list[str]:
    return client.execute(f"SELECT project_id FROM deleted_traces WHERE trace_id = '{trace_id}' FORMAT TSV").split()


@pytest.mark.parametrize("theirs", ["same", "32 digits", "upper case"])
def test_retention_never_erases_another_projects_spans(live_client, theirs):
    """Both projects were sent the same trace id, in any spelling of it."""
    trace_id = str(uuid.uuid4())
    other = {"same": trace_id, "32 digits": trace_id.replace("-", ""), "upper case": trace_id.upper()}[theirs]
    _store(live_client, "mine", trace_id, "a1", "a2")
    _store(live_client, "theirs", other, "b1")
    assert _spans(live_client, trace_id) == [("mine", "a1"), ("mine", "a2"), ("theirs", "b1")]
    result = run_retention(live_client, [RetentionItem("mine", trace_id)], dry_run=False, cleanup_tables=())
    assert (result.purged, result.tombstones) == (1, 1)
    assert _spans(live_client, trace_id) == [("theirs", "b1")]
    assert _tombstones(live_client, trace_id) == ["mine"]


def test_purge_trace_records_the_trace_and_then_erases_it(live_client):
    trace_id = str(uuid.uuid4())
    _store(live_client, "mine", trace_id, "a1", "a2")
    purge_trace(live_client, "mine", trace_id)
    assert _spans(live_client, trace_id) == []
    assert _tombstones(live_client, trace_id) == ["mine"]


def test_retention_erases_span_search_index_without_touching_other_project(live_client, monkeypatch):
    from tracer.services.trajectdb import retention as retention_mod

    trace_id = str(uuid.uuid4())
    undashed = trace_id.replace("-", "")
    secret = f"secret_ret_{uuid.uuid4().hex}"
    future_version = time.time_ns() + 10**15
    _store(live_client, "mine", trace_id, "a1", "a2", "a3")
    _store(live_client, "theirs", trace_id, "b1")
    rows = "\n".join(
        json.dumps(row)
        for row in (
            {"project_id": "mine", "trace_id": trace_id, "span_id": "a1", "input_text": f"{secret} dashed", "output_text": "out1", "_version": 1, "is_deleted": 0},
            {"project_id": "mine", "trace_id": undashed, "span_id": "a2", "input_text": f"{secret} undashed", "output_text": "out2", "_version": 1, "is_deleted": 0},
            {"project_id": "mine", "trace_id": trace_id, "span_id": "a3", "input_text": f"{secret} skewed", "output_text": "out3", "_version": future_version, "is_deleted": 0},
            {"project_id": "theirs", "trace_id": trace_id, "span_id": "b1", "input_text": "keep theirs", "output_text": "out4", "_version": 1, "is_deleted": 0},
        )
    )
    live_client.execute(f"INSERT INTO span_search_index FORMAT JSONEachRow\n{rows}")

    executed: list[str] = []

    class Recording:
        def execute(self, sql: str) -> str:
            executed.append(sql)
            return live_client.execute(sql)

    monkeypatch.setattr(retention_mod, "_INDEX_PAGE", 2)
    purge_trace(Recording(), "mine", trace_id)
    assert not any(
        "DELETE FROM span_search_index" in sql.upper() for sql in executed
    ), "retention must tombstone span_search_index instead of running DELETE"

    remaining = live_client.execute(
        f"SELECT project_id, span_id FROM span_search_index WHERE trace_id IN ('{trace_id}', '{undashed}') ORDER BY project_id, span_id FORMAT TSV"
    ).splitlines()
    assert remaining == ["theirs\tb1"]
    remaining_final = live_client.execute(
        f"SELECT project_id, span_id FROM span_search_index FINAL WHERE trace_id IN ('{trace_id}', '{undashed}') ORDER BY project_id, span_id FORMAT TSV"
    ).splitlines()
    assert remaining_final == ["theirs\tb1"]
    ilike_hits = live_client.execute(
        f"SELECT span_id FROM span_search_index WHERE input_text ILIKE '%{secret}%' FORMAT TSV"
    ).splitlines()
    assert ilike_hits == []

    # Re-inserting an erased key with a strictly newer _version restores visibility.
    reborn_text = f"reborn_{uuid.uuid4().hex}"
    reborn_version = future_version + 10
    reborn = json.dumps(
        {
            "project_id": "mine",
            "trace_id": trace_id,
            "span_id": "a3",
            "start_ns": 1_796_083_200_000_000_000,
            "parent_span_id": "",
            "is_root": 1,
            "tags_text": "[]",
            "input_text": reborn_text,
            "output_text": "ok",
            "_version": reborn_version,
            "is_deleted": 0,
        }
    )
    live_client.execute(f"INSERT INTO span_search_index FORMAT JSONEachRow\n{reborn}")
    reborn_hits = live_client.execute(
        f"SELECT span_id FROM span_search_index WHERE project_id = 'mine' AND input_text ILIKE '%{reborn_text}%' FORMAT TSV"
    ).splitlines()
    assert reborn_hits == ["a3"]


def test_a_trace_is_recorded_before_it_is_erased(live_client):
    class Refusing:
        def execute(self, sql):
            if sql.startswith(("PURGE", "DELETE")):
                raise RuntimeError("the server went away")
            return live_client.execute(sql)

    trace_id = str(uuid.uuid4())
    _store(live_client, "mine", trace_id, "a1")
    with pytest.raises(RuntimeError):
        purge_trace(Refusing(), "mine", trace_id)
    assert _tombstones(live_client, trace_id) == ["mine"]


def test_a_batch_with_an_unusable_item_writes_nothing(live_client):
    trace_id = str(uuid.uuid4())
    for bad in (RetentionItem("mine", "0" * 32), RetentionItem("mine", ""), RetentionItem("", trace_id)):
        with pytest.raises(ValueError):
            run_retention(live_client, [RetentionItem("mine", trace_id), bad], dry_run=False)
    assert _tombstones(live_client, trace_id) == []


@pytest.mark.parametrize("text", ["x\\' OR 1 = 1 -- ", "x' OR 1 = 1 -- ", "ends with \\", "\\\\' OR 1 = 1 -- "])
def test_a_crafted_id_or_user_name_stays_a_text(live_client, monkeypatch, tmp_path, text):
    trace_id = str(uuid.uuid4())
    _store(live_client, "bystander", trace_id, "b1")
    run_retention(live_client, [RetentionItem(text, trace_id), RetentionItem("mine", text)], dry_run=False, cleanup_tables=())
    assert _spans(live_client, trace_id) == [("bystander", "b1")]

    monkeypatch.setenv("FI_MIGRATION_USER", text)
    name = f"900_{uuid.uuid4().hex}.sql"
    (tmp_path / name).write_text("SELECT 1;")
    SchemaApplier(live_client, tmp_path).apply()
    stored = live_client.execute(f"SELECT applied_by, mode FROM fi_schema_migrations WHERE filename = '{name}' FORMAT JSONEachRow")
    assert json.loads(stored) == {"applied_by": text, "mode": "apply"}
