"""Live bounded-read regression coverage for Cluster RCA on TrajectDB 1.14.2."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns, span_row

BINARY = (
    os.environ.get("TRAJECTDB_TEST_BINARY")
    or os.environ.get("TRAJECTDB_BINARY")
    or shutil.which("trajectdb")
)
PORT = 14493
DATA = Path("/tmp/fagi-w5c-rca")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _port_available(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


@contextlib.contextmanager
def _server():
    if not BINARY or not Path(BINARY).is_file():
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    shutil.rmtree(DATA, ignore_errors=True)
    DATA.mkdir(parents=True)
    log = DATA / "server.log"
    port = PORT if _port_available(PORT) else _free_port()
    health = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with log.open("w") as output:
        process = subprocess.Popen(
            [
                BINARY,
                "serve",
                "--data",
                str(DATA / "db"),
                "--bind",
                f"127.0.0.1:{port}",
                "--health-bind",
                f"127.0.0.1:{health}",
                "--allow-insecure-bind",
                "--max-query-memory-mb",
                "512",
                "--wal-fsync-every",
                "0",
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=20)
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail(log.read_text()[-2000:])
            try:
                client.select_one()
                break
            except TrajectDbError:
                time.sleep(0.05)
        else:
            pytest.fail("TrajectDB did not become ready")
        assert apply_schema(["--url", f"http://127.0.0.1:{port}"]) == 0
        yield client
    finally:
        client.close()
        if process.poll() is None:
            process.kill()
        process.wait()
        shutil.rmtree(DATA, ignore_errors=True)


def _span(project: str, trace: str, span_id: str, at: datetime, **fields: Any) -> dict:
    values = dict.fromkeys(SPAN_FIELDS)
    values.update(
        {
            "project_id": project,
            "trace_id": trace,
            "id": span_id,
            "name": fields.pop("name", span_id),
            "observation_type": fields.pop("observation_type", "chain"),
            "start_time": at,
            "end_time": at + timedelta(milliseconds=1),
            "created_at": at,
            "updated_at": at,
            "status": fields.pop("status", "OK"),
            "status_message": fields.pop("status_message", ""),
            "input": fields.pop("input", ""),
            "output": fields.pop("output", ""),
            "org_id": fields.pop("org_id", str(uuid.uuid4())),
            "deleted": False,
            **fields,
        }
    )
    return span_row(values, ingested_at_ns=epoch_ns(at))


class _RecordingReader:
    def __init__(self, reader: TrajectDbSpanReader):
        self.reader = reader
        self.sql: list[str] = []
        self._raw_query = reader.query
        reader.query = self.query

    def query(self, sql, params=None, **kwargs):
        self.sql.append(sql)
        return self._raw_query(sql, params, **kwargs)

    def __getattr__(self, name):
        return getattr(self.reader, name)


def test_cluster_rca_pages_group_in_sql_stops_batches_and_scopes_project(monkeypatch):
    from tracer.services.trajectdb import cluster_rca_spans as cluster

    project_a = str(uuid.uuid4())
    project_b = str(uuid.uuid4())
    trace = str(uuid.uuid4())
    at = datetime(2026, 12, 30, tzinfo=UTC)
    rows = [
        _span(project_a, trace, f"a-{i:03d}", at + timedelta(seconds=i))
        for i in range(40)
    ]
    matching_rows = [
        _span(project_a, str(uuid.uuid4()), f"match-{i:02d}", at, input="bounded needle")
        for i in range(35)
    ]
    rows += matching_rows
    rows += [_span(project_b, trace, "same-id-b", at, input="other project")]

    with _server() as client:
        client.insert_rows("spans", rows)
        recorder = _RecordingReader(TrajectDbSpanReader(client))
        monkeypatch.setattr(cluster, "get_reader", lambda _deadline: recorder)

        page, total = cluster.list_spans_in_traces(
            project_a, [trace], limit=3, offset=5
        )
        assert total == 40
        assert [row["span_id"] for row in page] == ["a-005", "a-006", "a-007"]
        list_sql = "\n".join(recorder.sql)
        assert "ORDER BY trace_id ASC, start_time ASC, id ASC" in list_sql
        assert "LIMIT {page_limit:UInt64} OFFSET {page_offset:UInt64}" in list_sql

        recorder.sql.clear()
        messages, message_total = cluster.error_messages_in_traces(
            project_a, [trace], limit=1
        )
        assert messages == [] and message_total == 0
        assert "GROUP BY status_message" in recorder.sql[0]
        assert "LIMIT {page_limit:UInt64} OFFSET {bucket_offset:UInt64}" in recorder.sql[0]

        recorder.sql.clear()
        matches, counts = cluster.search_spans_in_traces(
            project_a,
            [row["trace_id"] for row in rows if row["project_id"] == project_a],
            "bounded needle",
            limit=2,
        )
        expected = [
            row["id"] for row in sorted(matching_rows, key=lambda row: row["trace_id"])
        ][:2]
        assert [row["span_id"] for row in matches] == expected
        assert counts == (35, 35)
        search_statements = [sql for sql in recorder.sql if "positionCaseInsensitiveUTF8" in sql]
        # The first statement is the page scan. The two follow-up count
        # statements are DB-side aggregates over the two trace-id batches.
        # Without early stop there would be an additional page-scan batch.
        assert len(search_statements) == 3


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
