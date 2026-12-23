"""Live ClickHouse 25.3 proofs for the read-only trajectory reference audit.

Retention is soft delete only, so nothing removes or mutates trajectory
items. These tests pin that the lifecycle module and ``trajectory_audit`` send
SELECT statements only, that no job or command that could delete items is
registered, and that the audit counts dangling and over-age references.

Each live test owns a private database with the spans table (002, 024) and 040
applied, or no 040 for the pre-040 case.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import re
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from conftest import (
    _ch_test_http_port,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import apply_schema
from tracer.services.clickhouse.v2 import trajectory_lifecycle as lifecycle
from tracer.services.trajectory_seen_contract import (
    BUDGET_LEDGER_KEY,
    BUDGET_WITNESS_KEY,
    EMPTY_BUDGET_LEDGER,
    EMPTY_BUDGET_WITNESS,
    EPOCH_KEY,
    GC_MARGIN,
    IN_FLIGHT_MARGIN,
    MAX_REUSE_AGE_CAP,
    SEEN_KEY_PREFIX,
    SEEN_V2_KEY_PREFIX,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA_FILES = [
    "002_spans_v2.sql",
    "024_spans_created_at_index.sql",
    "040_trajectory_items.sql",
]
PRE040_FILES = ["002_spans_v2.sql", "024_spans_created_at_index.sql"]
HOUR_US = 3_600_000_000
DAY_US = 24 * HOUR_US

LIFECYCLE_SOURCE = "futureagi/tracer/services/clickhouse/v2/trajectory_lifecycle.py"
# Source files that must never hold a statement that changes ClickHouse data.
READ_ONLY_SOURCES = (
    LIFECYCLE_SOURCE,
    "futureagi/tracer/management/commands/trajectory_audit.py",
    "futureagi/tracer/services/trajectory_seen_contract.py",
    "futureagi/tracer/management/commands/trajectory_seen_reset.py",
)
# Statement shapes that delete, rewrite or mutate ClickHouse data or schema.
MUTATION = re.compile(
    r"\bDELETE\s+FROM\b|\bALTER\s+TABLE\b|\bINSERT\s+INTO\b|\bTRUNCATE\b"
    r"|\bOPTIMIZE\s+TABLE\b|\bDROP\s+(?:TABLE|PARTITION|DATABASE|VIEW)\b"
    r"|\bAPPLY\s+DELETED\s+MASK\b|\blightweight_deletes_sync\b"
    r"|\bmutations_sync\b|\bUPDATE\s+\w+\s+SET\b|\bCREATE\s+TABLE\b",
    re.I,
)
# A string literal that is (part of) a SQL statement: an upper-case keyword
# followed by whitespace. Dict keys such as "table" do not match.
SQL_SHAPE = re.compile(
    r"\b(?:SELECT|FROM|INTO|TABLE|WHERE|DELETE|ALTER|INSERT|UPDATE|OPTIMIZE)\s"
)


def _assert_select_only(statements):
    writes = [s for s in statements if not s.lstrip().upper().startswith("SELECT")]
    assert not writes, writes


class Store:
    def __init__(self, client, database):
        self.client = client
        self.database = database
        # Statements the code under test sent; fixture inserts are not here.
        self.statements: list[str] = []

    def execute(self, sql, params=None):
        self.statements.append(sql)
        return self.client.execute(sql, params or {})

    def now_us(self) -> int:
        return int(
            self.client.execute("SELECT toUnixTimestamp64Micro(now64(6, 'UTC'))")[0][0]
        )

    def add_items(self, rows):
        """rows: (project, scope, hash, persisted_us[, content])."""
        if not rows:
            return
        values = [
            (p, s, h, (r[0] if r else f"content-{h}"), int(t))
            for p, s, h, t, *r in rows
        ]
        # optimize_on_insert=0 keeps several copies of one key in one insert
        # block; the default would collapse them before GC ever sees them.
        self.client.execute(
            "INSERT INTO trajectory_items "
            "(project_id, scope_id, item_hash, content, persisted_at) "
            "SELECT toUUID(r.1), r.2, r.3, r.4, "
            "fromUnixTimestamp64Micro(toInt64(r.5), 'UTC') "
            "FROM (SELECT arrayJoin(%(rows)s) AS r)",
            {"rows": values},
            settings={"optimize_on_insert": 0},
        )

    def add_spans(self, rows):
        """rows: dicts with project, created_us, scope, inputs, outputs, tools."""
        if not rows:
            return
        values = [
            (
                r["project"],
                r.get("id") or uuid.uuid4().hex,
                int(r["created_us"]),
                r.get("scope", ""),
                ",".join(r.get("inputs", ())),
                ",".join(r.get("outputs", ())),
                ",".join(r.get("tools", ())),
                r.get("encoding", "items_v1"),
                r.get("envelope", ""),
            )
            for r in rows
        ]
        self.client.execute(
            "INSERT INTO spans (project_id, id, trace_id, start_time, created_at, "
            "item_scope_id, input_item_hashes, output_item_hashes, tool_def_hashes, "
            "payload_encoding, payload_envelope) "
            "SELECT toUUID(r.1), r.2, r.2, "
            "fromUnixTimestamp64Micro(toInt64(r.3), 'UTC'), "
            "fromUnixTimestamp64Micro(toInt64(r.3), 'UTC'), r.4, "
            "arrayFilter(x -> x != '', splitByChar(',', r.5)), "
            "arrayFilter(x -> x != '', splitByChar(',', r.6)), "
            "arrayFilter(x -> x != '', splitByChar(',', r.7)), r.8, r.9 "
            "FROM (SELECT arrayJoin(%(rows)s) AS r)",
            {"rows": values},
        )

    def items(self, project_id=None) -> set[tuple[str, str, str, int]]:
        where = "WHERE project_id = toUUID(%(p)s)" if project_id else ""
        return {
            (str(p), str(s), str(h).rstrip("\x00"), int(t))
            for p, s, h, t in self.client.execute(
                "SELECT toString(project_id), scope_id, toString(item_hash), "
                f"toUnixTimestamp64Micro(persisted_at) FROM trajectory_items {where}",
                {"p": project_id} if project_id else {},
            )
        }


def _h() -> str:
    return uuid.uuid4().hex


def _apply_schema_files(database: str, files: list[str]) -> None:
    """Apply only ``files`` of the v2 schema to one owned test database.

    The shared conftest helper applies every file; this runs the same sidecar
    proof (_open_ch_test_http_client) before any DDL, then a partial apply."""
    _open_ch_test_http_client(database=database).close()
    rc = apply_schema.main(
        [
            "--schema-dir",
            str(REPO_ROOT / "futureagi/tracer/services/clickhouse/v2/schema"),
            "--ch-host",
            os.environ.get("CH25_HOST", "127.0.0.1"),
            "--ch-http-port",
            str(_ch_test_http_port().port),
            "--ch-user",
            os.environ.get("CH25_USER") or os.environ.get("CH_USERNAME") or "default",
            "--ch-password",
            os.environ.get("CH25_PASSWORD") or os.environ.get("CH_PASSWORD") or "",
            "--ch-database",
            database,
            # Test databases carry the full schema, gated files included.
            apply_schema.ALLOW_GATED_FLAG,
            "--files",
            *files,
        ]
    )
    assert rc == 0, f"v2 schema apply of {files} failed with rc={rc}"


@contextmanager
def _store(files=SCHEMA_FILES):
    with _ch_test_owned_database("test_traj_lc_") as database:
        _apply_schema_files(database, files)
        with _ch_test_native_client(database=database) as client:
            yield Store(client, database)


@pytest.fixture
def store():
    with _store() as value:
        yield value


def _audit(store, **kwargs):
    return lifecycle.run_audit(execute=store.execute, **kwargs)


# ---------------------------------------------------------------------------
# Soft delete only: nothing here can remove or mutate ClickHouse data
# ---------------------------------------------------------------------------


def _load_update_safety():
    spec = importlib.util.spec_from_file_location(
        "check_update_safety_for_trajectory_tests",
        REPO_ROOT / "scripts/check_update_safety.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("relative", READ_ONLY_SOURCES)
def test_read_only_sources_hold_no_mutation_statement(relative):
    """No delete, mask, mutation or schema statement, even in a docstring.

    The update-safety gate's own scan (scripts/check_update_safety.py) finds
    nothing in these files, so they need no ClickHouse change review.
    """
    content = (REPO_ROOT / relative).read_bytes()
    assert not MUTATION.findall(content.decode("utf-8"))
    assert _load_update_safety().schema_statements(content) == []


def test_every_sql_literal_in_the_lifecycle_module_is_a_select():
    tree = ast.parse((REPO_ROOT / LIFECYCLE_SOURCE).read_text())
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        )
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    sql = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and SQL_SHAPE.search(node.value)
    ]
    assert sql, "the scan found no SQL literal at all"
    _assert_select_only(sql)


def test_no_item_deletion_is_scheduled_registered_or_configurable():
    from django.conf import settings
    from django.core.management import get_commands

    import tracer.tasks  # noqa: F401  registers the drop-in activities
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tfc.temporal.schedules import ALL_SCHEDULES

    def deletes_items(name):
        return name == "tracer.trajectory_items_gc" or name.startswith(
            "tracer.trajectory_erasure"
        )

    assert not [
        s.schedule_id
        for s in ALL_SCHEDULES
        if s.schedule_id == "trajectory-items-gc" or deletes_items(s.activity_name)
    ]
    assert not [name for name in _ACTIVITY_REGISTRY if deletes_items(name)]
    assert "trajectory_erase" not in get_commands()
    assert "trajectory_audit" in get_commands()
    assert not [
        name
        for name in dir(settings)
        if name.startswith(("FI_TRAJECTORY_GC_", "FI_TRAJECTORY_ERASURE_"))
    ]
    assert not hasattr(lifecycle, "trajectory_items_gc")
    assert not hasattr(lifecycle, "request_trajectory_erasure")


def test_trajectory_audit_opens_no_redis_connection(monkeypatch):
    import redis

    from tracer.services import trajectory_seen_contract

    def refuse(*args, **kwargs):
        raise AssertionError("trajectory_audit opened a Redis connection")

    monkeypatch.setattr(redis.Redis, "from_url", refuse)
    monkeypatch.setattr(redis, "from_url", refuse)
    monkeypatch.setattr(trajectory_seen_contract, "open_seen_redis", refuse)
    statements: list[str] = []

    def execute(sql, params=None):
        statements.append(sql)
        if "count() FROM system.tables" in sql:
            return [(0,)]  # no 040: the audit stops at the store check
        raise AssertionError(f"unexpected statement: {sql}")

    monkeypatch.setattr(lifecycle, "open_executor", lambda: (execute, lambda: None))
    out = io.StringIO()
    call_command("trajectory_audit", stdout=out)
    assert json.loads(out.getvalue()) == {"status": "absent"}
    _assert_select_only(statements)


def test_open_seen_redis_uses_the_collector_database():
    from tracer.services.trajectory_seen_contract import open_seen_redis

    with override_settings(REDIS_URL="redis://localhost:16379/5"):
        client = open_seen_redis()
    try:
        assert client.connection_pool.connection_kwargs["db"] == 0
    finally:
        client.close()


def test_open_separate_seen_redis_is_none_unless_its_url_is_set():
    from tracer.services.trajectory_seen_contract import open_separate_seen_redis

    with override_settings(FI_TRAJECTORY_SEEN_REDIS_URL=""):
        assert open_separate_seen_redis() is None
    with override_settings(
        REDIS_URL="redis://localhost:16379/5",
        FI_TRAJECTORY_SEEN_REDIS_URL="redis://seen-redis:6380/3",
    ):
        client = open_separate_seen_redis()
    try:
        kwargs = client.connection_pool.connection_kwargs
        where = (kwargs["host"], kwargs["port"], kwargs["db"])
        assert where == ("seen-redis", 6380, 3)
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Reference audit on a live store
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_audit_counts_reuse_older_than_the_bound(store):
    now = store.now_us()
    pid, scope, key = str(uuid.uuid4()), "session-1", _h()
    # Reused 4 days after its copy was persisted: past the 72 h bound.
    store.add_items([(pid, scope, key, now - 4 * DAY_US - 2 * HOUR_US)])
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 2 * HOUR_US,
                "scope": scope,
                "inputs": [key],
            }
        ]
    )
    before = store.items()
    report = _audit(store)
    assert report["status"] == "violations"
    assert report["stale"] == 1 and report["missing"] == 0
    assert store.items() == before
    _assert_select_only(store.statements)


@pytest.mark.integration
def test_audit_counts_missing_referenced_item(store):
    now = store.now_us()
    pid = str(uuid.uuid4())
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 3 * HOUR_US,
                "scope": "sess",
                "tools": ["p:" + _h()],
            }
        ]
    )
    report = _audit(store)
    assert report["status"] == "violations"
    assert report["missing"] == 1
    _assert_select_only(store.statements)


@pytest.mark.integration
def test_audit_follows_envelope_shape_references(store):
    now = store.now_us()
    pid = str(uuid.uuid4())
    shape = _h()
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 3 * HOUR_US,
                "scope": "sess",
                "envelope": json.dumps({"in": {"sh": shape}}),
            }
        ]
    )
    assert _audit(store)["missing"] == 1
    store.add_items([(pid, "sess", shape, now - 4 * HOUR_US)])
    assert _audit(store)["status"] == "ok"
    _assert_select_only(store.statements)


@pytest.mark.integration
def test_audit_leaves_every_item_in_place(store):
    """Items no span references, however old, stay: nothing deletes them."""
    now = store.now_us()
    orphan, pid, key = str(uuid.uuid4()), str(uuid.uuid4()), _h()
    store.add_items(
        [
            (orphan, "s", _h(), now - 400 * DAY_US),
            (pid, "sess", key, now - 6 * HOUR_US),
        ]
    )
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 5 * HOUR_US,
                "scope": "sess",
                "inputs": [key],
            }
        ]
    )
    before = store.items()
    assert _audit(store)["status"] == "ok"
    assert _audit(store, since_us=0)["status"] == "ok"
    assert store.items() == before
    assert len(store.items(orphan)) == 1
    _assert_select_only(store.statements)


@pytest.mark.integration
def test_trajectory_audit_reports_zero_on_clean_fixture(store, monkeypatch):
    now = store.now_us()
    pid, key, tool = str(uuid.uuid4()), _h(), _h()
    store.add_items(
        [
            (pid, "sess", key, now - 6 * HOUR_US),
            (pid, "__project__", tool, now - DAY_US),
        ]
    )
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 5 * HOUR_US,
                "scope": "sess",
                "inputs": [key],
                "tools": ["p:" + tool],
            }
        ]
    )
    monkeypatch.setattr(
        lifecycle, "open_executor", lambda: (store.execute, lambda: None)
    )
    out = io.StringIO()
    call_command("trajectory_audit", stdout=out)
    report = json.loads(out.getvalue())
    assert report["status"] == "ok"
    assert report["spans_sampled"] == 1
    assert report["references"] == 2
    assert report["violations"] == 0
    _assert_select_only(store.statements)


@pytest.mark.integration
def test_trajectory_audit_exits_nonzero_on_violation(store, monkeypatch):
    now = store.now_us()
    store.add_spans(
        [
            {
                "project": str(uuid.uuid4()),
                "created_us": now - 5 * HOUR_US,
                "scope": "sess",
                "inputs": [_h()],
            }
        ]
    )
    monkeypatch.setattr(
        lifecycle, "open_executor", lambda: (store.execute, lambda: None)
    )
    with pytest.raises(CommandError):
        call_command(
            "trajectory_audit", "--since", "2000-01-01T00:00:00", stdout=io.StringIO()
        )
    _assert_select_only(store.statements)


@pytest.mark.integration
def test_audit_absent_without_trajectory_items():
    with _store(PRE040_FILES) as pre040:
        assert _audit(pre040) == {"status": "absent"}
        _assert_select_only(pre040.statements)


# Defined by .ci/clickhouse-test-config.xml: one shard, one replica (this server).
CI_CLUSTER = "traj_ci_single_replica"


def _cluster_hosts(client, cluster: str) -> int:
    rows = client.execute(
        "SELECT count() FROM system.clusters WHERE cluster = %(c)s AND is_local",
        {"c": cluster},
    )
    return int(rows[0][0]) if rows else 0


def _create_replicated_tables(client, database: str) -> None:
    path = f"/clickhouse/tables/{{shard}}/{database}"
    client.execute(
        "CREATE TABLE spans (project_id UUID, id String, trace_id String, "
        "start_time DateTime64(6, 'UTC'), "
        "created_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'), "
        "item_scope_id String DEFAULT '', "
        "input_item_hashes Array(String) DEFAULT [], "
        "output_item_hashes Array(String) DEFAULT [], "
        "tool_def_hashes Array(String) DEFAULT [], "
        "payload_encoding LowCardinality(String) DEFAULT 'inline', "
        "payload_envelope String DEFAULT '', is_deleted UInt8 DEFAULT 0, "
        "_version UInt64 DEFAULT 1) "
        f"ENGINE = ReplicatedReplacingMergeTree('{path}/spans', '{{replica}}', "
        "_version, is_deleted) ORDER BY (project_id, id)"
    )
    client.execute(
        "CREATE TABLE trajectory_items (project_id UUID, scope_id String, "
        "item_hash FixedString(32), item_type LowCardinality(String) DEFAULT 'raw', "
        "role LowCardinality(String) DEFAULT '', content String, "
        "persisted_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')) "
        f"ENGINE = ReplicatedReplacingMergeTree('{path}/trajectory_items', "
        "'{replica}', persisted_at) "
        "PARTITION BY cityHash64(project_id) % 32 "
        "ORDER BY (project_id, scope_id, item_hash)"
    )


@pytest.mark.integration
def test_audit_on_replicated_schema():
    """Replicated tables (Keeper path private to this database).

    The CI ClickHouse defines CI_CLUSTER, and this test fails without it, so
    the audit's replicated path (every read through clusterAllReplicas) always
    runs.
    """
    with _ch_test_owned_database("test_traj_lc_repl_") as database:
        with _ch_test_native_client(database=database) as client:
            assert _cluster_hosts(client, CI_CLUSTER) == 1, (
                f"{CI_CLUSTER} is missing from system.clusters; it comes from "
                ".ci/clickhouse-test-config.xml"
            )
            _create_replicated_tables(client, database)
            store = Store(client, database)
            now = store.now_us()
            old = str(uuid.uuid4())
            store.add_items([(old, "s", _h(), now - 9 * DAY_US)])
            # live: a recent span and its item, so the audit's span sample and
            # item lookup both run on the replicated path.
            live, live_key = str(uuid.uuid4()), _h()
            store.add_items([(live, "sess", live_key, now - 2 * HOUR_US)])
            store.add_spans(
                [
                    {
                        "project": live,
                        "created_us": now - HOUR_US,
                        "scope": "sess",
                        "inputs": [live_key],
                    },
                ]
            )
            before = store.items()
            with override_settings(FI_TRAJECTORY_CH_CLUSTER=CI_CLUSTER):
                topology = lifecycle.resolve_topology(store.execute)
                report = _audit(store)
            assert topology == lifecycle.Topology(
                replicated=True, cluster=CI_CLUSTER, hosts=1, database=database
            )
            assert report["status"] == "ok", report
            assert report["references"] == 1, report
            assert report["violations"] == 0
            audit_reads = [
                sql
                for sql in store.statements
                if "payload_encoding = 'items_v1'" in sql or "max(persisted_at)" in sql
            ]
            assert audit_reads
            assert all("clusterAllReplicas" in sql for sql in audit_reads)
            assert any("max(persisted_at)" in sql for sql in audit_reads)
            assert store.items() == before
            _assert_select_only(store.statements)


def _replicated_fake(*, replicas=2, clusters=None, statements=None):
    """A fake ClickHouse that reports replicated spans/trajectory_items."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TRAJECTORY_SPAN_COLUMNS,
    )

    clusters = clusters or [("prod", 1, 2, ["a:9000", "b:9000"])]
    log = statements if statements is not None else []

    def execute(sql, params=None):
        log.append(sql)
        if "engine = 'Distributed'" in sql:
            return []
        if "FROM system.tables" in sql and "count()" in sql:
            return [(1,)]
        if "FROM system.columns" in sql:
            return [(name,) for name in TRAJECTORY_SPAN_COLUMNS]
        if "name, engine FROM system.tables" in sql:
            return [
                ("spans", "ReplicatedReplacingMergeTree"),
                ("trajectory_items", "ReplicatedReplacingMergeTree"),
            ]
        if "max(total_replicas)" in sql:
            return [(replicas,)]
        if "FROM system.clusters" in sql:
            return list(clusters)
        if sql == "SELECT currentDatabase()":
            return [("db",)]
        raise AssertionError(f"unexpected statement: {sql}")

    return execute


def test_configured_cluster_must_cover_every_replica():
    execute = _replicated_fake(replicas=3)
    with override_settings(FI_TRAJECTORY_CH_CLUSTER="prod"):
        topology = lifecycle.resolve_topology(execute)
    assert topology.refusal == "cluster_replica_mismatch"


def test_cluster_discovery_refuses_clusters_over_different_hosts():
    execute = _replicated_fake(
        clusters=[
            ("alpha", 1, 2, ["a:9000", "c:9000"]),
            ("prod", 1, 2, ["a:9000", "b:9000"]),
        ]
    )
    with override_settings(FI_TRAJECTORY_CH_CLUSTER=""):
        assert lifecycle.resolve_topology(execute).refusal == "cluster_ambiguous"
    same_hosts = _replicated_fake(
        clusters=[
            ("alpha", 1, 2, ["a:9000", "b:9000"]),
            ("prod", 1, 2, ["a:9000", "b:9000"]),
        ]
    )
    with override_settings(FI_TRAJECTORY_CH_CLUSTER=""):
        assert lifecycle.resolve_topology(same_hosts).cluster == "alpha"


def test_audit_reads_every_replica():
    """A violating span on another replica is reported.

    The connected replica has not fetched the span yet (its local read finds
    nothing); only the all-replica read sees it, and its item is missing.
    """
    now = 1_900_000_000_000_000
    pid, key = str(uuid.uuid4()), _h()
    statements: list[str] = []
    base = _replicated_fake(statements=statements)

    def execute(sql, params=None):
        params = params or {}
        if "now64(6, 'UTC')" in sql:
            statements.append(sql)
            return [(now,)]
        if "payload_encoding = 'items_v1'" in sql and "LIMIT %(limit)s" in sql:
            statements.append(sql)
            if "clusterAllReplicas" in sql and params.get("bucket") == 0:
                return [(pid, "sess", now - 2 * HOUR_US, [key])]
            return []
        if "max(persisted_at)" in sql:
            statements.append(sql)
            return []
        return base(sql, params)

    with override_settings(FI_TRAJECTORY_CH_CLUSTER="prod"):
        audit = lifecycle.run_audit(execute=execute)
    assert audit["status"] == "violations" and audit["missing"] == 1
    _assert_select_only(statements)


@pytest.mark.parametrize(
    "reason",
    ["cluster_unknown", "distributed_table"],
)
def test_trajectory_audit_exits_nonzero_when_refused(monkeypatch, reason):
    monkeypatch.setattr(
        "tracer.management.commands.trajectory_audit.run_audit",
        lambda since_us=None: {"status": "refused", "reason": reason},
    )
    with pytest.raises(CommandError, match="refused"):
        call_command("trajectory_audit", stdout=io.StringIO())


def test_audit_refuses_a_distributed_facade():
    statements: list[str] = []

    def execute(sql, params=None):
        statements.append(sql)
        if "engine = 'Distributed'" in sql:
            return [("spans_all", "Distributed('c', 'db', 'spans', rand())")]
        raise AssertionError(sql)

    assert lifecycle.resolve_topology(execute).refusal == "distributed_table"
    _assert_select_only(statements)


def test_reuse_cap_matches_collector_constant():
    """The audit's over-age bound rests on the collector's reuse cap.

    When the bounded seen store (seen store v2, SeenMaxReuseAge in
    fi-collector/pkg/trajectory) is present, its cap must equal the Python
    constant, and it must use the same epoch key and the key prefixes the
    seen-store reset removes. The collector config cap (MaxReuseAgeCap) must
    equal the constant whenever it exists.
    """
    assert GC_MARGIN == MAX_REUSE_AGE_CAP + IN_FLIGHT_MARGIN == timedelta(hours=72)
    package = REPO_ROOT / "fi-collector/pkg/trajectory"
    source = "\n".join(
        p.read_text()
        for p in sorted(package.glob("*.go"))
        if not p.name.endswith("_test.go")
    )

    def hours(name):
        found = re.search(rf"\b{name}\s*=\s*(\d+)\s*\*\s*time\.Hour", source)
        return timedelta(hours=int(found.group(1))) if found else None

    config_cap = hours("MaxReuseAgeCap")
    if config_cap is not None:
        assert config_cap == MAX_REUSE_AGE_CAP
    seen_cap = hours("SeenMaxReuseAge")
    if seen_cap is not None:
        assert seen_cap == MAX_REUSE_AGE_CAP
        assert f'"{EPOCH_KEY}"' in source
        for name, prefix in (
            ("seenKeyPrefix", SEEN_V2_KEY_PREFIX),
            ("seenLegacyPrefix", SEEN_KEY_PREFIX),
        ):
            assert re.search(rf'\b{name}\s*=\s*"{re.escape(prefix)}"', source), name
    if re.search(r"\bseenBudgetKey\s*=", source):
        # The reset bootstraps the same ledger records, with the same empty
        # values, as the collector's MSETNX.
        for name, key in (
            ("seenBudgetKey", BUDGET_LEDGER_KEY),
            ("seenBudgetWitness", BUDGET_WITNESS_KEY),
        ):
            assert re.search(rf'\b{name}\s*=\s*"{re.escape(key)}"', source), name
        bootstrap = (
            "MSetNX(rctx, SeenEpochKey, candidate, seenBudgetKey, "
            f'"{EMPTY_BUDGET_LEDGER}", seenBudgetWitness, "{EMPTY_BUDGET_WITNESS}")'
        )
        assert bootstrap in source
