"""``populate`` and V6 with a real PostgreSQL and a real ``pg-mirror``."""

import os
import pathlib
import shutil
import socket
import subprocess

import pytest

from futureagi_migrate.postgres import Mirror, PostgresError, libpq_environment
from futureagi_migrate.routing import PG_TABLES
from futureagi_migrate.tests.test_live_end_to_end_migration import BINARY, PORT, levels, put, rows, run, stores, with_schema  # noqa: F401

BIN = pathlib.Path(os.environ.get("POSTGRES_TEST_BIN", "/opt/homebrew/opt/postgresql@17/bin"))
KEY = "00000000-0000-4000-8000-0000000000%02d"


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def postgres(tmp_path, monkeypatch):
    if not (BIN / "initdb").exists():
        pytest.skip("PostgreSQL is not installed")
    data, port = tmp_path / "pg", free_port()

    def tool(name, *args):
        subprocess.run([str(BIN / name), *args], check=True, capture_output=True, timeout=60)

    def start(wal_level):
        tool("pg_ctl", "-D", str(data), "-w", "-l", str(tmp_path / "pg.log"), "-o",
             f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories='' -c wal_level={wal_level} -c fsync=off", "start")

    tool("initdb", "-D", str(data), "-U", "futureagi", "-A", "trust", "--no-sync")
    start("replica")
    monkeypatch.setenv("PATH", f"{BIN}:{os.environ['PATH']}")
    dsn = f"postgresql://futureagi:unused-password@127.0.0.1:{port}/postgres"
    mirror = Mirror(dsn=dsn, target_url="")
    for name in PG_TABLES:
        mirror.query(f"CREATE TABLE {name} (id uuid PRIMARY KEY, created_at timestamptz DEFAULT now(), deleted boolean DEFAULT false)")
        mirror.query(f"INSERT INTO {name} (id) VALUES ('{KEY % 1}'), ('{KEY % 2}')")
    yield dsn, mirror, lambda level: (tool("pg_ctl", "-D", str(data), "-w", "-m", "fast", "stop"), start(level))
    subprocess.run([str(BIN / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"], capture_output=True)


def test_the_password_stays_out_of_arguments_and_texts():
    found = libpq_environment("postgresql://a%40b:p%2Fw@db:6000/app?sslmode=require")
    assert found["PGUSER"] == "a@b" and found["PGPASSWORD"] == "p/w" and found["PGPORT"] == "6000" and found["PGSSLMODE"] == "require"
    mirror = Mirror(dsn="postgresql://a:secret@db/app", target_url="http://t", api_key="key-1")
    assert "secret" not in repr(mirror) + str(mirror._command()) and "key-1" not in repr(mirror) + str(mirror._command())
    with pytest.raises(ValueError):
        libpq_environment("host=db password=secret")


def test_postgres_that_is_down_is_an_error(tmp_path):
    with pytest.raises(PostgresError):
        Mirror(dsn=f"postgresql://a@127.0.0.1:{free_port()}/x", target_url="", psql=str(BIN / "psql")).check()


def test_the_mirror_is_filled_and_compared(run, stores, postgres, monkeypatch):  # noqa: F811
    dsn, mirror, restart = postgres
    monkeypatch.setenv("TRAJECTDB_PG_DSN", dsn)
    options = ["--trajectdb-binary", str(BINARY), "--mirror-arg=--allow-private-endpoints", "--mirror-arg=--pg-tls-mode=disable", "--mirror-timeout", "60"]

    def call(*args):
        return run(*options, *args, postgres=True)

    code, result, _ = call("preflight")
    assert code == 3 and "wal_level = replica" in result["checks"]["postgres"]["error"]
    restart("logical")
    code, result, _ = call("preflight")
    assert code == 0, result
    assert call("backfill")[0] == call("freeze")[0] == call("catchup")[0] == 0
    code, _, err = call("populate")
    assert code == 0, err
    assert rows("SELECT count() AS n FROM pg_tracer_eval_logger FINAL") == [{"n": "2"}]
    code, result, err = call("verify")
    assert code == 0, err + str(result)
    assert levels(result)["V6"]["status"] == "PASS"
    assert call("cutover")[0] == 0


def test_a_mirror_that_lacks_a_row_is_drift(run, stores, postgres, monkeypatch):  # noqa: F811
    dsn, mirror, restart = postgres
    restart("logical")
    monkeypatch.setenv("TRAJECTDB_PG_DSN", dsn)
    options = ["--trajectdb-binary", str(BINARY), "--mirror-arg=--allow-private-endpoints", "--mirror-arg=--pg-tls-mode=disable", "--mirror-timeout", "60"]
    for phase in ("backfill", "freeze", "catchup", "populate"):
        assert run(*options, phase, postgres=True)[0] == 0
    mirror.query(f"INSERT INTO model_hub_score (id) VALUES ('{KEY % 3}')")
    code, result, _ = run(*options, "verify", postgres=True)
    assert code == 2 and levels(result)["V6"]["status"] == "DRIFT"
    assert run(*options, "cutover", postgres=True)[0] == 3
