"""``populate`` and V6 with a real PostgreSQL and a real ``pg-mirror``."""

import json
import os
import pathlib
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from futureagi_migrate.adapters import AdapterError, TrajectDBTarget
from futureagi_migrate.mirror_rows import differs_in_key_type_only, same_value
from futureagi_migrate.postgres import Mirror, PostgresError, _behind, _lsn, libpq_environment
from futureagi_migrate.routing import PG_TABLES
from futureagi_migrate.tests.test_live_end_to_end_migration import BINARY, PORT, levels, put, rows, run, stores, target, with_schema  # noqa: F401

BIN = pathlib.Path(os.environ.get("POSTGRES_TEST_BIN", "/opt/homebrew/opt/postgresql@17/bin"))
KEY = "00000000-0000-4000-8000-0000000000%02d"
USAGE = "usage_apicalllog"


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
        if name == USAGE:  # The one table whose key is a number.
            mirror.query(
                f"CREATE TABLE {name} (id bigserial PRIMARY KEY, log_id uuid DEFAULT gen_random_uuid(), config jsonb, cost numeric(12, 6),"
                " status text, created_at timestamptz DEFAULT now(), deleted boolean DEFAULT false)"
            )
            mirror.query(
                f"INSERT INTO {name} (config, cost, status) SELECT jsonb_build_object('n', n, 'path', E'a\\\\b \"ü\"'), n / 7.0,"
                " CASE WHEN n % 3 > 0 THEN E'line\\n\\ttab \\\\' END FROM generate_series(1, 2500) AS n"
            )
            continue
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
    assert levels(result)["V6"]["examples"][0]["tables"] == ["model_hub_score"]
    assert run(*options, "cutover", postgres=True)[0] == 3


def test_a_number_kept_as_text_is_no_drift_and_hides_none(run, stores, postgres, monkeypatch):  # noqa: F811
    """A store of an earlier release holds the usage table's key as text, and
    the mirror's own check then calls every row of it missing and extra."""
    dsn, mirror, restart = postgres
    restart("logical")
    monkeypatch.setenv("TRAJECTDB_PG_DSN", dsn)
    target(f"DROP TABLE pg_{USAGE}")
    target(
        f"CREATE TABLE pg_{USAGE} (id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0, _peerdb_synced_at String DEFAULT '',"
        " created_at Nullable(String), deleted Nullable(Bool), log_id Nullable(String), status Nullable(String), config String DEFAULT '{}')"
        " ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY (id)"
    )
    options = ["--trajectdb-binary", str(BINARY), "--mirror-arg=--allow-private-endpoints", "--mirror-arg=--pg-tls-mode=disable", "--mirror-timeout", "60"]

    def call(*args):
        return run(*options, *args, postgres=True)

    for phase in ("backfill", "freeze", "catchup", "populate"):
        assert call(phase)[0] == 0
    code, result, err = call("--levels", "V6", "verify")
    # Only V6 was asked for, so that is all a pass can say.
    v6 = levels(result)["V6"]
    assert v6["status"] == "PASS", err + str(result)
    [usage] = v6["details"]["key_type_differs"]
    assert usage["table"] == USAGE and usage["rows"] == 2500 and usage["different"] == 0 and v6["details"]["exit_code"] == 1

    # One real difference among the false ones is found, by key and column.
    [row] = rows(f"SELECT * FROM pg_{USAGE} FINAL WHERE id = '7'")
    put(f"pg_{USAGE}", {**row, "status": "tampered", "_peerdb_version": int(row["_peerdb_version"]) + 1})
    code, result, _ = call("--levels", "V6", "verify")
    v6 = levels(result)["V6"]
    assert v6["status"] == "DRIFT" and v6["details"]["key_type_differs"][0]["examples"] == [{"key": "7", "columns": ["status"]}]
    assert "tampered" not in str(result)
    code, _, err = call("--mirror-arg=--heal-drift", "verify")
    assert code == 1 and "--heal-drift" in err


PG_OPTIONS = ["--trajectdb-binary", str(BINARY), "--mirror-arg=--allow-private-endpoints", "--mirror-arg=--pg-tls-mode=disable", "--mirror-timeout", "60"]


def broken_mirror(path, text="Error: HTTP error: TrajectDB HTTP sink error 500: Code: 241. DB::Exception: Resource exhausted"):
    """The mirror as it ended in the rehearsal: with code 1 and no answer."""
    path.write_text(f"#!/bin/sh\necho '{text}' >&2\nexit 1\n")
    path.chmod(0o755)
    return str(path)


def test_a_large_table_is_compared_by_its_key(run, stores, postgres, monkeypatch, tmp_path):  # noqa: F811
    """What took the store down: the mirror sorts a table once per page. A large
    one is read in ranges of its key, whose order is that of numbers here."""
    dsn, mirror, restart = postgres
    restart("logical")
    monkeypatch.setenv("TRAJECTDB_PG_DSN", dsn)
    monkeypatch.setattr("futureagi_migrate.postgres.MIRROR_CHECK_ROWS", 100)
    monkeypatch.setattr("futureagi_migrate.mirror_rows._BLOCK", 300)
    for phase in ("backfill", "freeze", "catchup"):
        assert run(*PG_OPTIONS, phase, postgres=True)[0] == 0
    code, result, err = run(*PG_OPTIONS, "populate", postgres=True)
    assert code == 0, err
    assert result["mirror"]["compacted"][USAGE] == 2500 and result["mirror"]["compacted"]["model_hub_score"] == 2

    def v6(*options):
        code, result, _ = run(*PG_OPTIONS, *options, "--levels", "V6", "verify", postgres=True)
        found = levels(result)["V6"]
        return code, found, found.get("details", {})

    _, found, details = v6()
    assert found["status"] == "PASS" and details["exit_code"] == 0 and details["rows"] == 2500 + 2 * (len(PG_TABLES) - 1), found
    [usage] = details["compared_by_content"]
    assert usage["table"] == USAGE and usage["rows"] == 2500 and usage["different"] == 0

    # The mirror breaks off: each table is compared here, and equal is equal.
    code, found, details = v6("--trajectdb-binary", broken_mirror(tmp_path / "broken"))
    assert found["status"] == "PASS" and len(details["compared_by_content"]) == len(PG_TABLES) and "Code: 241" in details["last_lines"][0]

    # A changed row, one that is missing in the middle, one too many there, and two after the end.
    [row] = rows(f"SELECT * FROM pg_{USAGE} FINAL WHERE id = 1000")
    newer = {**row, "_peerdb_version": int(row["_peerdb_version"]) + 10**12}
    put(f"pg_{USAGE}", {**newer, "status": "tampered"})
    put(f"pg_{USAGE}", {**newer, "id": 7, "_peerdb_is_deleted": 1})
    mirror.query(f"DELETE FROM {USAGE} WHERE id = 2000")
    for extra in (9001, 9002):
        put(f"pg_{USAGE}", {**newer, "id": extra})
    code, found, details = v6()
    assert code == 2 and found["status"] == "DRIFT" and found["examples"] == [{"reason": "PostgreSQL and its mirror differ", "tables": [USAGE]}]
    [usage] = details["compared_by_content"]
    assert usage["different"] == 5 and usage["examples"] == [
        {"key": "7", "missing_in": "trajectdb"}, {"key": "1000", "columns": ["status"]}, {"key": "2000", "missing_in": "postgres"},
        {"key": "9001", "missing_in": "postgres"}, {"key": "9002", "missing_in": "postgres"},
    ]
    assert "tampered" not in str(found)


def test_a_check_that_breaks_off_is_an_error_and_no_drift(run, stores, postgres, monkeypatch, tmp_path):  # noqa: F811
    dsn, _, restart = postgres
    restart("logical")
    monkeypatch.setenv("TRAJECTDB_PG_DSN", dsn)
    for phase in ("backfill", "freeze", "catchup", "populate"):
        assert run(*PG_OPTIONS, phase, postgres=True)[0] == 0

    def too_much(*args, **kwargs):
        raise AdapterError("target TrajectDB: HTTP 500: Code: 241. DB::Exception: Resource exhausted", status=500, detail="Code: 241")

    monkeypatch.setattr("futureagi_migrate.postgres.compare_table", too_much)
    code, result, _ = run(*PG_OPTIONS, "--trajectdb-binary", broken_mirror(tmp_path / "broken"), "verify", postgres=True)
    v6 = levels(result)["V6"]
    assert code == 3 and result["status"] == "ERROR" and v6["status"] == "ERROR" and v6["mismatches"] == 0
    assert set(v6["details"]["not_checked"]) == set(PG_TABLES) and "Code: 241" in v6["details"]["not_checked"][USAGE] and "different" not in v6["details"]
    assert all(levels(result)[name]["status"] == "PASS" for name in ("V1", "V2", "V3", "V4", "V5", "V7"))
    code, _, err = run(*PG_OPTIONS, "cutover", postgres=True)
    assert code == 3 and "verify" in err
    # Nor is a missing tool, or a compaction that is refused.
    code, result, _ = run(*PG_OPTIONS, "--trajectdb-binary", str(tmp_path / "none"), "--levels", "V6", "verify", postgres=True)
    assert code == 3 and "is not installed" in levels(result)["V6"]["error"]
    target("DROP TABLE pg_model_hub_score")
    code, result, _ = run(*PG_OPTIONS, "--levels", "V6", "verify", postgres=True)
    assert code == 3 and levels(result)["V6"]["status"] == "ERROR"


def test_the_history_of_a_mirrored_table_is_joined_and_its_deletions_stay(stores):  # noqa: F811
    for version in range(1, 6):
        for n in range(20):
            put("pg_model_hub_score", {"id": KEY % n, "_peerdb_version": version, "_peerdb_is_deleted": int(version == 5 and n < 5)})
    mirror = Mirror(dsn="postgresql://a@b/c", target_url="", tables=("model_hub_score", "model_hub_row"))
    assert mirror.compact(TrajectDBTarget(f"http://127.0.0.1:{PORT}")) == {"model_hub_score": 20, "model_hub_row": 0}
    assert rows("SELECT count() AS n FROM pg_model_hub_score FINAL WHERE _peerdb_is_deleted = 0") == [{"n": "15"}]


def test_populate_after_a_verification_undoes_it(run, stores, postgres, monkeypatch):  # noqa: F811
    """The order is backfill, freeze, catchup, populate, verify, cutover."""
    dsn, mirror, restart = postgres
    restart("logical")
    monkeypatch.setenv("TRAJECTDB_PG_DSN", dsn)

    def call(phase):
        return run(*PG_OPTIONS, phase, postgres=True)

    assert call("freeze")[0] == call("catchup")[0] == call("populate")[0] == 3
    assert call("backfill")[0] == call("freeze")[0] == 0
    code, _, err = call("populate")
    assert code == 3 and "backfill, freeze, catchup, populate, verify, cutover" in err
    assert call("catchup")[0] == call("populate")[0] == call("verify")[0] == 0
    # Applied by this populate, so the verification before has not seen it.
    mirror.query(f"INSERT INTO model_hub_score (id) VALUES ('{KEY % 3}')")
    assert call("populate")[0] == 0
    assert rows("SELECT count() AS n FROM pg_model_hub_score FINAL") == [{"n": "3"}]
    code, _, err = call("cutover")
    assert code == 3 and "verify" in err and "The order is" in err
    assert call("verify")[0] == call("cutover")[0] == 0


READY = {"ready": True, "lag_ms": 0, "wal_lag_bytes": 0, "server_wal_end": 5000, "applied": 5000}


@pytest.mark.parametrize("state, behind", [
    ({}, ""), ({"wal_lag_bytes": 1000}, ""), ({"wal_lag_bytes": 605_000_000}, "605000000 bytes"), ({"wal_lag_bytes": None}, "does not say"), ({"server_wal_end": 0}, "does not say"),
    ({"applied": 3999}, "not applied"), ({"lag_ms": 1001, "wal_lag_bytes": 1}, "1001 ms"), ({"lag_ms": None}, ""), ({"ready": False}, "not ready"),
])
def test_a_mirror_with_changes_waiting_is_not_ready(state, behind):
    found = _behind({**READY, **state}, 1000, 1_000_000, 4000)
    assert (found == "") if not behind else (behind in found)


def test_quiet_postgres_is_ready_even_when_lag_age_is_stale():
    state = {**READY, "wal_lag_bytes": 0, "lag_ms": 15_978, "applied": 5_000}
    assert _behind(state, 1_000, 1_000_000, 5_000) == ""


def test_active_wal_lag_still_honors_lag_age():
    state = {**READY, "wal_lag_bytes": 1, "lag_ms": 15_978, "applied": 5_000}
    assert "15978 ms" in _behind(state, 1_000, 1_000_000, 5_000)


def test_wal_lag_limit_blocks_even_with_zero_replication_age():
    state = {**READY, "wal_lag_bytes": 1_000_001, "lag_ms": 0, "applied": 5_000}
    assert "1000001 bytes" in _behind(state, 1_000, 1_000_000, 5_000)


def test_no_lag_in_time_says_nothing_of_what_waits(monkeypatch):
    """``populate`` against a mirror service that says what it said in the
    rehearsal: ready, no lag, and 605 MB of changes that it had not applied."""
    status = {"replication_lag_ms": 0, "wal_lag_bytes": 605_000_000, "server_wal_end_lsn": "1/24000000", "confirmed_flush_lsn": "1/0", "snapshot_complete": True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(status).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(Mirror, "_wal_position", lambda self: _lsn("1/23FFFF00"))
        mirror = Mirror(dsn="postgresql://a@b/c", target_url="", status_url=f"http://127.0.0.1:{server.server_port}/status")
        with pytest.raises(PostgresError, match="605000000 bytes of PostgreSQL's log wait"):
            mirror.bootstrap(max_lag_ms=1000, timeout=1, report=lambda event: None)
        status |= {"wal_lag_bytes": 256, "confirmed_flush_lsn": "1/23FFFF00"}
        state = mirror.bootstrap(max_lag_ms=1000, timeout=5, report=lambda event: None)
        assert state["wal_lag_bytes"] == 256 and state["applied"] == _lsn("1/23FFFF00")
        del status["wal_lag_bytes"]  # A mirror that does not say it is not believed.
        with pytest.raises(PostgresError, match="does not say"):
            mirror.bootstrap(max_lag_ms=1000, timeout=1, report=lambda event: None)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("missing, extra, more, false_drift", [
    (["[1]", "[2]"], ['["2"]', '["1"]'], {}, True),
    (["[1]", "[2]"], ['["1"]'], {"trajectdb_row_count": 1}, False),
    (["[1]"], ['["2"]'], {}, False),
    (['["a"]'], ['["a"]'], {}, False),
    (["[1]"], ['["1"]'], {"mismatched_pks": ["[3]"]}, False),
    ([], [], {}, False),
])
def test_only_the_type_of_a_key_is_let_through(missing, extra, more, false_drift):
    result = {"missing_in_trajectdb": missing, "extra_in_trajectdb": extra, "mismatched_pks": [], "pg_row_count": 2, "trajectdb_row_count": 2, **more}
    assert differs_in_key_type_only(result) is false_drift


@pytest.mark.parametrize("written, stored, same", [
    ("2026-12-30 14:54:42.230539+00", "2026-12-30 14:54:42.230539+00", True), ("2026-12-30 14:54:42+00", "2026-12-30T14:54:42.000000Z", True),
    ("2026-12-30 14:54:42+00", "2026-12-30 14:54:43+00", False), ("true", True, True), ("false", True, False), ("0.142857", 0.142857, True),
    ("1.500000", "1.5", True), ("1.5", 1.6, False), ('{"a": 1}', '{"a":1}', True), ('{"a": 1}', '{"a":2}', False), (None, None, True), (None, "x", False), ("", None, False),
])
def test_values_are_compared_by_what_they_say(written, stored, same):
    assert same_value(written, stored) is same
