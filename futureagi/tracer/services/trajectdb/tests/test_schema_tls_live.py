"""The schema tools against a server whose certificate a private CA signed, as in
the production deployment."""

from __future__ import annotations

import importlib
import os
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.query_builders.tests.live_server import (
    BINARY,
    certificate,
    free_ports,
)

MIGRATION = Path(__file__).parents[5] / "deploy/migration"


@pytest.fixture(scope="module")
def server():
    with tempfile.TemporaryDirectory(prefix="fagi-tdb-tls-", dir="/tmp") as name:
        folder = Path(name)
        ca, cert, key = certificate(folder)
        port, health = free_ports(2)
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(folder / "db"), "--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{health}", "--max-query-memory-mb", "512"]
            + ["--tls-cert", str(cert), "--tls-key", str(key)],
            env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            url = f"https://127.0.0.1:{port}"
            client = TrajectDbClient(url, ca_cert=str(ca), timeout_seconds=10)
            for _ in range(300):
                try:
                    client.select_one()
                    break
                except Exception:
                    assert process.poll() is None
                    time.sleep(0.1)
            else:
                raise AssertionError("TrajectDB did not become ready")
            yield url, str(ca)
        finally:
            process.kill()
            process.wait(timeout=10)


def migration_client():
    sys.path.insert(0, str(MIGRATION))
    try:
        return importlib.import_module("futureagi_migrate.schema").TrajectDBHTTP
    finally:
        sys.path.remove(str(MIGRATION))


@pytest.mark.parametrize("tool", ["app", "migration"])
def test_a_private_ca_is_trusted_only_when_it_is_named(server, monkeypatch, tool):
    url, ca = server
    http = TrajectDBHTTP if tool == "app" else migration_client()
    monkeypatch.delenv("TRAJECTDB_CA_CERT", raising=False)
    with pytest.raises(RuntimeError, match="CERTIFICATE_VERIFY_FAILED"):
        http(url).execute("SELECT 1")
    assert "1" in http(url, ca_cert=ca).execute("SELECT 1")
    monkeypatch.setenv("TRAJECTDB_CA_CERT", ca)
    assert "1" in http(url).execute("SELECT 1")
    # The name still has to be one the certificate has.
    assert http(url)._tls.check_hostname and http(url)._tls.verify_mode == ssl.CERT_REQUIRED
    monkeypatch.setenv("TRAJECTDB_CA_CERT", "/nowhere/ca.crt")
    with pytest.raises(OSError):
        http(url)


def test_the_schema_is_applied_over_tls(server, monkeypatch):
    url, ca = server
    monkeypatch.setenv("TRAJECTDB_CA_CERT", ca)
    SchemaApplier(TrajectDBHTTP(url)).apply()
    client = TrajectDbClient(url, ca_cert=ca, timeout_seconds=10)
    assert client.query("SELECT count() AS n FROM fi_schema_migrations").as_dicts()[0]["n"] >= 7
