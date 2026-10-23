"""ch25_cluster_health against a real ClickHouse (the pinned single node).

The server's one-node ``default`` cluster runs every collection statement
through the same clusterAllReplicas / Distributed machinery a 3x2 uses; a 3x2
itself is the hosted acceptance job. Faults are injected only into tables of
this test's own throwaway database (two replicas of one Keeper table on one
server, stopped fetches, stopped merges, held Distributed sends). Tables are
a few rows each: the shared server has a small memory ceiling. Skips only when
the test ClickHouse is unreachable (see conftest).
"""

from __future__ import annotations

import os
import time
import uuid
from types import SimpleNamespace

import pytest

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from tracer.services.clickhouse.v2 import cluster_health as health

pytestmark = pytest.mark.integration

PREFIX = os.environ.get("FI_CH_TEST_DATABASE_PREFIX", "test_cluster_health_")
# Every database-scoped condition. The others (DDL queue, disks, insert
# counters, version/timezone) are server-wide on a shared test server.
SCOPED = (
    "topology",
    "node_unreachable",
    "version_skew",
    "timezone_skew",
    "keeper_session",
    "replica_inactive",
    "replica_readonly",
    "replication_queue",
    "replication_queue_age",
    "replica_delay",
    "lost_parts",
    "parts_per_partition",
    "distribution_queue",
    "shard_skew",
)


def _topology(database):
    # The pinned server's ``default`` cluster: one shard, one replica.
    return SimpleNamespace(
        database=database,
        cluster="default",
        shards=1,
        replicas=1,
        identity="test",
        keeper_prefix="/tests/health",
        on_cluster="ON CLUSTER 'default'",
    )


def _keeper_table(database, name, replica, path):
    return (
        f"CREATE TABLE {database}.{name} (id UInt64, project_id UUID, trace_id String) "
        f"ENGINE = ReplicatedMergeTree('/test_urgent_cluster_beyond/{database}/{path}', "
        f"'{replica}') ORDER BY id"
    )


def _mine(report, *tables):
    return [
        f for f in report.findings if any(f.subject.endswith(f" {t}") for t in tables)
    ]


def test_every_statement_runs_and_a_quiet_database_is_healthy():
    with _ch_test_owned_database(PREFIX + "quiet_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            client.command(_keeper_table(database, "t_local", "r1", "t_local"))
            client.command(
                f"CREATE TABLE {database}.t AS {database}.t_local "
                f"ENGINE = Distributed('default', '{database}', 't_local', "
                "cityHash64(project_id, trace_id))"
            )
            client.insert(
                f"{database}.t_local",
                [[n, uuid.uuid4(), f"trace-{n}"] for n in range(5)],
                column_names=["id", "project_id", "trace_id"],
            )
            client.command(f"SYSTEM SYNC REPLICA {database}.t_local")
            slept = []
            snapshot = health.collect(
                client,
                _topology(database),
                steps=[],  # verify + ledger read on the real server
                sample_seconds=0.2,
                sleep=lambda s: (slept.append(s), time.sleep(s)),
            )
            report = health.evaluate(snapshot)
        finally:
            client.close()
    # Not vacuous: every collection statement ran on 25.3 without an error,
    # and the rows describe this database's real objects.
    assert snapshot["errors"] == {}, snapshot["errors"]
    assert slept == [0.2]
    assert [(n["shard"], n["replica"], n["reachable"]) for n in report.nodes] == [
        (1, 1, True)
    ]
    assert report.nodes[0]["version"] == "25.3.14.14"
    (table,) = [t for t in report.tables if t["table"] == "t_local"]
    assert (table["rows"], table["shard"], table["active_parts"]) == (5, 1, 1)
    assert [r[1] for r in snapshot["replicas"]] == ["t_local"]
    assert snapshot["routing"] == [
        [
            "t",
            f"Distributed('default', '{database}', 't_local', "
            "cityHash64(project_id, trace_id))",
        ]
    ]
    assert report.skew[0]["rows_per_shard"] == {"1": 5}
    for condition in SCOPED:
        assert report.conditions[condition] == "ok", (condition, report.findings)
    # The receipt ledger does not exist in a plain database: a finding, not a pass.
    assert report.conditions["schema_drift"] == "critical"
    assert "receipt ledger unreadable" in " ".join(
        f.detail for f in report.findings if f.condition == "schema_drift"
    )
    assert all(state != "not_checked" for state in report.conditions.values())


def test_a_real_replication_backlog_is_detected_and_clears():
    """Two replicas of one Keeper table on one server; the second stops fetching."""
    tight = health.Thresholds(
        replication_queue_warn=1, replica_delay_warn_s=1, queue_age_warn_s=1
    )
    with _ch_test_owned_database(PREFIX + "lag_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            client.command(_keeper_table(database, "a", "r1", "shared"))
            client.command(_keeper_table(database, "b", "r2", "shared"))
            client.command(f"SYSTEM STOP FETCHES {database}.b")
            for n in range(3):
                client.insert(
                    f"{database}.a",
                    [[n, uuid.uuid4(), "t"]],
                    column_names=["id", "project_id", "trace_id"],
                )
            injected = time.monotonic()
            time.sleep(2)  # let absolute_delay and the queue age pass 1 s
            lagging = health.check_health(client, _topology(database), thresholds=tight)
            detected = round(time.monotonic() - injected, 3)
            client.command(f"SYSTEM START FETCHES {database}.b")
            client.command(f"SYSTEM SYNC REPLICA {database}.b")
            healed = health.check_health(client, _topology(database), thresholds=tight)
        finally:
            client.close()
    found = {(f.condition, f.subject.split(") ")[-1]) for f in _mine(lagging, "b")}
    assert ("replication_queue", "b") in found, lagging.findings
    assert ("replica_delay", "b") in found, lagging.findings
    assert ("replication_queue_age", "b") in found, lagging.findings
    # Two replicas of one table on one node exceed the declared single
    # replica: both are reported as extra Keeper registrations (a warning);
    # nothing else blames the healthy replica, and nothing else remains after.
    stale = {("replica_inactive", "warning")}
    assert {(f.condition, f.severity) for f in _mine(lagging, "a")} == stale
    assert {(f.condition, f.severity) for f in _mine(healed, "a", "b")} == stale
    print(f"replication backlog detected {detected} s after injection")


def test_parts_per_partition_and_rejected_inserts_on_a_real_table():
    """Stopped merges grow one partition; a table-level part limit rejects an
    INSERT inside the sampling window: both are reported from system tables."""
    tight = health.Thresholds(parts_warn_ratio=0.003, parts_critical_ratio=1.0)
    with _ch_test_owned_database(PREFIX + "parts_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            client.command(
                f"CREATE TABLE {database}.p (id UInt64) ENGINE = MergeTree ORDER BY id "
                "SETTINGS parts_to_delay_insert = 3, parts_to_throw_insert = 4"
            )
            client.command(f"SYSTEM STOP MERGES {database}.p")
            for n in range(4):
                client.insert(f"{database}.p", [[n]], column_names=["id"])
            rejected = []

            def reject_inside_the_window(_seconds):
                try:
                    client.insert(f"{database}.p", [[99]], column_names=["id"])
                except Exception as exc:  # Too many parts
                    rejected.append(str(exc))

            report = health.check_health(
                client,
                _topology(database),
                thresholds=tight,
                sample_seconds=1,
                sleep=reject_inside_the_window,
            )
            client.command(f"SYSTEM START MERGES {database}.p")
        finally:
            client.close()
    assert rejected and "too many parts" in rejected[0].lower(), rejected
    (table,) = [t for t in report.tables if t["table"] == "p"]
    assert (table["active_parts"], table["max_parts_per_partition"]) == (4, 4)
    parts = [f for f in report.findings if f.condition == "parts_per_partition"]
    assert [f.subject.split(") ")[-1] for f in parts] == ["p"]
    assert parts[0].severity == "warning"  # 4 of the server's 1000
    inserts = [f for f in report.findings if f.condition == "inserts_delayed"]
    assert any(
        f.severity == "critical" and "RejectedInserts" in f.detail for f in inserts
    ), report.findings


def test_a_held_distributed_file_and_skew_diagnosis_on_a_real_table():
    with _ch_test_owned_database(PREFIX + "dist_") as database:
        client = _open_ch_test_http_client(database=database)
        topology = _topology(database)
        hot, other = uuid.uuid4(), uuid.uuid4()
        try:
            client.command(
                f"CREATE TABLE {database}.d_local (project_id UUID, trace_id String, "
                "n UInt64) ENGINE = MergeTree ORDER BY (project_id, trace_id)"
            )
            client.command(
                f"CREATE TABLE {database}.d AS {database}.d_local ENGINE = "
                f"Distributed('default', '{database}', 'd_local', "
                "cityHash64(project_id, trace_id))"
            )
            rows = [[hot, "hot-trace", n] for n in range(6)]
            rows += [[hot, f"t{n}", n] for n in range(3)] + [[other, "x", 0]]
            client.insert(
                f"{database}.d_local",
                rows,
                column_names=["project_id", "trace_id", "n"],
            )
            diagnosis = health.diagnose_skew(client, topology, "d", top=3)
            client.command(f"SYSTEM STOP DISTRIBUTED SENDS {database}.d")
            client.command(
                f"INSERT INTO {database}.d (project_id, trace_id, n) "
                f"VALUES ('{other}', 'y', 1)",
                settings={
                    "prefer_localhost_replica": 0,
                    "distributed_foreground_insert": 0,
                },
            )
            held = health.check_health(client, topology)
            client.command(f"TRUNCATE TABLE {database}.d")  # discards the file
            cleared = health.check_health(client, topology)
        finally:
            client.close()
    # Real GROUP BY over the Distributed table: per shard, top keys, split
    # keys and the per-tenant spread (UUID IN tuple) all ran on 25.3.
    assert diagnosis.rows_per_shard == {1: 10}
    assert diagnosis.key_columns == ["project_id", "trace_id"]
    assert diagnosis.top_keys[0] == {
        "key": {"project_id": str(hot), "trace_id": "hot-trace"},
        "rows": 6,
        "shard": 1,
        "shards": 1,
    }
    assert diagnosis.split_keys == 0
    assert diagnosis.verdict == "balanced"  # one shard cannot be skewed
    assert diagnosis.tenant_spread[0] == {
        "key": {"project_id": str(hot)},
        "rows_per_shard": {1: 9},
    }
    queued = [f for f in held.findings if f.condition == "distribution_queue"]
    assert [f.subject.split(") ")[-1] for f in queued] == ["d"], held.findings
    assert held.conditions["distribution_queue"] in ("warning", "critical")
    assert not [f for f in cleared.findings if f.condition == "distribution_queue"]


def test_single_tenant_routing_balance_of_the_shipped_keys():
    """One project, 1,000,000 identities, the qualified 3 shards: the shipped
    identity routing keys spread one tenant evenly (max/mean <= 1.10, the
    shard_skew warning line); a tenant-only key puts it on one shard.

    The shard is ``key % 3``: Distributed routes by the remainder of the
    sharding expression over the total shard weight (equal weights here). The
    server's own cityHash64 runs over the schema's real column types; no rows
    are stored. All spans of a trace share the key, so span rows split like
    their traces.
    """
    from tracer.services.clickhouse.v2.cluster_schema import SHARD_KEYS

    project = "toUUID('00000000-0000-4000-8000-000000000001')"
    identities = {
        # table: typed identity column(s) besides project_id (001_native.sql)
        "spans": "toString(generateUUIDv4(number)) AS trace_id",
        "traces": "generateUUIDv4(number) AS id",
        "end_users": "generateUUIDv4(number) AS end_user_id",
        "trace_sessions": "generateUUIDv4(number) AS trace_session_id",
        "span_user_rollup": "number AS unused",  # tenant-only key
    }
    client = _open_ch_test_http_client()
    ratios = {}
    try:
        for table, column in identities.items():
            ((ratio, shards),) = client.query(
                f"SELECT max(n) * 3 / sum(n), count() FROM (SELECT "
                f"{SHARD_KEYS[table]} % 3 AS shard, count() AS n FROM (SELECT "
                f"{project} AS project_id, {column} FROM numbers(1000000)) "
                "GROUP BY shard)"
            ).result_rows
            ratios[table] = (round(float(ratio), 4), int(shards))
    finally:
        client.close()
    print(f"single-tenant max/mean over 3 shards, 1,000,000 identities: {ratios}")
    for table in ("spans", "traces", "end_users", "trace_sessions"):
        ratio, shards = ratios[table]
        assert shards == 3 and ratio <= 1.10, (table, ratios[table])
    assert ratios["span_user_rollup"] == (3.0, 1)  # by design: one tenant, one shard
