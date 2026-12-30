"""Live WS-CH-01 schema verification.

Run with the supplied binary available at ``/Users/nikhilpareek/work/fagi-trajectdb/bin/trajectdb``
using ``pytest -q ...``. The test owns port 14405 and an ephemeral data
folder, applies every numbered SQL statement twice, checks schema history, and
runs the retention path. Set ``TRAJECTDB_LIVE=0`` to skip in unit-only jobs.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP, split_statements
from tracer.services.trajectdb.retention import RetentionItem, run_retention

ROOT = Path(__file__).resolve().parents[5]
BINARY = Path("/Users/nikhilpareek/work/fagi-trajectdb/bin/trajectdb")
PORT = 14405
HEALTH_PORT = 14406
DATA = Path("/tmp/tdb-ch01-test")
SCHEMA = ROOT / "futureagi/tracer/services/trajectdb/schema"


@pytest.fixture(scope="module")
def live_client():
    if os.getenv("TRAJECTDB_LIVE", "1").lower() in {"0", "false", "no"}:
        pytest.skip("TRAJECTDB_LIVE disabled")
    if not BINARY.is_file():
        pytest.skip(f"TrajectDB binary missing at {BINARY}")
    # This test owns the mandated port and data directory. A stale process is
    # terminated only when it uses the exact required temporary data path.
    DATA_PATH = str(DATA)
    existing = subprocess.run(["pgrep", "-f", f"trajectdb serve --data {DATA_PATH}"], capture_output=True, text=True)
    for pid in existing.stdout.split():
        try:
            os.kill(int(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
    shutil.rmtree(DATA, ignore_errors=True)
    proc = subprocess.Popen(
        [str(BINARY), "serve", "--data", str(DATA), "--bind", f"127.0.0.1:{PORT}", "--health-bind", f"127.0.0.1:{HEALTH_PORT}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    client = TrajectDBHTTP(f"http://127.0.0.1:{PORT}")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            client.execute("SELECT 1")
            break
        except Exception:
            if proc.poll() is not None:
                output = proc.stdout.read() if proc.stdout else ""
                raise RuntimeError(f"TrajectDB exited during startup: {output}")
            time.sleep(0.25)
    else:
        proc.terminate()
        raise TimeoutError("TrajectDB did not become ready on port 14405")
    try:
        yield client
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(DATA, ignore_errors=True)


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
    assert set(result.optimized) == {"saved_tags", "feedbacks", "ground_truths", "dataset_embeddings", "trace_input_embeddings", "error_embeddings", "agentcc_semantic_cache"}
    body = live_client.execute("SELECT project_id, trace_id FROM deleted_traces WHERE trace_id = '11111111111111111111111111111111'")
    assert "project-live" in body
