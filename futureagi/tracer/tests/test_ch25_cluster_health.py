"""ch25_cluster_health: thresholds, collection contract, skew diagnosis (offline).

Every condition is driven from fake system-table rows through the pure
``evaluate``; the SQL itself runs against a real ClickHouse in
test_ch25_cluster_health_clickhouse.py. The hosted 3x2 acceptance runs the
same library during and after a replica loss.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from tracer.services.clickhouse.v2 import cluster_health as health

SHARDS, REPLICAS = 3, 2
HOSTS = [
    (f"ch{s}{r}", s, r) for s in range(1, SHARDS + 1) for r in range(1, REPLICAS + 1)
]
SPANS_ROUTING = (
    "Distributed('c1', 'db1', 'spans_local', cityHash64(project_id, trace_id))"
)
ROLLUP_ROUTING = (
    "Distributed('c1', 'db1', 'span_user_rollup_local', cityHash64(project_id))"
)


def healthy_snapshot(**overrides):
    snapshot = {
        "cluster": "c1",
        "database": "db1",
        "shard_count": SHARDS,
        "replica_count": REPLICAS,
        "sampled_seconds": 5.0,
        "errors": {},
        "expected": [[s, r, h, 0] for h, s, r in HOSTS],
        "answered": [[h, s, r, "25.3.14.14", "UTC", 100] for h, s, r in HOSTS],
        "parts": [
            [h, table, 4, 2, rows, rows * 10]
            for h, _, _ in HOSTS
            for table, rows in (("spans_local", 50_000), ("span_user_rollup_local", 10))
        ],
        "merge_tree_settings": [
            [h, name, value]
            for h, _, _ in HOSTS
            for name, value in (
                ("parts_to_delay_insert", "1000"),
                ("parts_to_throw_insert", "3000"),
            )
        ],
        "replicas": [
            [h, "spans_local", 0, 0, 0, 0, 0, REPLICAS, REPLICAS, 0]
            for h, _, _ in HOSTS
        ]
        # The schema receipt ledger: one replication group over all 6 nodes.
        + [[h, "cluster_schema_versions", 0, 0, 0, 0, 0, 6, 6, 0] for h, _, _ in HOSTS],
        "keeper": [[h, "default", 0] for h, _, _ in HOSTS],
        "keeper_read": [[4]],
        "metrics": [[h, 0] for h, _, _ in HOSTS],
        "events_before": [[h, "DelayedInserts", 7] for h, _, _ in HOSTS],
        "events": [[h, "DelayedInserts", 7] for h, _, _ in HOSTS],
        "distribution": [[h, "spans", 0, 0, 0, 0] for h, _, _ in HOSTS],
        "ddl": [],
        "disks": [[h, "default", 60, 100] for h, _, _ in HOSTS],
        "routing": [["spans", SPANS_ROUTING], ["span_user_rollup", ROLLUP_ROUTING]],
        "schema": {
            "steps": {"v1/spans_local": "a" * 64, "v1/spans": "b" * 64},
            "verify_error": None,
            "ledger": [
                ["topo", "v1/spans_local", "a" * 64],
                ["topo", "v1/spans", "b" * 64],
                ["topo", "cdc/extra", "c" * 64],  # extra receipts are not drift
            ],
            "ledger_error": None,
            "identity": "topo",
        },
    }
    snapshot.update(overrides)
    return snapshot


def _row(snapshot, section, host, table=None):
    for row in snapshot[section]:
        if row[0] == host and (table is None or row[1] == table):
            return row
    raise AssertionError((section, host, table))


def breaches(report):
    return sorted({(f.condition, f.severity) for f in report.findings})


def test_a_healthy_cluster_is_ok_on_every_condition():
    report = health.evaluate(healthy_snapshot())
    assert report.findings == []
    assert set(report.conditions) == set(health.CONDITIONS)
    assert set(report.conditions.values()) == {health.OK}
    assert report.status == health.OK
    assert [n["reachable"] for n in report.nodes] == [True] * 6
    json.dumps(report.as_dict())  # the --json output is serializable


def _set(section, host, index, value, table=None):
    def mutate(snapshot):
        _row(snapshot, section, host, table)[index] = value

    return mutate


def _drop(section, host):
    def mutate(snapshot):
        snapshot[section] = [row for row in snapshot[section] if row[0] != host]

    return mutate


def _add(section, row):
    def mutate(snapshot):
        snapshot[section].append(row)

    return mutate


def _schema(**values):
    def mutate(snapshot):
        snapshot["schema"].update(values)

    return mutate


CASES = {
    "remote_servers shape differs": (
        lambda s: s.update(expected=s["expected"][:5]),
        [("topology", "critical")],
    ),
    "one node down": (
        lambda s: s.update(answered=s["answered"][1:]),
        [("node_unreachable", "critical")],
    ),
    "version skew": (
        _set("answered", "ch21", 3, "25.8.1.1"),
        [("version_skew", "critical")],
    ),
    "timezone skew": (
        _set("answered", "ch32", 4, "Europe/Berlin"),
        [("timezone_skew", "critical")],
    ),
    "no keeper session": (
        _drop("keeper", "ch12"),
        [("keeper_session", "critical")],
    ),
    "keeper session expired": (
        _set("keeper", "ch12", 2, 1),
        [("keeper_session", "critical")],
    ),
    "inactive replica": (
        _set("replicas", "ch12", 8, 1),
        [("replica_inactive", "critical")],
    ),
    "stale replica metadata in keeper": (
        _set("replicas", "ch12", 7, 3),
        [("replica_inactive", "warning")],
    ),
    "readonly replica": (
        _set("replicas", "ch22", 2, 1),
        [("replica_readonly", "critical")],
    ),
    "session-expired replica": (
        _set("replicas", "ch22", 3, 1),
        [("replica_readonly", "critical")],
    ),
    "queue warn": (_set("replicas", "ch31", 4, 60), [("replication_queue", "warning")]),
    "queue critical": (
        _set("replicas", "ch31", 4, 600),
        [("replication_queue", "critical")],
    ),
    "queue age warn": (
        _set("replicas", "ch31", 5, 400),
        [("replication_queue_age", "warning")],
    ),
    "queue age critical": (
        _set("replicas", "ch31", 5, 2000),
        [("replication_queue_age", "critical")],
    ),
    "delay warn": (_set("replicas", "ch11", 6, 12), [("replica_delay", "warning")]),
    "delay at the read ceiling": (
        _set("replicas", "ch11", 6, 30),
        [("replica_delay", "critical")],
    ),
    "lost part": (_set("replicas", "ch11", 9, 1), [("lost_parts", "critical")]),
    "parts half way to the delay limit": (
        _set("parts", "ch21", 3, 500, "spans_local"),
        [("parts_per_partition", "warning")],
    ),
    "parts at the delay limit": (
        _set("parts", "ch21", 3, 1000, "spans_local"),
        [("parts_per_partition", "critical")],
    ),
    "inserts delayed now": (
        _set("metrics", "ch11", 1, 2),
        [("inserts_delayed", "warning")],
    ),
    "inserts delayed in the sample": (
        _set("events", "ch11", 2, 9),
        [("inserts_delayed", "warning")],
    ),
    "inserts rejected in the sample": (
        _add("events", ["ch11", "RejectedInserts", 1]),
        [("inserts_delayed", "critical")],
    ),
    "pending distributed files": (
        _set("distribution", "ch11", 2, 3),
        [("distribution_queue", "warning")],
    ),
    "distributed backlog": (
        _set("distribution", "ch11", 2, 150),
        [("distribution_queue", "critical")],
    ),
    "broken distributed file": (
        _set("distribution", "ch11", 3, 1),
        [("distribution_queue", "critical")],
    ),
    "blocked distributed sends": (
        lambda s: (
            _set("distribution", "ch11", 2, 1)(s),
            _set("distribution", "ch11", 4, 1)(s),
        ),
        [("distribution_queue", "critical")],
    ),
    "slow ON CLUSTER task": (
        _add("ddl", ["query-0000000007", "ch12", "Inactive", 120]),
        [("ddl_queue", "warning")],
    ),
    "stuck ON CLUSTER task": (
        _add("ddl", ["query-0000000007", "ch12", "Inactive", 900]),
        [("ddl_queue", "critical")],
    ),
    "disk low": (_set("disks", "ch32", 2, 15), [("disk_free", "warning")]),
    "disk nearly full": (_set("disks", "ch32", 2, 5), [("disk_free", "critical")]),
    "schema differs live": (
        _schema(verify_error="ClusterSchemaError: spans: engine mismatch on ch11"),
        [("schema_drift", "critical")],
    ),
    "packaged step without receipt": (
        _schema(ledger=[["topo", "v1/spans_local", "a" * 64]]),
        [("schema_drift", "warning")],
    ),
    "receipt checksum differs": (
        _schema(
            ledger=[["topo", "v1/spans_local", "a" * 64], ["topo", "v1/spans", "x"]]
        ),
        [("schema_drift", "critical")],
    ),
    "receipt from another topology": (
        _schema(
            ledger=[
                ["topo", "v1/spans_local", "a" * 64],
                ["topo", "v1/spans", "b" * 64],
                ["other", "v1/spans", "b" * 64],
            ]
        ),
        [("schema_drift", "critical")],
    ),
    "ledger unreadable": (
        _schema(ledger=None, ledger_error="UNKNOWN_TABLE"),
        [("schema_drift", "critical")],
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_each_condition_breaches_alone(name):
    mutate, expected = CASES[name]
    snapshot = healthy_snapshot()
    mutate(snapshot)
    report = health.evaluate(snapshot)
    assert breaches(report) == expected
    for condition, severity in expected:
        assert report.conditions[condition] == severity
    assert report.status == max((s for _, s in expected), key=health._RANK.get)


def test_an_inactive_replica_is_reported_once_per_shard_and_table():
    snapshot = healthy_snapshot(answered=healthy_snapshot()["answered"][1:])
    _drop("replicas", "ch11")(snapshot)
    _row(snapshot, "replicas", "ch12")[8] = 1
    report = health.evaluate(snapshot)
    inactive = [f for f in report.findings if f.condition == "replica_inactive"]
    assert [(f.severity, f.subject) for f in inactive] == [
        ("critical", "shard 1 spans_local")
    ]
    lost = [f for f in report.findings if f.condition == "node_unreachable"]
    assert [f.subject for f in lost] == ["shard 1 replica 1 (ch11)"]
    assert report.nodes[0]["reachable"] is False


def test_the_global_receipt_ledger_expects_every_node():
    """6 registered ledger replicas are healthy; 5 active is one cluster finding."""
    snapshot = healthy_snapshot()
    assert health.evaluate(snapshot).conditions["replica_inactive"] == "ok"
    snapshot["answered"] = snapshot["answered"][1:]
    snapshot["replicas"] = [r for r in snapshot["replicas"] if r[0] != "ch11"]
    for row in snapshot["replicas"]:
        if row[1] == "cluster_schema_versions":
            row[8] = 5
        elif row[0] == "ch12":
            row[8] = 1
    inactive = [
        (f.severity, f.subject)
        for f in health.evaluate(snapshot).findings
        if f.condition == "replica_inactive"
    ]
    assert inactive == [
        ("critical", "cluster c1 cluster_schema_versions"),
        ("critical", "shard 1 spans_local"),
    ]


def test_lost_parts_baseline_reports_only_a_new_loss():
    snapshot = healthy_snapshot()
    _row(snapshot, "replicas", "ch11")[9] = 2
    accepted = health.Thresholds(lost_parts_allowed=2)
    assert health.evaluate(snapshot, accepted).conditions["lost_parts"] == "ok"
    _row(snapshot, "replicas", "ch11")[9] = 3
    assert health.evaluate(snapshot, accepted).conditions["lost_parts"] == "critical"


@pytest.mark.parametrize(
    "section,conditions",
    [
        (
            "replicas",
            [
                "replica_inactive",
                "replica_readonly",
                "replication_queue",
                "replication_queue_age",
                "replica_delay",
                "lost_parts",
            ],
        ),
        ("keeper_read", ["keeper_session"]),
        ("answered", ["node_unreachable", "version_skew", "timezone_skew"]),
        ("expected", ["topology", "node_unreachable"]),
        ("distribution", ["distribution_queue"]),
        ("ddl", ["ddl_queue"]),
        ("disks", ["disk_free"]),
        ("merge_tree_settings", ["parts_per_partition"]),
        ("routing", ["shard_skew"]),
        ("events_before", ["inserts_delayed"]),
    ],
)
def test_a_failed_section_is_critical_never_a_silent_pass(section, conditions):
    snapshot = healthy_snapshot(**{section: None})
    snapshot["errors"][section] = "DatabaseError: Code: 999. boom"
    report = health.evaluate(snapshot)
    for condition in conditions:
        assert report.conditions[condition] == "critical", condition
        assert any(
            f.condition == condition and "check failed" in f.detail
            for f in report.findings
        )


def test_unsampled_counters_are_reported_not_judged():
    snapshot = healthy_snapshot()
    del snapshot["events_before"]
    _row(snapshot, "events", "ch11")[2] = 10**6  # cumulative since start
    assert health.evaluate(snapshot).conditions["inserts_delayed"] == "ok"


def test_a_counter_reset_by_a_restart_is_not_a_breach():
    snapshot = healthy_snapshot()
    _row(snapshot, "events", "ch11")[2] = 1  # restarted: 7 -> 1
    assert health.evaluate(snapshot).conditions["inserts_delayed"] == "ok"


def test_skipping_the_schema_check_is_visible():
    snapshot = healthy_snapshot()
    del snapshot["schema"]
    report = health.evaluate(snapshot)
    assert report.conditions["schema_drift"] == "not_checked"
    assert report.status == "ok"


def _skewed(rows_by_shard, routing=SPANS_ROUTING, table="spans_local"):
    snapshot = healthy_snapshot(routing=[[table.removesuffix("_local"), routing]])
    snapshot["parts"] = [[h, table, 4, 2, rows_by_shard[s - 1], 1] for h, s, _ in HOSTS]
    return snapshot


def test_identity_keyed_skew_breaches_at_the_thresholds():
    assert (
        health.evaluate(_skewed([40_000, 40_000, 40_000])).conditions["shard_skew"]
        == "ok"
    )
    warn = health.evaluate(_skewed([46_000, 37_000, 37_000]))  # +15 %
    assert breaches(warn) == [("shard_skew", "warning")]
    critical = health.evaluate(_skewed([60_000, 30_000, 30_000]))  # +50 %
    assert breaches(critical) == [("shard_skew", "critical")]
    assert critical.skew[0]["heaviest_shard"] == 1
    assert critical.skew[0]["skew_pct"] == 50.0
    assert critical.skew[0]["rows_per_shard"] == {"1": 60000, "2": 30000, "3": 30000}


def test_a_lagging_replica_does_not_hide_a_shards_rows():
    snapshot = _skewed([60_000, 30_000, 30_000])
    _row(snapshot, "parts", "ch12")[4] = 0  # replica 2 of shard 1 is empty
    assert health.evaluate(snapshot).skew[0]["rows_per_shard"]["1"] == 60_000


def test_tenant_keyed_and_small_tables_are_reported_not_judged():
    tenant = health.evaluate(
        _skewed([300_000, 0, 0], ROLLUP_ROUTING, "span_user_rollup_local")
    )
    assert tenant.conditions["shard_skew"] == "ok"
    assert tenant.skew[0]["key_class"] == "tenant"
    assert "by design" in tenant.skew[0]["note"]
    keyless = health.evaluate(
        _skewed([300_000, 0, 0], "Distributed('c1', 'db1', 'spans_local', 1)")
    )
    assert keyless.conditions["shard_skew"] == "ok"
    assert keyless.skew[0]["note"] == "the routing key names no column: not judged"
    small = health.evaluate(_skewed([900, 50, 50]))
    assert small.conditions["shard_skew"] == "ok"
    assert "skew_min_rows" in small.skew[0]["note"]


def test_skew_is_not_judged_while_a_shard_is_missing():
    snapshot = _skewed([60_000, 30_000, 30_000])
    snapshot["answered"] = [r for r in snapshot["answered"] if r[1] != 3]
    report = health.evaluate(snapshot)
    assert ("shard_skew", "critical") not in breaches(report)
    assert report.skew[0]["note"] == "not evaluated: a shard did not answer"


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------


def test_thresholds_bind_the_delay_ceiling_and_validate_overrides():
    env = {"CH_CLUSTER_MAX_REPLICA_DELAY_S": "20"}
    thresholds = health.Thresholds.from_env(env)
    assert thresholds.replica_delay_critical_s == 20
    assert health.Thresholds.from_env({"CH_CLUSTER_MAX_REPLICA_DELAY_S": "5"}) == (
        health.Thresholds(replica_delay_warn_s=5, replica_delay_critical_s=5)
    )
    tuned = health.Thresholds.from_env(
        env, health.parse_threshold_overrides(["skew_warn_pct=15", "skew_min_rows=10"])
    )
    assert (tuned.skew_warn_pct, tuned.skew_min_rows) == (15.0, 10)
    for bad in (
        ["nope=1"],
        ["skew_warn_pct=x"],
        ["skew_warn_pct=90"],
        ["skew_warn_pct"],
    ):
        with pytest.raises(health.HealthError):
            health.Thresholds.from_env(env, health.parse_threshold_overrides(bad))
    with pytest.raises(health.HealthError):
        health.Thresholds(disk_free_warn_pct=5, disk_free_critical_pct=10)


# ---------------------------------------------------------------------------
# Collection contract (fake client answering the exact statements)
# ---------------------------------------------------------------------------


class FakeClient:
    def __init__(self, snapshot, fail=()):
        self.by_sql = {sql: name for name, sql in health._sql("c1").items()}
        self.snapshot, self.fail = snapshot, set(fail)
        self.sent = []

    def query(self, sql, parameters=None, settings=None):
        self.sent.append((sql, dict(parameters or {}), dict(settings or {})))
        if "cluster_schema_versions" in sql:
            return SimpleNamespace(result_rows=self.snapshot["schema"]["ledger"])
        section = self.by_sql[sql]
        if section in self.fail:
            raise RuntimeError(f"Code: 999. {section} failed")
        return SimpleNamespace(result_rows=copy.deepcopy(self.snapshot[section]))


TOPOLOGY = SimpleNamespace(
    database="db1",
    cluster="c1",
    shards=SHARDS,
    replicas=REPLICAS,
    identity="topo",
    keeper_prefix="/tests/health",
    on_cluster="ON CLUSTER 'c1'",
)


def test_collection_sends_only_readonly_selects_and_tolerates_down_nodes():
    client = FakeClient(healthy_snapshot())
    slept = []
    snapshot = health.collect(client, TOPOLOGY, sample_seconds=2, sleep=slept.append)
    assert slept == [2]
    assert all(sql.lstrip().upper().startswith("SELECT") for sql, _, _ in client.sent)
    assert all(s["readonly"] == 2 for _, _, s in client.sent)
    # A down node is reported (node_unreachable), not fatal for the report.
    assert all(s["skip_unavailable_shards"] == 1 for _, _, s in client.sent)
    assert all(p == {"c": "c1", "db": "db1"} for _, p, _ in client.sent)
    report = health.evaluate(snapshot)
    assert report.status == "ok"
    assert report.conditions["schema_drift"] == "not_checked"


def test_a_failing_statement_becomes_a_critical_finding():
    client = FakeClient(healthy_snapshot(), fail={"replicas"})
    report = health.evaluate(health.collect(client, TOPOLOGY))
    assert report.conditions["replica_readonly"] == "critical"
    assert "replicas failed" in report.errors["replicas"]


def test_schema_drift_is_collected_with_every_node_required(monkeypatch):
    from tracer.services.clickhouse.v2 import cluster_apply
    from tracer.services.clickhouse.v2.cluster_schema import ClusterSchemaError

    seen = []

    def verify(client, topology, steps):
        client.query("SELECT 1", settings={"skip_unavailable_shards": 0})
        seen.append(client._client.sent[-1][2])
        raise ClusterSchemaError(
            "spans: full replication/routing engine differs on ch11"
        )

    monkeypatch.setattr(cluster_apply, "verify", verify)
    client = FakeClient(healthy_snapshot())
    client.by_sql["SELECT 1"] = "keeper_read"
    steps = [SimpleNamespace(key="v1/spans_local", checksum="a" * 64)]
    report = health.evaluate(health.collect(client, TOPOLOGY, steps=steps))
    # The verifier tightened skip_unavailable_shards back to 0; readonly stays 2.
    assert seen == [{"readonly": 2, "skip_unavailable_shards": 0}]
    assert breaches(report) == [("schema_drift", "critical")]


@pytest.mark.parametrize(
    "sql",
    ["INSERT INTO t SELECT 1", "SYSTEM DROP REPLICA 'r'", "SELECT 1; DROP TABLE t"],
)
def test_the_reader_refuses_anything_but_one_select(sql):
    client = SimpleNamespace(query=lambda *a, **k: pytest.fail("sent"))
    with pytest.raises(health.HealthError):
        health.ReadOnlyHealthClient(client).query(sql)


def test_human_output_names_every_condition_and_finding():
    snapshot = healthy_snapshot()
    _row(snapshot, "replicas", "ch22")[2] = 1
    lines = health.render_text(health.evaluate(snapshot))
    assert lines[0].startswith(
        "cluster c1, database db1: CRITICAL (1 critical, 0 warning)"
    )
    for condition in health.CONDITIONS:
        assert any(line.split()[-1] == condition for line in lines), condition
    assert any(
        "replica_readonly: shard 2 replica 2 (ch22) spans_local" in line
        for line in lines
    )


# ---------------------------------------------------------------------------
# Routing keys and skew diagnosis (K2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression,columns,kind",
    [
        ("cityHash64(project_id, trace_id)", ["project_id", "trace_id"], "identity"),
        ("cityHash64(project_id, toString(id))", ["project_id", "id"], "identity"),
        ("cityHash64(project_id)", ["project_id"], "tenant"),
        ("cityHash64(workspace_id)", ["workspace_id"], "tenant"),
        ("cityHash64(old_id)", ["old_id"], "identity"),
    ],
)
def test_routing_key_columns_and_class(expression, columns, kind):
    assert health.key_columns(expression) == columns
    assert health.key_class(expression) == kind
    assert (
        health.routing_key(f"Distributed('c', 'db', 't_local', {expression})")
        == expression
    )


def _explain(
    rows_per_shard, top_keys, expression="cityHash64(project_id, trace_id)", **kw
):
    return health.explain_skew(
        table="spans",
        expression=expression,
        keys=health.key_columns(expression),
        window_hours=24,
        shards=3,
        rows_per_shard=rows_per_shard,
        top_keys=top_keys,
        tenant_spread=kw.get("tenant_spread", []),
        split_keys=kw.get("split_keys", 0),
        thresholds=health.Thresholds(),
    )


def _key(rows, shard, **key):
    return {"key": key, "rows": rows, "shard": shard, "shards": 1}


def test_a_hot_trace_is_named_as_the_cause():
    diagnosis = _explain(
        {1: 70_000, 2: 25_000, 3: 25_000},
        [
            _key(45_000, 1, project_id="p1", trace_id="hot"),
            _key(10, 2, project_id="p1", trace_id="t2"),
        ],
        tenant_spread=[
            {
                "key": {"project_id": "p1"},
                "rows_per_shard": {1: 70_000, 2: 25_000, 3: 25_000},
            }
        ],
    )
    assert diagnosis.verdict == "hot_key"
    assert diagnosis.heaviest_shard == 1 and diagnosis.skew_pct == 75.0
    text = "\n".join(diagnosis.explanation)
    assert (
        "project_id=p1, trace_id=hot: 45000 row(s), 37.5% of the table, all on shard 1"
        in text
    )
    assert "adding shards does not split it" in text
    assert "tenant project_id=p1 per shard: 1:70000, 2:25000, 3:25000" in text


def test_a_tenant_keyed_table_names_the_tenant():
    diagnosis = _explain(
        {1: 900, 2: 50, 3: 50},
        [_key(850, 1, project_id="big")],
        "cityHash64(project_id)",
    )
    assert diagnosis.verdict == "tenant_concentration"
    assert "project_id=big: 850 row(s)" in "\n".join(diagnosis.explanation)


def test_a_key_on_two_shards_is_a_routing_violation():
    diagnosis = _explain({1: 10, 2: 10, 3: 10}, [], split_keys=2)
    assert diagnosis.verdict == "routing_violation"
    assert "ROUTING VIOLATION: 2" in diagnosis.explanation[1]


def test_diffuse_balanced_and_empty_verdicts():
    diffuse = _explain(
        {1: 70_000, 2: 25_000, 3: 25_000},
        [_key(100, 1, project_id="p", trace_id=f"t{n}") for n in range(10)],
    )
    assert diffuse.verdict == "diffuse"
    assert _explain({1: 100, 2: 101, 3: 99}, []).verdict == "balanced"
    assert _explain({}, []).verdict == "empty"


class DiagnosisClient:
    """Answers diagnose_skew's statements for a 3-shard spans table."""

    def __init__(self, split=0):
        self.sent, self.split = [], split

    def query(self, sql, parameters=None, settings=None):
        self.sent.append((sql, dict(parameters or {}), dict(settings or {})))
        if "FROM system.tables" in sql:
            rows = [[SPANS_ROUTING]]
        elif "FROM system.columns" in sql:
            rows = [["project_id"], ["trace_id"], ["start_time"], ["id"]]
        elif "GROUP BY _shard_num" in sql:
            rows = [[1, 70_000], [2, 25_000], [3, 25_000]]
        elif "HAVING uniqExact(_shard_num) > 1" in sql:
            rows = [[self.split]]
        elif "LIMIT 10" in sql and "trace_id" in sql:
            rows = [["p1", "hot", 45_000, 1, 1]]
        elif "LIMIT 10" in sql:
            rows = [["p1"]]
        else:
            rows = [["p1", 1, 70_000], ["p1", 2, 25_000], ["p1", 3, 25_000]]
        return SimpleNamespace(result_rows=rows)


def test_diagnosis_reads_logical_rows_fail_closed_within_the_window():
    client = DiagnosisClient()
    diagnosis = health.diagnose_skew(client, TOPOLOGY, "spans", window_hours=6)
    assert diagnosis.verdict == "hot_key"
    assert diagnosis.key_columns == ["project_id", "trace_id"]
    assert diagnosis.window_hours == 6
    data_reads = [s for s in client.sent if "db1.`spans`" in s[0]]
    assert len(data_reads) == 5
    for sql, _, settings in data_reads:
        assert "`start_time` >= now() - toIntervalHour(6)" in sql
        # A missing shard or unmerged per-shard groups would hide the skew.
        assert settings["skip_unavailable_shards"] == 0
        assert settings["distributed_group_by_no_merge"] == 0
        assert settings["readonly"] == 2
    assert diagnosis.tenant_spread == [
        {
            "key": {"project_id": "p1"},
            "rows_per_shard": {1: 70_000, 2: 25_000, 3: 25_000},
        }
    ]
    assert health.diagnose_skew(
        DiagnosisClient(split=1), TOPOLOGY, "spans"
    ).verdict == ("routing_violation")


def test_resharding_procedure_is_manual_and_uses_the_migration_tooling():
    text = "\n".join(health.resharding_procedure("spans"))
    assert "nothing is resharded automatically" in text
    assert "immutable" in text and "NEW database" in text
    for mode in (
        "--plan",
        "--backfill",
        "--reconcile",
        "--cutover-check",
        "--rollback-plan",
    ):
        assert mode in text
    assert "--diagnose-skew spans" in text


# ---------------------------------------------------------------------------
# Command: exit status and refusal
# ---------------------------------------------------------------------------


@pytest.fixture
def cluster_env(monkeypatch):
    from tracer.services.clickhouse import v2

    for key, value in {
        "CH_CLUSTER_ENABLED": "true",
        "CH_CLUSTER_NAME": "c1",
        "CH_CLUSTER_KEEPER_PREFIX": "/tests/health",
        "CH_CLUSTER_SHARDS": "3",
        "CH_CLUSTER_REPLICAS": "2",
        "CH_CLUSTER_INSERT_QUORUM": "2",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        v2,
        "get_v2_config",
        lambda: {
            "host": "127.0.0.1",
            "http_port": 9,
            "user": "u",
            "password": "",
            "database": "db1",
        },
    )

    def install(snapshot):
        import clickhouse_connect

        client = FakeClient(snapshot)
        client.close = lambda: None
        monkeypatch.setattr(clickhouse_connect, "get_client", lambda **kw: client)
        return client

    return install


def test_command_refuses_single_node_mode(monkeypatch):
    monkeypatch.delenv("CH_CLUSTER_ENABLED", raising=False)
    with pytest.raises(CommandError, match="CH_CLUSTER_ENABLED is off"):
        call_command("ch25_cluster_health")


def test_command_exits_zero_when_healthy_and_prints_json(cluster_env, capsys):
    cluster_env(healthy_snapshot())
    call_command(
        "ch25_cluster_health", "--json", "--no-schema", "--sample-seconds", "0"
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["conditions"]["schema_drift"] == "not_checked"


def test_command_exit_status_follows_the_worst_breach(cluster_env):
    snapshot = healthy_snapshot()
    _row(snapshot, "disks", "ch11")[2] = 15  # warning
    cluster_env(snapshot)
    args = ["ch25_cluster_health", "--no-schema", "--sample-seconds", "0"]
    with pytest.raises(CommandError) as warning:
        call_command(*args)
    assert warning.value.returncode == 1
    call_command(*args, "--fail-on", "critical")  # warnings tolerated
    _row(snapshot, "replicas", "ch11")[2] = 1  # critical
    with pytest.raises(CommandError) as critical:
        call_command(*args, "--fail-on", "critical")
    assert critical.value.returncode == 2


def test_command_diagnoses_skew_and_prints_the_procedure(
    cluster_env, monkeypatch, capsys
):
    import clickhouse_connect

    client = DiagnosisClient()
    client.close = lambda: None
    cluster_env(healthy_snapshot())
    monkeypatch.setattr(clickhouse_connect, "get_client", lambda **kw: client)
    call_command("ch25_cluster_health", "--diagnose-skew", "spans", "--no-schema")
    out = capsys.readouterr().out
    assert "cause: hot routing key(s)" in out
    assert "Resharding procedure" in out
    client.split = 3
    with pytest.raises(CommandError) as violation:
        call_command("ch25_cluster_health", "--diagnose-skew", "spans", "--no-schema")
    assert violation.value.returncode == 2
