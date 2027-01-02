"""The PostgreSQL mirror: bootstrap, health and what continuous evals read.

The live tests start a throwaway ``trajectdb serve``. The ones that need a mirror
also start a PostgreSQL cluster and a real ``trajectdb pg-mirror``: an HTTP 200
proves little here, since a dictionary over a table nobody fills answers 200 too.

The binary is ``TRAJECTDB_TEST_BINARY``, ``trajectdb`` on ``PATH`` or
``bin/trajectdb`` beside the repository; PostgreSQL's ``initdb`` must be on
``PATH``. Tests without what they need are skipped. No other service is used:

    python -m pytest -c /dev/null --rootdir . --noconftest \
        --ds=tfc.settings.test \
        tracer/services/trajectdb/tests/test_cdc_bootstrap_consistency.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tracer.services.trajectdb import cdc_bootstrap, consistency
from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.consistency import (
    MIRRORED_TABLES,
    USAGE_TABLE,
    MirrorNotReadyError,
    MirrorProgress,
    check_cdc_health,
    mirror_target,
    mirrored_tables,
    mirrored_through,
)
from tracer.services.trajectdb.health import PgMirrorHealth, PgMirrorHealthClient

pytestmark = pytest.mark.unit

WORKSPACE = Path(__file__).resolve().parents[6]
PREFERRED_PORT = 14429
TARGETS = tuple(map(mirror_target, MIRRORED_TABLES))
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

STATUS = {
    "slot": "futureagi_pg_mirror",
    "publication": "futureagi_publication",
    "ready": True,
    "snapshot_complete": True,
    "lag_alert_active": False,
    "wal_lag_bytes": 0,
    "replication_lag_ms": 0,
}
METRICS = """\
# HELP trajectdb_component_ready Component readiness (1=ready, 0=not ready)
trajectdb_component_ready{role="pg_mirror",slot="futureagi_pg_mirror"} 1
# TYPE trajectdb_pg_mirror_wal_lag_bytes gauge
trajectdb_pg_mirror_wal_lag_bytes{slot="futureagi_pg_mirror"} 4096
trajectdb_pg_mirror_confirmed_flush_lsn{slot="futureagi_pg_mirror"} 22515432
trajectdb_pg_mirror_server_wal_end_lsn{slot="futureagi_pg_mirror"} 22519528
trajectdb_pg_mirror_replication_lag_ms{slot="futureagi_pg_mirror"} 166
trajectdb_pg_mirror_dlq_rows_total{slot="futureagi_pg_mirror"} 0
"""


# -- the mirror's listener ---------------------------------------------------


@contextmanager
def _listener(
    status: dict | None = None, metrics: str = METRICS, code: int = 200
) -> Iterator[PgMirrorHealthClient]:
    """A real HTTP server in place of the mirror's ``--metrics-bind``."""
    replies = {
        "/status": json.dumps({**STATUS, **(status or {})}),
        "/metrics": metrics,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's naming
            body = replies.get(self.path, "").encode()
            self.send_response(code if self.path in replies else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield PgMirrorHealthClient(f"http://127.0.0.1:{server.server_port}/status")
    finally:
        server.shutdown()
        server.server_close()


class _Catalog:
    """A TrajectDB client that only knows ``system.tables``."""

    database = "default"

    def __init__(self, engines: dict[str, str]) -> None:
        self.engines = engines

    def query(self, _sql: str, params: dict) -> SimpleNamespace:
        return SimpleNamespace(
            rows=[(n, self.engines[n]) for n in params["names"] if n in self.engines]
        )


def _all_tables() -> dict[str, str]:
    return dict.fromkeys(TARGETS, "ReplacingMergeTree")


def test_the_usage_table_is_mirrored_only_where_it_exists():
    assert len(mirrored_tables(include_usage=True)) == 17
    without = mirrored_tables(include_usage=False)
    assert len(without) == 16
    assert USAGE_TABLE not in without


def test_health_reads_status_and_metrics():
    with _listener() as mirror:
        health = check_cdc_health(
            client=_Catalog(_all_tables()), mirror=mirror, include_usage=True
        )
    assert health.status == "healthy"
    assert health.problems == ()
    assert health.progress == MirrorProgress(
        confirmed_flush_lsn=22515432,
        server_wal_end_lsn=22519528,
        wal_lag_bytes=4096,
        replication_lag_ms=166,
        dlq_rows_total=0,
    )


@pytest.mark.parametrize(
    ("status", "problem"),
    [
        ({"lag_alert_active": True}, "lag_alert"),
        ({"snapshot_complete": False}, "snapshot_incomplete"),
        # A mirror that never got going has no lag to report.
        ({"ready": False, "wal_lag_bytes": 0}, "mirror_not_ready"),
    ],
)
def test_a_mirror_that_is_behind_is_degraded(status, problem):
    with _listener(status) as mirror:
        health = check_cdc_health(
            client=_Catalog(_all_tables()), mirror=mirror, include_usage=True
        )
    assert (health.status, health.problems) == ("degraded", (problem,))


def test_dead_lettered_rows_and_unreadable_metrics_are_reported():
    catalog = _Catalog(_all_tables())
    lost = METRICS.replace("dlq_rows_total{slot=", "x{slot=") + (
        'trajectdb_pg_mirror_dlq_rows_total{slot="s"} 3\n'
    )
    for metrics, problem in (
        (lost, "rows_dead_lettered"),
        ("not metrics", "metrics_unreadable"),
    ):
        with _listener(metrics=metrics) as mirror:
            health = check_cdc_health(client=catalog, mirror=mirror, include_usage=True)
        assert (health.status, health.problems) == ("degraded", (problem,))


def test_an_unreachable_or_failing_mirror_is_unhealthy():
    catalog = _Catalog(_all_tables())
    with _listener(code=503) as mirror:
        failing = check_cdc_health(client=catalog, mirror=mirror, include_usage=True)
    stopped = check_cdc_health(client=catalog, mirror=mirror, include_usage=True)
    for health in (failing, stopped):
        assert health.status == "unhealthy"
        assert health.problems == ("mirror_unreachable",)
        assert health.progress is None


def test_no_configured_mirror_is_disabled_not_healthy():
    health = check_cdc_health(
        client=_Catalog(_all_tables()),
        mirror=PgMirrorHealthClient(""),
        include_usage=True,
    )
    assert (health.status, health.problems) == ("disabled", ("mirror_not_configured",))


def test_missing_tables_degrade_and_a_view_in_place_of_one_is_unhealthy():
    engines = _all_tables()
    del engines["pg_model_hub_row"]
    with _listener() as mirror:
        missing = check_cdc_health(
            client=_Catalog(engines), mirror=mirror, include_usage=True
        )
        engines["pg_model_hub_score"] = "View"
        blocked = check_cdc_health(
            client=_Catalog(engines), mirror=mirror, include_usage=True
        )
    assert missing.status == "degraded"
    assert missing.missing_tables == ("pg_model_hub_row",)
    assert blocked.status == "unhealthy"
    assert blocked.blocked_tables == ("pg_model_hub_score",)


# -- how far a reader may move its watermark ---------------------------------


@pytest.mark.parametrize(
    ("status", "behind"),
    [
        ({}, None),
        ({"wal_lag_bytes": 512, "replication_lag_ms": 90_000}, None),
        ({"wal_lag_bytes": 512, "replication_lag_ms": 600_000}, timedelta(minutes=10)),
        # Idle: the time lag keeps the value of the last change applied.
        ({"wal_lag_bytes": 0, "replication_lag_ms": 600_000}, None),
    ],
)
def test_the_watermark_stops_at_what_a_late_mirror_applied(status, behind):
    with _listener(status) as mirror:
        covered = mirrored_through(NOW, mirror=mirror, now=NOW)
        earlier = NOW - timedelta(hours=1)
        assert mirrored_through(earlier, mirror=mirror, now=NOW) == earlier
    assert covered == NOW - (behind or timedelta())


@pytest.mark.parametrize(
    "status",
    [
        {"ready": False},
        {"snapshot_complete": False},
        # Stalled: a large backlog, but the time lag of the last change applied.
        {"lag_alert_active": True, "wal_lag_bytes": 2**33, "replication_lag_ms": 5},
    ],
)
def test_a_mirror_that_does_not_stream_proves_nothing(status):
    with _listener(status) as mirror, pytest.raises(MirrorNotReadyError):
        mirrored_through(NOW, mirror=mirror, now=NOW)
    with pytest.raises(MirrorNotReadyError, match="mirror_unreachable"):
        mirrored_through(NOW, mirror=mirror, now=NOW)
    assert mirrored_through(NOW, mirror=PgMirrorHealthClient("")) == NOW


# -- PostgreSQL --------------------------------------------------------------


class _Cursor:
    """Answers ``check_source``'s catalog reads from a few facts."""

    def __init__(self, **facts) -> None:
        self.facts = {
            "wal_level": "logical",
            "keyed": MIRRORED_TABLES,
            "slot": [(True, "reserved")],
            "publication": [(1,)],
            "published": MIRRORED_TABLES,
            "leftover": (),
            **facts,
        }

    def execute(self, sql: str, _params=()) -> None:
        for marker, answer in (
            ("wal_level", [(self.facts["wal_level"],)]),
            ("pg_index", [(t,) for t in self.facts["keyed"]]),
            ("peerflow_", [(s,) for s in self.facts["leftover"]]),
            ("pg_replication_slots", self.facts["slot"]),
            ("pg_publication_tables", [(t,) for t in self.facts["published"]]),
            ("pg_publication", self.facts["publication"]),
        ):
            if marker in sql:
                self.answer = answer
                return
        raise AssertionError(sql)

    def fetchall(self) -> list[tuple]:
        return list(self.answer)


def _source(health: PgMirrorHealth | None = None, **facts):
    return cdc_bootstrap.check_source(
        _Cursor(**facts),
        tables=MIRRORED_TABLES,
        health=health or PgMirrorHealth("healthy", details=STATUS),
    )


def test_a_source_the_mirror_reads_has_nothing_to_report():
    assert _source() == cdc_bootstrap.SourceState()


@pytest.mark.parametrize(
    ("facts", "words"),
    [
        ({"wal_level": "replica"}, "wal_level=replica"),
        ({"keyed": MIRRORED_TABLES[1:]}, "primary key: tracer_eval_logger"),
        ({"slot": [(False, "lost")]}, "--rebootstrap"),
        ({"published": MIRRORED_TABLES[:-1]}, f"lacks {USAGE_TABLE}"),
    ],
)
def test_what_the_mirror_cannot_get_past_is_blocked(facts, words):
    state = _source(**facts)
    assert words in state.blocked[0]
    assert len(state.blocked) == 1


def test_a_mirror_that_has_not_started_yet_is_pending_not_blocked(monkeypatch):
    monkeypatch.delenv("TRAJECTDB_PG_SLOT", raising=False)
    monkeypatch.delenv("TRAJECTDB_PG_PUBLICATION", raising=False)
    down = PgMirrorHealth("unhealthy")
    unnamed = _source(down)
    monkeypatch.setenv("TRAJECTDB_PG_SLOT", "futureagi_pg_mirror")
    monkeypatch.setenv("TRAJECTDB_PG_PUBLICATION", "futureagi_publication")
    absent = _source(down, slot=[], publication=[])
    for state in (unnamed, absent):
        assert state.blocked == ()
        assert len(state.pending) == 2
    assert "futureagi_pg_mirror does not exist yet" in absent.pending[0]


def test_slots_of_the_replaced_mirrors_are_named_and_kept():
    state = _source(leftover=("peerflow_slot_scores",))
    assert state.blocked == state.pending == ()
    assert "peerflow_slot_scores" in state.warnings[0]


def test_a_busy_table_does_not_stop_the_removal_of_the_old_capture():
    class LockTimeout(Exception):
        sqlstate = "55P03"

    class Wrapped(Exception):  # as Django raises it
        pass

    waits: list[float] = []

    class Cursor:
        statements: list[str] = []
        refused = 0

        def execute(self, sql, _params=()):
            if sql.startswith("DROP TRIGGER") and self.refused < 2:
                self.refused += 1
                raise Wrapped from LockTimeout()
            self.statements.append(sql)

        def fetchall(self):
            return [("public.model_hub_score", "fi_cdc_ins")]

    cursor = Cursor()
    removed = cdc_bootstrap.retire_outbox_capture(
        cursor, nullcontext, sleep=waits.append
    )
    assert removed == ("public.model_hub_score.fi_cdc_ins",)
    assert len(waits) == 2
    drops = [s for s in cursor.statements if s.startswith("DROP")]
    assert [s.split()[1] for s in drops] == ["TRIGGER"] + ["FUNCTION"] * 3 + [
        "TABLE"
    ] * 3

    with pytest.raises(Wrapped):
        cursor.refused = -10
        cdc_bootstrap.retire_outbox_capture(
            cursor, nullcontext, attempts=2, sleep=waits.append
        )


# -- live stores -------------------------------------------------------------


def _binary() -> str:
    beside = WORKSPACE / "bin" / "trajectdb"
    found = (
        os.environ.get("TRAJECTDB_TEST_BINARY")
        or shutil.which("trajectdb")
        or (str(beside) if beside.is_file() else None)
    )
    if found is None:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    return found


def _free_port(*wanted: int) -> int:
    """The first free one of ``wanted``, else any. Another server keeps its own."""
    for port in (*wanted, 0):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return probe.getsockname()[1]
    raise RuntimeError("no free port")


def _until(check: Callable[[], object], what: str, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except Exception:  # noqa: BLE001 - not up yet
            pass
        time.sleep(0.05)
    pytest.fail(f"timed out waiting for {what}")


@contextmanager
def _process(
    command: list[str], log: Path, *, env: dict[str, str] | None = None
) -> Iterator[subprocess.Popen]:
    with log.open("wb") as output:
        process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT, env=env)
        try:
            yield process
        finally:
            process.send_signal(signal.SIGCONT)  # a stopped one ignores SIGTERM
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@contextmanager
def _folder() -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="tdb-cdc23-test-", dir="/tmp"))  # noqa: S108
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@contextmanager
def _trajectdb(folder: Path) -> Iterator[SimpleNamespace]:
    url = f"http://127.0.0.1:{_free_port(PREFERRED_PORT)}"
    command = [_binary(), "serve", "--data", str(folder / "data")]
    command += ["--bind", url.removeprefix("http://"), "--health-bind", "127.0.0.1:0"]
    env = {**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"}
    with _process(command, folder / "trajectdb.log", env=env):
        client = TrajectDbClient(url, timeout_seconds=30)
        _until(lambda: client.select_one() is None, "trajectdb")
        yield SimpleNamespace(url=url, client=client, schema=TrajectDBHTTP(url))


@pytest.fixture
def store() -> Iterator[SimpleNamespace]:
    with _folder() as folder, _trajectdb(folder) as running:
        yield running


def _bootstrap(store, *, cursor=None, mirror=None):
    return cdc_bootstrap.bootstrap_cdc(
        client=store.client,
        schema=store.schema,
        cursor=cursor or _Cursor(),
        mirror=mirror or PgMirrorHealthClient(""),
        include_usage=True,
    )


def test_live_bootstrap_creates_every_table_and_the_006_objects(store):
    result = _bootstrap(store)

    assert result.blocked == ()
    assert set(result.created_tables) == set(TARGETS)
    assert result.schema_status == "applied"
    assert consistency.table_engines(store.client, TARGETS) == _all_tables()

    # The client raises on any status but 200.
    query = store.client.query
    for dictionary in ("pg_dataset_dict", "pg_prompt_version_dict"):
        assert query(f"SELECT dictHas('{dictionary}', 'x')").scalar() == 0
    for view in cdc_bootstrap.CDC_VIEWS:
        assert query(f"SELECT count() FROM {view}").scalar() == 0

    again = _bootstrap(store)
    assert again.created_tables == again.replaced_views == ()
    assert again.schema_status == "skipped"


def test_every_target_and_every_dictionary_column_is_declared_in_006():
    """A dictionary over a column its table lacks loads and answers nothing."""
    statements = cdc_bootstrap.target_statements()
    assert set(statements) == set(TARGETS)
    for statement in statements.values():
        assert "ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted)" in statement
        assert "allow_experimental_replacing_merge_with_cleanup = 1" in statement
    text = (cdc_bootstrap.DEFAULT_SCHEMA_DIR / cdc_bootstrap.CDC_SCHEMA_FILE).read_text()
    assert not re.search(r"\bpg_\w+_source\b", text)
    dictionaries = re.findall(
        r"CREATE DICTIONARY IF NOT EXISTS (\w+) \((.*?)\n\) .*?TABLE '(\w+)'", text, re.S
    )
    assert len(dictionaries) == 10
    for name, columns, table in dictionaries:
        for column in re.findall(r"(\w+) (?:String|Nullable)", columns):
            assert re.search(rf"\b{column} ", statements[table]), (name, column)


def test_live_nothing_in_006_reads_a_table_nobody_fills(store):
    assert _bootstrap(store).warnings == ()
    assert cdc_bootstrap.unfed_readers(store.client) == ()


# What the first version of 006 declared, for the names used below.
_EARLIER_006 = tuple(
    statement
    for view, source in (
        ("pg_model_hub_dataset", "pg_model_hub_dataset_source"),
        ("pg_model_hub_score", "pg_model_hub_score_source"),
        ("pg_model_hub_row", "pg_model_hub_row_source"),
        ("dataset_cells", "pg_model_hub_cell_source"),
    )
    for statement in (
        f"CREATE TABLE {source} (id String, name String DEFAULT '', _version Int64 "
        "DEFAULT 0) ENGINE = ReplacingMergeTree(_version) ORDER BY id",
        f"CREATE VIEW {view} AS SELECT * FROM {source}",
    )
) + (
    "CREATE DICTIONARY pg_dataset_dict (id String DEFAULT '', name String DEFAULT '') "
    "PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'pg_model_hub_dataset_source')) "
    "LIFETIME(MIN 30 MAX 60) LAYOUT(COMPLEX_KEY_HASHED())",
)


def test_live_a_store_that_ran_the_earlier_006_is_repaired(store):
    client = store.client
    for statement in _EARLIER_006:
        client.command(statement)
    # A view over rows somebody stored is not ours to drop.
    client.command("INSERT INTO pg_model_hub_row_source (id) VALUES ('kept')")
    # The file's old checksum is on record: applying it again would be refused.
    applier = SchemaApplier(store.schema)
    applier.apply(selected=("007_retention_and_roles.sql",))
    client.insert_rows(
        "fi_schema_migrations",
        [{"filename": cdc_bootstrap.CDC_SCHEMA_FILE, "checksum": "earlier"}],
    )
    assert set(cdc_bootstrap.unfed_readers(client)) == {
        "pg_dataset_dict",
        "dataset_cells",
    }

    result = _bootstrap(store)

    assert set(result.replaced_views) == {"pg_model_hub_dataset", "pg_model_hub_score"}
    assert result.warnings == ()
    assert result.state == "blocked"
    assert result.blocked == ("the mirror cannot write to pg_model_hub_row",)
    after = consistency.table_engines(client, TARGETS)
    assert after.pop("pg_model_hub_row") == "View"
    assert set(after.values()) == {"ReplacingMergeTree"}
    assert client.query("SELECT id FROM pg_model_hub_row").scalar() == "kept"

    # The dictionary now reads the table the mirror fills.
    client.insert_rows("pg_model_hub_dataset", [{"id": "d", "name": "now"}])
    client.command("SYSTEM RELOAD DICTIONARIES")
    assert client.query("SELECT dictGet('pg_dataset_dict', 'name', 'd')").scalar() == "now"


# -- live PostgreSQL and mirror ----------------------------------------------

_SCORE_COLUMNS = (
    "trace_id uuid, observation_span_id varchar(255), trace_session_id uuid, "
    "updated_at timestamptz NOT NULL DEFAULT now()"
)
_EXTRA_COLUMNS = {
    "model_hub_score": f"{_SCORE_COLUMNS}, tracer_project_id uuid, value jsonb",
    "tracer_eval_logger": f"{_SCORE_COLUMNS}, custom_eval_config_id uuid",
    "model_hub_dataset": "name text, column_order varchar[]",
}


@contextmanager
def _postgres(folder: Path) -> Iterator[str]:
    initdb, server = shutil.which("initdb"), shutil.which("postgres")
    if initdb is None or server is None:
        pytest.skip("no PostgreSQL server binaries on PATH")
    psycopg = pytest.importorskip("psycopg")
    data = folder / "pg"
    subprocess.run(
        [initdb, "-D", str(data), "-U", "mirror", "-A", "trust", "--no-sync"],
        check=True,
        capture_output=True,
    )
    port = _free_port()
    command = [server, "-D", str(data), "-p", str(port), "-k", str(folder)]
    for setting in ("wal_level=logical", "listen_addresses=127.0.0.1", "fsync=off"):
        command += ["-c", setting]
    dsn = f"host=127.0.0.1 port={port} user=mirror dbname=postgres"
    with _process(command, folder / "postgres.log"):
        _until(lambda: psycopg.connect(dsn).close() is None, "postgres")
        yield dsn


@contextmanager
def _mirror(
    folder: Path, dsn: str, target_url: str, status: str
) -> Iterator[subprocess.Popen]:
    options = {
        "pg-host": "127.0.0.1",
        "pg-port": dsn.split("port=")[1].split()[0],
        "pg-db": "postgres",
        "pg-user": "mirror",
        "pg-tls-mode": "disable",
        "slot": "futureagi_pg_mirror",
        "publication": "futureagi_publication",
        "tables": ",".join(MIRRORED_TABLES),
        "target-url": target_url,
        "compat-columns": "peerdb",
        "target-prefix": "pg_",
        "checkpoint": str(folder / "mirror.pgcd"),
        "metrics-bind": status,
    }
    command = [_binary(), "pg-mirror"]
    for name, value in options.items():
        command += [f"--{name}", value]
    command += ["--allow-private-endpoints", "--auto-create-publication"]
    client = PgMirrorHealthClient(f"http://{status}")
    with _process(command, folder / "mirror.log") as process:
        _until(lambda: client.check().status == "healthy", "the first copy")
        yield process


# dictionary -> (its PostgreSQL table, one of its attributes)
_DICTIONARIES = {
    "pg_dataset_dict": ("model_hub_dataset", "name"),
    "pg_column_dict": ("model_hub_column", "data_type"),
    "pg_prompt_version_dict": ("model_hub_promptversion", "template_version"),
    "pg_prompt_template_dict": ("model_hub_prompttemplate", "name"),
    "pg_prompt_label_dict": ("model_hub_promptlabel", "type"),
    "pg_simulate_scenario_dict": ("simulate_scenarios", "scenario_type"),
    "pg_simulate_agent_dict": ("simulate_agent_definition", "agent_name"),
    "pg_simulate_version_dict": ("simulate_agent_version", "version_name"),
    "pg_simulate_run_test_dict": ("simulate_run_test", "name"),
    "pg_simulate_test_execution_dict": ("simulate_test_execution", "status"),
}
# view -> (its PostgreSQL table, one of its columns)
_VIEWS = {
    "dataset_cells": ("model_hub_cell", "value"),
    "simulate_calls": ("simulate_call_execution", "status"),
}


def test_live_the_schema_files_alone_feed_every_dictionary_and_view():
    """An install that only applies the schema files, then starts the mirror."""
    psycopg = pytest.importorskip("psycopg")
    with _folder() as folder, _postgres(folder) as dsn, _trajectdb(folder) as store:
        SchemaApplier(store.schema).apply()
        assert consistency.table_engines(store.client, TARGETS) == _all_tables()
        columns = dict([*_DICTIONARIES.values(), *_VIEWS.values()])
        ids = {table: str(uuid.uuid4()) for table in columns}
        row_id = str(uuid.uuid4())
        gone = str(uuid.uuid4())
        with psycopg.connect(dsn, autocommit=True) as pg:
            for table in MIRRORED_TABLES:
                column = columns.get(table, "note")
                extra = ""
                if table == "model_hub_cell":
                    extra = ", dataset_id uuid, column_id uuid, row_id uuid"
                elif table in ("model_hub_column", "model_hub_row"):
                    extra = ", dataset_id uuid"
                pg.execute(
                    f"CREATE TABLE {table} (id uuid PRIMARY KEY, {column} text{extra}, "
                    "deleted boolean NOT NULL DEFAULT false, "
                    "created_at timestamptz NOT NULL DEFAULT now())"
                )
            pg.execute(
                "INSERT INTO model_hub_row (id, dataset_id) VALUES (%s, %s)",
                (row_id, ids["model_hub_dataset"]),
            )
            for table, column in columns.items():
                if table == "model_hub_cell":
                    pg.execute(
                        "INSERT INTO model_hub_cell "
                        "(id, dataset_id, column_id, row_id, value) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (
                            ids[table],
                            ids["model_hub_dataset"],
                            ids["model_hub_column"],
                            row_id,
                            f"copied {table}",
                        ),
                    )
                elif table == "model_hub_column":
                    pg.execute(
                        "INSERT INTO model_hub_column (id, dataset_id, data_type) "
                        "VALUES (%s, %s, %s)",
                        (ids[table], ids["model_hub_dataset"], f"copied {table}"),
                    )
                else:
                    pg.execute(
                        f"INSERT INTO {table} (id, {column}) VALUES (%s, %s)",
                        (ids[table], f"copied {table}"),
                    )
            pg.execute(
                "INSERT INTO model_hub_cell "
                "(id, dataset_id, column_id, row_id, value, deleted) "
                "VALUES (%s, %s, %s, %s, 'x', true)",
                (gone, ids["model_hub_dataset"], ids["model_hub_column"], row_id),
            )
            with _mirror(folder, dsn, store.url, f"127.0.0.1:{_free_port()}"):

                def read() -> dict[str, str]:
                    store.client.command("SYSTEM RELOAD DICTIONARIES")
                    return {
                        name: store.client.query(
                            f"SELECT dictGet('{name}', '{column}', {{id:String}})",
                            {"id": ids[table]},
                        ).scalar()
                        for name, (table, column) in _DICTIONARIES.items()
                    } | {
                        name: store.client.query(f"SELECT id, {column} FROM {name}").rows
                        for name, (table, column) in _VIEWS.items()
                    }

                def expected(prefix: str) -> dict[str, object]:
                    return {
                        name: f"{prefix} {table}"
                        for name, (table, _) in _DICTIONARIES.items()
                    } | {
                        name: [(ids[table], f"{prefix} {table}")]
                        for name, (table, _) in _VIEWS.items()
                    }

                assert read() == expected("copied")
                for table, column in columns.items():
                    pg.execute(
                        f"UPDATE {table} SET {column} = %s WHERE id = %s",
                        (f"changed {table}", ids[table]),
                    )
                _until(lambda: read() == expected("changed"), "the changes")


@pytest.fixture(scope="module")
def mirrored() -> Iterator[SimpleNamespace]:
    """PostgreSQL with rows, a bootstrapped store and a mirror copying them."""
    with _folder() as folder, _postgres(folder) as dsn, _trajectdb(folder) as store:
        import psycopg

        with psycopg.connect(dsn, autocommit=True) as pg:
            for table in MIRRORED_TABLES:
                extra = _EXTRA_COLUMNS.get(table)
                pg.execute(
                    f"CREATE TABLE {table} (id uuid PRIMARY KEY"
                    f"{', ' + extra if extra else ''})"
                )
            status = f"127.0.0.1:{_free_port()}"
            ids = SimpleNamespace(
                project=str(uuid.uuid4()),
                config=str(uuid.uuid4()),
                old=str(uuid.uuid4()),
                recent=str(uuid.uuid4()),
                changed=str(uuid.uuid4()),
                evaluated=str(uuid.uuid4()),
            )
            for trace, age in ((ids.old, 90), (ids.recent, 0), (ids.changed, 90)):
                pg.execute(
                    "INSERT INTO model_hub_score "
                    "(id, trace_id, tracer_project_id, updated_at) "
                    "VALUES (%s, %s, %s, now() - make_interval(days => %s))",
                    (uuid.uuid4(), trace, ids.project, age),
                )
            pg.execute(
                "INSERT INTO model_hub_dataset VALUES (%s, 'first', '{a,b}')",
                (uuid.uuid4(),),
            )
            mirror = PgMirrorHealthClient(f"http://{status}")
            before = _bootstrap(store, cursor=pg.cursor(), mirror=mirror)

            with _mirror(folder, dsn, store.url, status) as process:
                yield SimpleNamespace(
                    pg=pg,
                    client=store.client,
                    store=store,
                    mirror=mirror,
                    process=process,
                    before=before,
                    ids=ids,
                )


def _score(mirrored, trace: str) -> tuple | None:
    rows = mirrored.client.query(
        "SELECT _peerdb_version, toUnixTimestamp64Micro(_peerdb_synced_at), value "
        "FROM pg_model_hub_score WHERE trace_id = {trace:String}",
        {"trace": trace},
    ).rows
    return rows[0] if rows else None


def _change(mirrored, trace: str, value: int) -> None:
    """Update a score as ``queryset.update()`` does: ``updated_at`` stays."""
    mirrored.pg.execute(
        "UPDATE model_hub_score SET value = to_jsonb(%s::int) WHERE trace_id = %s",
        (value, trace),
    )
    _until(lambda: _score(mirrored, trace)[2] == str(value), "the change")


def test_live_bootstrap_waits_for_the_mirror_and_then_is_ready(mirrored):
    assert mirrored.before.state == "pending"
    assert "mirror_unreachable" in mirrored.before.pending

    after = _bootstrap(
        mirrored.store, cursor=mirrored.pg.cursor(), mirror=mirrored.mirror
    )
    assert (after.state, after.blocked, after.pending) == ("ready", (), ())

    health = check_cdc_health(
        client=mirrored.client, mirror=mirrored.mirror, include_usage=True
    )
    assert health.status == "healthy", health
    assert health.progress.snapshot_rows_total == 4
    assert health.progress.confirmed_flush_lsn > 0
    dataset = mirrored.client.query(
        "SELECT name, column_order FROM pg_model_hub_dataset"
    )
    assert dataset.rows == [("first", "{a,b}")]


def test_live_copied_rows_are_told_from_changes_by_their_version(mirrored):
    """The assumption behind the flood guard, on the real mirror."""
    copied = mirrored.client.query("SELECT _peerdb_version FROM pg_model_hub_dataset")
    assert copied.scalar() % 8 == 7
    for value in range(1, 6):
        _change(mirrored, mirrored.ids.changed, value)
        assert _score(mirrored, mirrored.ids.changed)[0] % 8 == 0


def test_live_a_late_change_is_dated_by_its_commit(mirrored):
    trace = str(uuid.uuid4())
    mirrored.process.send_signal(signal.SIGSTOP)
    try:
        mirrored.pg.execute(
            "INSERT INTO model_hub_score (id, trace_id, tracer_project_id) "
            "VALUES (%s, %s, %s)",
            (uuid.uuid4(), trace, uuid.uuid4()),
        )
        time.sleep(1.2)
    finally:
        resumed_us = time.time_ns() // 1_000
        mirrored.process.send_signal(signal.SIGCONT)
    _until(lambda: _score(mirrored, trace) is not None, "the late row")
    assert _score(mirrored, trace)[1] < resumed_us - 1_000_000


def test_live_a_hard_delete_leaves_nothing_to_read(mirrored):
    trace = str(uuid.uuid4())
    mirrored.pg.execute(
        "INSERT INTO model_hub_score (id, trace_id) VALUES (%s, %s)",
        (uuid.uuid4(), trace),
    )
    _until(lambda: _score(mirrored, trace) is not None, "the row")
    mirrored.pg.execute("DELETE FROM model_hub_score WHERE trace_id = %s", (trace,))
    _until(lambda: _score(mirrored, trace) is None, "the delete")


def test_live_the_old_capture_is_removed_and_writes_go_on(mirrored):
    pg = mirrored.pg
    pg.execute("CREATE TABLE fi_cdc_outbox (pk text)")
    pg.execute(
        "CREATE FUNCTION fi_cdc_capture_new() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN INSERT INTO fi_cdc_outbox VALUES ('x'); RETURN NULL; END $$"
    )
    for table in ("model_hub_row", "model_hub_cell"):
        pg.execute(
            f"CREATE TRIGGER fi_cdc_ins AFTER INSERT ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION fi_cdc_capture_new()"
        )
    removed = cdc_bootstrap.retire_outbox_capture(pg.cursor(), pg.transaction)
    assert removed == (
        "public.model_hub_cell.fi_cdc_ins",
        "public.model_hub_row.fi_cdc_ins",
    )
    pg.execute("INSERT INTO model_hub_row VALUES (%s)", (uuid.uuid4(),))
    assert cdc_bootstrap.retire_outbox_capture(pg.cursor(), pg.transaction) == ()


# -- continuous eval candidates on the mirrored tables -----------------------


@pytest.fixture
def candidates(mirrored, monkeypatch):
    """The module under test, reading the live store and mirror."""
    settings = pytest.importorskip("django.conf").settings
    if not settings.configured and not os.environ.get("DJANGO_SETTINGS_MODULE"):
        pytest.skip("Django is not set up")
    from tracer.selectors.eval_tasks import continuous_candidates, row_resolver

    monkeypatch.setattr(
        continuous_candidates,
        "mirrored_through",
        partial(mirrored_through, mirror=mirrored.mirror),
    )
    monkeypatch.setattr(
        row_resolver,
        "project_eval_config_ids",
        lambda _project, *, include_retired: (mirrored.ids.config,),
    )
    return continuous_candidates


def _filter(column: str, kind: str) -> dict:
    return {"column_id": column, "filter_config": {"col_type": kind}}


ANNOTATED = [_filter("has_annotation", "ANNOTATION")]
EVALUATED = [_filter("has_eval", "EVAL_METRIC")]


def _discover(module, mirrored, row_type, filters, *, floor=None, workflow=False):
    from tracer.services.trajectdb.query_service import TrajectDbQueryService

    now = datetime.now(UTC)
    budget = None
    if workflow:
        budget = module.ContinuousWorkflowReadBudget(
            row_type=row_type, deadline_seconds=60
        )
    return module.discover_continuous_candidates(
        TrajectDbQueryService(mirrored.client),
        project_id=mirrored.ids.project,
        row_type=row_type,
        filters=filters,
        floor=floor or now - timedelta(minutes=10),
        ceiling=now + timedelta(seconds=5),
        salt="task",
        sampling_rate=100,
        deadline_seconds=60,
        workflow_budget=budget,
    )


@pytest.fixture(scope="module")
def spans(mirrored) -> SimpleNamespace:
    """One root and one child per trace, all of which arrived long ago."""
    ids = mirrored.ids
    sessions = SimpleNamespace(raw=str(uuid.uuid4()), old=str(uuid.uuid4()))
    user = str(uuid.uuid4())
    long_ago = 1_700_000_000_000_000_000
    rows = [
        {
            "project_id": ids.project,
            "trace_id": trace,
            "span_id": f"{trace[:8]}-{part}",
            "parent_span_id": "" if part == "root" else f"{trace[:8]}-root",
            "name": part,
            "start_ns": long_ago,
            "end_ns": long_ago + 1,
            "trace_session_id": sessions.raw if trace == ids.changed else "",
            "end_user_id": user if trace == ids.recent else "",
            "_version": long_ago,
            "ingested_at_ns": long_ago,
            "is_deleted": 0,
        }
        for trace in (ids.old, ids.recent, ids.changed, ids.evaluated)
        for part in ("root", "child")
    ]
    mirrored.client.command(
        "CREATE TABLE IF NOT EXISTS trace_session_id_remap (old_id String, "
        "new_id String, version UInt64) ENGINE = ReplacingMergeTree(version) "
        "ORDER BY old_id"
    )
    # The real files: columns of spans, end users and remaps.
    SchemaApplier(mirrored.store.schema).apply(
        selected=("001_builtin_extensions.sql", "002_core_tables.sql")
    )
    mirrored.client.insert_rows("spans", rows)
    return SimpleNamespace(sessions=sessions, user=user, rows=rows)


def test_live_a_first_copy_does_not_make_history_a_candidate(
    candidates, mirrored, spans
):
    ids = mirrored.ids
    window_start = datetime.now(UTC) - timedelta(minutes=10)
    # Judged by its landing time alone, the old score is inside the window.
    assert _score(mirrored, ids.old)[1] > window_start.timestamp() * 1_000_000

    _change(mirrored, ids.changed, 50)
    found = _discover(candidates, mirrored, "traces", ANNOTATED)

    assert set(found.classifier_ids) == {ids.recent, ids.changed}


def test_live_evals_are_read_from_the_mirrored_table(candidates, mirrored, spans):
    ids = mirrored.ids
    mirrored.pg.execute(
        "INSERT INTO tracer_eval_logger (id, trace_id, custom_eval_config_id) "
        "VALUES (%s, %s, %s), (%s, %s, %s)",
        (uuid.uuid4(), ids.evaluated, ids.config)
        + (uuid.uuid4(), ids.old, uuid.uuid4()),  # another project's config
    )
    _until(
        lambda: (
            mirrored.client.query("SELECT count() FROM pg_tracer_eval_logger").scalar()
            == 2
        ),
        "the evals",
    )
    found = _discover(candidates, mirrored, "traces", EVALUATED)
    assert found.classifier_ids == (ids.evaluated,)


@pytest.mark.parametrize("workflow", [False, True])
def test_live_every_row_type_reads_its_own_identity(
    candidates, mirrored, spans, workflow
):
    ids = mirrored.ids
    _change(mirrored, ids.changed, 60 + workflow)
    discover = partial(_discover, candidates, mirrored, workflow=workflow)

    # The project's spans carry no ``id``: span_id is what the store always has.
    assert set(discover("spans", ANNOTATED).public_ids) == {
        row["span_id"]
        for row in spans.rows
        if row["trace_id"] in (ids.recent, ids.changed)
    }
    voice = discover("voiceCalls", ANNOTATED)
    assert set(voice.public_ids) == {f"{t[:8]}-root" for t in (ids.recent, ids.changed)}
    assert discover("sessions", ANNOTATED).classifier_ids == (spans.sessions.raw,)


def test_live_a_remapped_session_resolves_to_its_survivor(candidates, mirrored, spans):
    survivor = min(spans.sessions.old, spans.sessions.raw)
    new = str(uuid.uuid4())
    mirrored.client.insert_rows(
        "trace_session_id_remap",
        [
            {"old_id": old, "new_id": new, "version": time.time_ns()}
            for old in (spans.sessions.old, spans.sessions.raw)
        ],
    )
    try:
        found = _discover(candidates, mirrored, "sessions", [])
        assert found.classifier_ids == (survivor,)
        assert spans.sessions.raw in found.public_ids
    finally:
        mirrored.client.command("TRUNCATE TABLE trace_session_id_remap")


def test_live_a_new_end_user_makes_its_traces_candidates(candidates, mirrored, spans):
    from tracer.services.trajectdb.params import datetime_text

    mirrored.client.insert_rows(
        "curated_end_users",
        [
            {
                "project_id": mirrored.ids.project,
                "end_user_id": spans.user,
                "user_id": "someone",
                "first_seen": datetime_text(datetime.now(UTC)),
                "version": 0,  # neither hash nor metadata: only first_seen says when
            }
        ],
    )
    found = _discover(candidates, mirrored, "traces", [_filter("user_id", "TEXT")])
    assert found.classifier_ids == (mirrored.ids.recent,)


def test_live_a_span_that_just_arrived_is_a_candidate(candidates, mirrored, spans):
    """``_version`` is the row's ``updated_at``: a late retry has an old one."""
    late = {**spans.rows[0], "trace_id": str(uuid.uuid4()), "span_id": "late"}
    mirrored.client.insert_rows("spans", [{**late, "ingested_at_ns": time.time_ns()}])
    found = _discover(candidates, mirrored, "traces", [])
    assert late["trace_id"] in found.classifier_ids


def test_live_relation_pages_pass_a_bulk_change_of_one_commit(
    candidates, mirrored, spans
):
    """Every row of a transaction has one time, so the ids must turn the page."""
    ids = mirrored.ids
    count = candidates._RELATION_PAGE_SIZE + 5
    mirrored.pg.execute(
        "INSERT INTO model_hub_score (id, trace_id, tracer_project_id) "
        "SELECT gen_random_uuid(), %s, %s FROM generate_series(1, %s)",
        (ids.old, ids.project, count),
    )
    _until(
        lambda: (
            mirrored.client.query(
                "SELECT count() FROM pg_model_hub_score WHERE trace_id = {t:String}",
                {"t": ids.old},
            ).scalar()
            == count + 1
        ),
        "the bulk insert",
    )
    found = _discover(candidates, mirrored, "traces", ANNOTATED)
    assert ids.old in found.classifier_ids


def test_live_an_oversized_statement_is_told_from_other_refusals(candidates, mirrored):
    from tracer.services.trajectdb.errors import TrajectDbQueryError

    for sql, too_large in (
        (f"SELECT length('{'x' * (17 << 20)}')", True),
        ("SELECT no_such_function(1)", False),
    ):
        with pytest.raises(TrajectDbQueryError) as refused:
            mirrored.client.query(sql)
        assert candidates._is_statement_size_error(refused.value) is too_large


def test_a_late_mirror_shortens_the_window_or_refuses_it(candidates, monkeypatch):
    lagging = {"wal_lag_bytes": 1, "replication_lag_ms": 600_000}
    with _listener(lagging) as mirror:
        monkeypatch.setattr(
            candidates,
            "mirrored_through",
            partial(mirrored_through, mirror=mirror, now=NOW),
        )
        ceiling = candidates._mirrored_ceiling
        assert ceiling(NOW, NOW - timedelta(minutes=30)) == NOW - timedelta(minutes=10)
        for minimum in (None, NOW - timedelta(minutes=5)):
            with pytest.raises(candidates.ContinuousCandidateReadError):
                ceiling(NOW, minimum)
    # The listener is gone: nothing is proven.
    with pytest.raises(candidates.ContinuousCandidateReadError, match="unreachable"):
        ceiling(NOW, NOW - timedelta(minutes=30))
