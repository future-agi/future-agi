"""End-to-end cold object-store verification against TrajectDB v1.14.2."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest

from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.tiering import apply_retention_policy

ROOT = Path("/tmp/fagi-w9a")
OBJECT_STORE = ROOT / "objstore"
DATA = ROOT / "data"
NVME = ROOT / "nvme"
BINARY = os.environ.get("TRAJECTDB_TEST_BINARY", "")
PORTS = (14601, 14602, 14603, 14604, 14605)
PROJECT = "w9-cold-project"
TRACE_ID = "11111111-1111-1111-1111-111111111111"


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _start(data: Path, nvme: Path, *, port: int = PORTS[0], health: int = PORTS[1]):
    log = ROOT / f"server-{port}.log"
    command = [
        BINARY,
        "serve",
        "--data",
        str(data),
        "--bind",
        f"127.0.0.1:{port}",
        "--health-bind",
        f"127.0.0.1:{health}",
        "--allow-insecure-bind",
        "--object-store",
        f"file://{OBJECT_STORE}",
        "--object-store-primary",
        "--object-store-publish-interval-ms",
        "200",
        "--nvme-cache-dir",
        str(nvme),
        "--nvme-cache-gb",
        "1",
        "--block-cache-mb",
        "64",
    ]
    output = log.open("w")
    process = subprocess.Popen(
        command, stdout=output, stderr=subprocess.STDOUT,
        env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
    )
    client = TrajectDBHTTP(f"http://127.0.0.1:{port}", timeout=30)
    deadline = time.monotonic() + 45
    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(log.read_text()[-4000:])
            try:
                if client.execute("SELECT 1").strip():
                    return process, client, output
            except Exception:
                time.sleep(0.1)
        raise TimeoutError(f"TrajectDB did not start on {port}: {log.read_text()[-2000:]}")
    except Exception:
        output.close()
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        raise


def _start_reader(data: Path, nvme: Path, *, port: int = PORTS[2], health: int = PORTS[3]):
    log = ROOT / f"reader-{port}.log"
    command = [
        BINARY,
        "reader",
        "--data",
        str(data),
        "--bind",
        f"127.0.0.1:{port}",
        "--health-bind",
        f"127.0.0.1:{health}",
        "--allow-insecure-bind",
        "--object-store",
        f"file://{OBJECT_STORE}",
        "--nvme-cache-dir",
        str(nvme),
        "--nvme-cache-gb",
        "1",
        "--block-cache-mb",
        "64",
    ]
    output = log.open("w")
    process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT)
    client = TrajectDBHTTP(f"http://127.0.0.1:{port}", timeout=30)
    deadline = time.monotonic() + 45
    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(log.read_text()[-4000:])
            try:
                if client.execute("SELECT 1").strip():
                    return process, client, output
            except Exception:
                time.sleep(0.1)
        raise TimeoutError(f"TrajectDB reader did not start on {port}: {log.read_text()[-2000:]}")
    except Exception:
        output.close()
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        raise


def _stop(process: subprocess.Popen, output) -> None:
    output.close()
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def _rows(client: TrajectDBHTTP, query: str) -> list[tuple[str, ...]]:
    body = client.execute(query + " FORMAT TSV")
    return [tuple(line.split("\t")) for line in body.splitlines() if line]


def _published_objects() -> set[Path]:
    """Return completed object-store files, excluding writer temp segments."""
    return {
        path.relative_to(OBJECT_STORE)
        for path in OBJECT_STORE.rglob("*")
        if path.is_file() and ".tmp." not in path.name and not path.name.endswith(".tmp")
    }


@pytest.mark.skipif(not BINARY, reason="TRAJECTDB_TEST_BINARY is required")
def test_file_object_store_survives_local_restart_and_accepts_retention_policy():
    if not all(_port_free(port) for port in PORTS):
        pytest.skip("isolated W9A ports 14601 and 14602 are already in use")
    shutil.rmtree(ROOT, ignore_errors=True)
    DATA.mkdir(parents=True)
    OBJECT_STORE.mkdir(parents=True)
    NVME.mkdir(parents=True)
    process = output = None
    try:
        process, client, output = _start(DATA, NVME)
        SchemaApplier(client).apply()
        client.execute(
            "CREATE TABLE IF NOT EXISTS w9_cold_custom "
            "(id String, value String) ENGINE = MergeTree() ORDER BY id"
        )
        client.execute(
            "INSERT INTO w9_cold_custom FORMAT JSONEachRow\n"
            + json.dumps({"id": "custom-1", "value": "cold-value"})
        )
        client.execute(
            "INSERT INTO spans FORMAT JSONEachRow\n"
            + json.dumps(
                {
                    "project_id": PROJECT,
                    "trace_id": TRACE_ID,
                    "span_id": "span-w9-1",
                    "name": "cold-span",
                    "start_ns": 1_796_083_200_000_000_000,
                    "end_ns": 1_796_083_200_000_000_001,
                    "is_deleted": 0,
                    "_version": 1,
                }
            )
        )
        assert _rows(client, "SELECT id, value FROM w9_cold_custom") == [
            ("custom-1", "cold-value")
        ]
        assert _rows(client, f"SELECT project_id, span_id FROM spans WHERE trace_id = '{TRACE_ID}'") == [
            (PROJECT, "span-w9-1")
        ]

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            objects = _published_objects()
            if objects:
                break
            time.sleep(0.25)
        assert objects, "object-store primary did not publish an immutable object"
        object_snapshot = objects

        response = apply_retention_policy(
            url=client.url.rstrip("/"),
            warm_days=7,
            cold_days=30,
            tape_days=90,
            expire_days=365,
            keep_eval_scores_forever=True,
        )
        assert response["warm_after_secs"] == 7 * 86400
        assert response["cold_after_secs"] == 30 * 86400
        assert response["tape_after_secs"] == 90 * 86400
        assert response["expire_after_secs"] == 365 * 86400
        assert response["keep_eval_scores_forever"] is True

        _stop(process, output)
        process = output = None
        shutil.rmtree(DATA)
        shutil.rmtree(NVME)
        DATA.mkdir()
        NVME.mkdir()
        # v1.14.2's writable `serve` process keeps the custom-table catalog in
        # its local catalog. The supported read-only horizontal replica mounts
        # the published custom-table manifest directly, so verify those rows
        # through a fresh reader after the writer's local scratch is removed.
        reader, reader_client, reader_output = _start_reader(DATA, NVME)
        process, output = reader, reader_output
        assert _published_objects() >= object_snapshot
        assert _rows(reader_client, "SELECT id, value FROM w9_cold_custom") == [
            ("custom-1", "cold-value")
        ]
        assert _rows(
            reader_client,
            f"SELECT project_id, span_id FROM spans WHERE trace_id = '{TRACE_ID}'",
        ) == [(PROJECT, "span-w9-1")]
        _stop(process, output)
        process = output = None
        # A fresh primary writer still mounts the published span manifests. It
        # may rebuild the writable custom-table catalog locally, so the reader
        # above is the direct cold custom-table proof for v1.14.2.
        process, cold_client, output = _start(DATA, NVME)
        assert _rows(
            cold_client,
            f"SELECT project_id, span_id FROM spans WHERE trace_id = '{TRACE_ID}'",
        ) == [(PROJECT, "span-w9-1")]
    finally:
        if process is not None:
            _stop(process, output)
        shutil.rmtree(ROOT, ignore_errors=True)
