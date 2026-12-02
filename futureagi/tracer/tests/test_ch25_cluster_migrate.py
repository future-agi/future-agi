"""ch25_cluster_migrate planning, safety and cutover/rollback contracts (offline).

SQL behaviour is proven against a real ClickHouse in
test_ch25_cluster_migrate_clickhouse.py; cluster-only checks use doubles here.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2 import cluster_inventory as inventory
from tracer.services.clickhouse.v2 import cluster_migrate as migrate
from tracer.services.clickhouse.v2.cluster_schema import ClusterTopology, native_plan


@pytest.fixture
def topology():
    return ClusterTopology("test_cluster_v1", "test_cluster", "/tests/cluster")


def test_only_base_tables_are_copied_and_rollups_are_regenerated(topology, tmp_path):
    # Pin this assertion to the immutable baseline; the combined 028/029/030
    # inventory is checked separately in test_ch25_cluster_metrics_migrate.py.
    copy, excluded = migrate.base_tables(native_plan(topology, schema_dir=tmp_path))
    rollups = {
        "spans_per_session",
        "spans_hourly_rollup",
        "trace_count_rollup",
        "dashboard_attr_rollup",
        "eval_per_config",
        "span_user_rollup",
    }
    assert rollups <= set(excluded) and not rollups & set(copy)
    assert "backfill_checkpoints" in excluded
    assert copy[:5] == list(migrate._ORDER)  # dimensions before spans
    assert set(copy) == {
        "traces",
        "end_users",
        "trace_sessions",
        "end_user_id_remap",
        "trace_session_id_remap",
        "tracer_eval_logger_v2",
        "spans_v2_dead_letter",
        "spans",
        "property_definition_catalog",
        "span_attribute_value_catalog",
        "property_catalog_checkpoints",
        "property_catalog_activations",
        "property_catalog_deliveries",
        "property_catalog_source_streams",
    }


def test_a_new_native_table_without_a_migration_spec_fails_closed(
    topology, monkeypatch
):
    monkeypatch.delitem(migrate.TABLE_SPECS, "traces")
    with pytest.raises(migrate.MigrationError, match="reviewed migration spec"):
        migrate.base_tables(native_plan(topology))


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO t SELECT 1",
        "ALTER TABLE t DELETE WHERE 1",
        "OPTIMIZE TABLE t FINAL",
        "TRUNCATE TABLE t",
        "DROP TABLE t",
        "SELECT 1; DROP TABLE t",
    ],
)
def test_source_accepts_only_single_selects(sql):
    client = SimpleNamespace(query=lambda *a, **k: pytest.fail("sent"), raw_query=None)
    with pytest.raises(migrate.MigrationError):
        migrate.ReadOnlySource(client).query(sql)


def test_source_selects_are_sent_with_server_enforced_readonly():
    sent = []
    client = SimpleNamespace(
        query=lambda sql, parameters, settings: sent.append(settings),
        raw_query=lambda sql, parameters, settings, fmt: sent.append(settings),
    )
    source = migrate.ReadOnlySource(client)
    source.query("SELECT 1")
    source.raw_query("SELECT 1")
    assert all(settings["readonly"] == 2 for settings in sent)


def test_checkpoint_is_bound_to_one_plan(tmp_path):
    checkpoint = migrate.Checkpoint(tmp_path / "c.jsonl", "plan-a")
    checkpoint.record("chunk-1", rows=3, status="copied")
    assert set(migrate.Checkpoint(tmp_path / "c.jsonl", "plan-a").done) == {"chunk-1"}
    with pytest.raises(migrate.MigrationError, match="different plan"):
        migrate.Checkpoint(tmp_path / "c.jsonl", "plan-b")
    assert (tmp_path / "c.jsonl").stat().st_mode & 0o777 == 0o600


def test_distributed_receipts_bind_every_physical_incarnation_not_the_lb_coordinator():
    # The logical UUID and Keeper-facing table name stay unchanged. Replacing
    # either physical replica changes the receipt's destination identity.
    physical = [
        (i, name, name + "-uuid", f"server-{i}")
        for i in (1, 2)
        for name in ("spans", "spans_local")
    ]
    local = [
        (
            "spans",
            "Distributed",
            "Distributed('c', 'dest', 'spans_local', cityHash64(id))",
            "logical-id",
            "lb-a",
        )
    ]

    def query(sql, **kwargs):
        if "clusterAllReplicas" in sql:
            assert kwargs["settings"]["skip_unavailable_shards"] == 0
            rows = physical
        elif "system.clusters" in sql:
            rows = [(1, 1, "h1", 9000), (1, 2, "h2", 9000)]
        else:
            rows = local
        return SimpleNamespace(result_rows=rows)

    def identity():
        return migrate.storage_incarnation(
            SimpleNamespace(query=query), "dest", ["spans"]
        )

    original = identity()
    local[0] = (*local[0][:3], "other-logical-id", "lb-b")
    physical.reverse()
    assert identity() == original
    physical[0] = (*physical[0][:2], "new-physical-uuid", physical[0][3])
    assert identity() != original
    physical.pop()
    with pytest.raises(migrate.MigrationError, match="incomplete physical storage"):
        identity()


def _plan():
    spec = migrate.TableSpec(
        "spans",
        ("id", "start_time"),
        "id",
        "latest",
        "_version",
        None,
        "start_time",
        True,
    )
    plan = migrate.MigrationPlan("old_db", "new_db", 24, 10, tables={"spans": spec})
    plan.windows = [migrate.Window("spans", None, 0, 25, 3)]
    return plan


def test_dedup_token_is_stable_and_content_bound():
    plan = _plan()
    window, bucket = next(plan.chunks())
    chunk = migrate.chunk_id(window, bucket)
    assert migrate.dedup_token(plan, chunk, (3, 7)) == migrate.dedup_token(
        plan, chunk, (3, 7)
    )
    assert migrate.dedup_token(plan, chunk, (3, 7)) != migrate.dedup_token(
        plan, chunk, (3, 8)
    )
    assert len(list(plan.chunks())) == 3


def test_cluster_copy_carries_durability_settings_and_token(monkeypatch):
    for key, value in {
        "CH_CLUSTER_ENABLED": "true",
        "CH_CLUSTER_NAME": "test_cluster",
        "CH_CLUSTER_REPLICAS": "2",
        "CH_CLUSTER_INSERT_QUORUM": "2",
    }.items():
        monkeypatch.setenv(key, value)
    plan = _plan()
    prints = {"old_db": (5, 11), "new_db": (0, 0)}
    inserted = []

    def fingerprint(client, spec, database, plan, window=None, bucket=None):
        return prints[database] if not inserted or database == "old_db" else (5, 11)

    monkeypatch.setattr(migrate, "fingerprint", fingerprint)
    monkeypatch.setattr(migrate, "reload_dictionaries", lambda *a, **k: [])
    source = SimpleNamespace(raw_query=lambda sql, parameters, fmt: b"native")
    target = SimpleNamespace(
        raw_insert=lambda table, **kwargs: inserted.append((table, kwargs))
    )
    plan.windows = [migrate.Window("spans", None, 0, 5, 1)]
    checkpoint = SimpleNamespace(
        done={}, record=lambda chunk, **fields: checkpoint.done.update({chunk: fields})
    )
    migrate.backfill(source, target, plan, checkpoint, log=lambda line: None)
    ((table, kwargs),) = inserted
    assert table == "new_db.spans" and kwargs["fmt"] == "Native"
    assert kwargs["settings"]["insert_quorum"] == 2
    assert kwargs["settings"]["distributed_foreground_insert"] == 1
    assert kwargs["settings"]["insert_deduplication_token"].startswith("fi-migrate-")


class HealthTarget:
    """``queue``: system.distribution_queue rows as (data_files, broken_data_files)."""

    def __init__(self, queue=(), replicas=(), ddl=0):
        self.queue, self.replicas, self.ddl = list(queue), list(replicas), ddl

    def query(self, sql, parameters=None, settings=None):
        if "distribution_queue" in sql:
            # Answer what the statement aggregates: rows (queues) or files.
            if "sum(data_files), sum(broken_data_files)" in sql:
                row = (
                    sum(files for files, _ in self.queue),
                    sum(broken for _, broken in self.queue),
                )
            elif "count()" in sql:
                row = (len(self.queue),)
            else:
                raise AssertionError(sql)
            return SimpleNamespace(result_rows=[row])
        if "system.replicas" in sql:
            return SimpleNamespace(result_rows=self.replicas)
        if "distributed_ddl_queue" in sql:
            return SimpleNamespace(result_rows=[(self.ddl,)])
        raise AssertionError(sql)


@pytest.mark.parametrize(
    "target,problem",
    [
        (HealthTarget(queue=[(2, 0)]), "2 pending Distributed background"),
        (HealthTarget(queue=[(0, 0), (0, 3)]), "3 broken Distributed background"),
        (HealthTarget(replicas=[("h1", "spans_local", 1, 0, 0, 0)]), "readonly"),
        (
            HealthTarget(replicas=[("h1", "spans_local", 0, 0, 4, 0)]),
            "replication queue",
        ),
        (HealthTarget(replicas=[("h1", "spans_local", 0, 0, 0, 1)]), "lost"),
        (HealthTarget(ddl=1), "unfinished"),
    ],
)
def test_cluster_health_blocks_cutover(topology, target, problem):
    assert any(problem in line for line in migrate.cluster_health(target, topology))


def test_cluster_health_passes_when_quiet(topology):
    assert (
        migrate.cluster_health(
            HealthTarget(replicas=[("h", "t", 0, 0, 0, 0)]), topology
        )
        == []
    )


def test_a_drained_distributed_queue_is_not_a_pending_file(topology):
    """A directory queue row can outlive its files: only files block a cutover."""
    drained = HealthTarget(queue=[(0, 0), (0, 0)], replicas=[("h", "t", 0, 0, 0, 0)])
    assert migrate.cluster_health(drained, topology) == []


TARGET = {
    "host": "ch-cluster",
    "http_port": 8123,
    "tcp_port": 9000,
    "database": "new_db",
}


def _inventory():
    return {
        role: [
            {
                "workload": role + "-deployment",
                "transport": transport,
                "host": "ch-cluster",
                "port": 8123 if transport == "http" else 9000,
                "database": "new_catalog"
                if role in inventory.CATALOG_ROLES
                else "new_db",
            }
        ]
        for role, transport in inventory.ROLES.items()
    }


@pytest.mark.parametrize(
    "role,key,value",
    [
        ("collector", "port", 8124),
        ("v2-native", "port", 8123),
        ("cdc-http", "transport", "native"),
        ("catalog-reader", "database", "new_db"),
        ("collector-catalog", "database", "old_catalog"),
        ("collector", "host", "old"),
    ],
)
def test_verify_every_deployed_endpoint_including_separate_workloads(
    monkeypatch, role, key, value
):
    monkeypatch.delenv("FI_CH_URL", raising=False)  # operator isn't the collector
    observed = _inventory()
    assert not inventory.endpoint_problems(observed, TARGET, "new_catalog")
    observed[role].append(
        {**observed[role][0], "workload": "stale-replica", key: value}
    )
    assert any(
        role in issue
        for issue in inventory.endpoint_problems(observed, TARGET, "new_catalog")
    )


def test_unknown_disabled_and_ambiguous_inventory(tmp_path):
    observed = _inventory()
    del observed["cdc-http"]
    assert inventory.endpoint_problems(observed, TARGET, "new_catalog")
    observed["cdc-http"] = "disabled"
    assert not inventory.endpoint_problems(observed, TARGET, "new_catalog")
    assert inventory.endpoint_problems(observed, TARGET, None)
    observed["collector"] *= 2
    assert inventory.endpoint_problems(observed, TARGET, "new_catalog")
    path = tmp_path / "inventory.json"
    path.write_text('{"collector":"disabled","collector":[]}')
    with pytest.raises(ValueError, match="unknown"):
        inventory.load_inventory(path)
    with pytest.raises(ValueError, match="required"):
        inventory.load_inventory(None)


def test_cutover_check_reports_and_never_switches(monkeypatch, topology):
    plan = _plan()
    plan.windows = [migrate.Window("spans", None, 0, 5, 1)]
    monkeypatch.setattr(
        migrate, "reconcile", lambda *a: [(plan.windows[0].key, (5, 2), (5, 2), True)]
    )
    monkeypatch.setattr(migrate, "outside_watermark", lambda *a: {})
    chunk = migrate.chunk_id(plan.windows[0], 0)
    checkpoint = SimpleNamespace(done={chunk: {"rows": 5, "source": [5, 2]}})
    target = HealthTarget()
    ok, report = migrate.cutover_check(
        object(),
        target,
        plan,
        checkpoint,
        watermark="2026-10-01T00:00:00Z",
        endpoints=_inventory(),
        topology=topology,
        catalog_database="new_catalog",
        target_endpoint=TARGET,
    )
    assert ok and report[-1].startswith("NO cutover was performed")
    checkpoint.done[chunk]["source"] = [
        5,
        3,
    ]  # same count, both live sides agree, stale receipt
    ok, report = migrate.cutover_check(
        object(),
        target,
        plan,
        checkpoint,
        watermark="2026-10-01",
        endpoints=_inventory(),
        topology=topology,
        catalog_database="new_catalog",
        target_endpoint=TARGET,
    )
    assert not ok and "1 mismatched window" in " ".join(report)
    monkeypatch.setattr(
        migrate,
        "outside_watermark",
        lambda client, plan, database, w: {"spans": 3} if database == "new_db" else {},
    )
    ok, report = migrate.cutover_check(
        object(),
        target,
        plan,
        SimpleNamespace(done={}),
        watermark="2026-10-01",
        endpoints={**_inventory(), "collector": []},
        topology=topology,
        catalog_database="new_catalog",
        target_endpoint=TARGET,
    )
    assert not ok
    joined = "\n".join(report)
    assert "1 pending chunk" in joined and "spans" in joined and "collector" in joined


def test_rollback_plan_is_read_only_and_names_target_only_writes(monkeypatch):
    plan = _plan()
    monkeypatch.setattr(migrate, "outside_watermark", lambda *a: {"spans": 7})
    lines = migrate.rollback_plan(
        object(),
        plan,
        watermark="2026-10-01T00:00:00Z",
        endpoints=["CH25"],
        source_endpoint=("ch-old", "old_db"),
    )
    text = "\n".join(lines)
    assert (
        "Original migration source: host=ch-old database=old_db" in text
        and "CH25" in text
    )
    assert "'spans': 7" in text and "NOT a check for target-only writes" in text
    assert "Do not switch" in text and "UNKNOWN / unsafe" in text
    assert "--since" not in text and "no data needs to move back" not in text
    assert "executed no write, DROP, TRUNCATE or ALTER" in text


@pytest.mark.parametrize(
    "engine,engine_full",
    [
        (
            "ReplacingMergeTree",
            "ReplacingMergeTree(_version, is_deleted) PARTITION BY toYYYYMM(created_at) ORDER BY (project_id, id)",
        ),
        (
            # A legacy single-shard replicated source: the Keeper path (with a
            # quoted comma) and replica name precede the version column.
            "ReplicatedReplacingMergeTree",
            "ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/db,x/traces', '{replica}', _version, is_deleted) "
            "PARTITION BY toYYYYMM(created_at) ORDER BY (project_id, id)",
        ),
    ],
)
def test_version_column_is_read_after_replication_arguments(engine, engine_full):
    columns = [
        ("project_id", "UUID"),
        ("id", "UUID"),
        ("created_at", "DateTime64(6, 'UTC')"),
        ("_version", "UInt64"),
        ("is_deleted", "UInt8"),
    ]

    def query(sql, parameters=None, settings=None):
        if "FROM system.tables" in sql:
            return SimpleNamespace(
                result_rows=[(engine, engine_full, "project_id, id")]
            )
        if "FROM system.columns" in sql:
            return SimpleNamespace(result_rows=columns)
        return SimpleNamespace(result_rows=[(0,)])  # created_at never moves

    client = SimpleNamespace(query=query)
    spec = migrate.inspect_table(
        client, client, "src", "dst", "traces", mv_sources=set()
    )
    assert (spec.mode, spec.version) == ("latest", "_version")


def test_engine_arguments_keep_quoted_commas_and_nested_calls():
    assert migrate.engine_arguments(
        "ReplicatedReplacingMergeTree('/a/{shard}/t,1', '{replica}', ver, is_deleted) ORDER BY (a, b)"
    ) == ["'/a/{shard}/t,1'", "'{replica}'", "ver", "is_deleted"]
    assert migrate.engine_arguments("SummingMergeTree((a, b)) ORDER BY a") == ["(a, b)"]
    assert migrate.engine_arguments("MergeTree ORDER BY a") == []
    assert migrate.engine_arguments("ReplacingMergeTree ORDER BY (a, b)") == []


def test_bucketed_window_sql_survives_client_side_parameter_binding():
    """The HTTP client binds %(name)s parameters with Python %-formatting, so a
    literal SQL ``%`` (modulo) in a parameterized statement raises before the
    query is sent. Every copy/fingerprint statement must bind cleanly."""
    from clickhouse_connect.driver.binding import finalize_query

    spec = migrate.TableSpec(
        name="spans",
        columns=("id", "project_id", "start_time", "_version"),
        sorting_key="project_id, toStartOfHour(start_time), id",
        mode="latest",
        version="_version",
        project_column="project_id",
        time_column="start_time",
        mv_source=True,
    )
    plan = migrate.MigrationPlan(
        "src", "dst", 24, 2, projects=("p",), since="2026-01-01 00:00:00"
    )
    window = migrate.Window("spans", "p", 1788220800, 5, 3)
    sql, parameters = migrate._selection(spec, "src", plan, window, bucket=1)
    assert parameters and "modulo(cityHash64(" in sql
    bound = finalize_query(sql, parameters)
    assert "= 1" in bound and "'p'" in bound


@pytest.mark.parametrize(
    "sorting_key,column",
    [
        # A modulo key is reported by the server as ``a % 4``; inlined into a
        # bound statement it would raise inside the client's %-formatting.
        ("old_id % 4", "new_id"),
        ("old_id", "weird%name"),
        ("old_id", "back`tick"),
    ],
)
def test_server_supplied_fragments_that_cannot_be_inlined_are_refused(
    sorting_key, column
):
    # end_user_id_remap has no window columns: without the guard the spec is
    # returned and the first bound copy/fingerprint statement would break.
    columns = [("old_id", "UUID"), (column, "UUID"), ("_version", "UInt64")]
    sent = []

    def query(sql, parameters=None, settings=None):
        sent.append(sql)
        if "FROM system.tables" in sql:
            return SimpleNamespace(
                result_rows=[
                    (
                        "ReplacingMergeTree",
                        f"ReplacingMergeTree(_version) ORDER BY ({sorting_key})",
                        sorting_key,
                    )
                ]
            )
        if "FROM system.columns" in sql:
            return SimpleNamespace(result_rows=columns)
        raise AssertionError(f"no data statement may be built: {sql}")

    client = SimpleNamespace(query=query)
    with pytest.raises(migrate.MigrationError, match="inlined|plain identifiers"):
        migrate.inspect_table(
            client, client, "src", "dst", "end_user_id_remap", mv_sources=set()
        )
    assert all("system." in sql for sql in sent)


def _cluster_source(local_engine_full, routes_to="'src', 'end_user_id_remap_local'"):
    """A cluster source: the logical table is Distributed over its *_local table."""
    columns = [("old_id", "UUID"), ("new_id", "UUID"), ("version", "DateTime64(6)")]
    sent = []

    def query(sql, parameters=None, settings=None):
        sent.append((sql, dict(parameters or {}), dict(settings or {})))
        if "FROM system.tables" in sql and parameters["t"] == "end_user_id_remap":
            return SimpleNamespace(
                result_rows=[
                    (
                        "Distributed",
                        f"Distributed('old', {routes_to}, cityHash64(old_id))",
                        "",
                    )
                ]
            )
        if "FROM system.tables" in sql:
            return SimpleNamespace(
                result_rows=[
                    (
                        local_engine_full.split("(")[0],
                        local_engine_full,
                        "old_id",
                    )
                ]
            )
        if "FROM system.columns" in sql:
            return SimpleNamespace(result_rows=columns)
        raise AssertionError(f"unexpected statement: {sql}")

    return SimpleNamespace(query=query), sent


def test_a_cluster_source_is_inspected_through_its_physical_table():
    """Resharding: the old cluster's logical tables are the source."""
    client, sent = _cluster_source(
        "ReplicatedReplacingMergeTree('/old/src/{shard}/end_user_id_remap_local', "
        "'{replica}', version) ORDER BY old_id"
    )
    source = migrate.ReadOnlySource(client)
    spec = migrate.inspect_table(
        source, client, "src", "dst", "end_user_id_remap", mv_sources=set()
    )
    assert (spec.mode, spec.version, spec.sorting_key) == (
        "latest",
        "version",
        "old_id",
    )
    assert spec.name == "end_user_id_remap"  # rows are read through the logical table
    tables = [p["t"] for sql, p, _ in sent if "FROM system.tables" in sql]
    assert tables == ["end_user_id_remap", "end_user_id_remap_local"]
    # Every source statement fails closed on an unavailable shard.
    for _sql, _, settings in sent:
        if settings:
            assert settings["skip_unavailable_shards"] == 0
            assert settings["readonly"] == 2


@pytest.mark.parametrize(
    "routes_to,error",
    [
        ("'other_db', 'end_user_id_remap_local'", "routes to other_db"),
        ("'src', 'traces_local'", "routes to src.traces_local"),
    ],
)
def test_a_distributed_source_routing_elsewhere_is_refused(routes_to, error):
    client, _ = _cluster_source(
        "ReplacingMergeTree(version) ORDER BY old_id", routes_to=routes_to
    )
    with pytest.raises(migrate.MigrationError, match=error):
        migrate.inspect_table(
            client, client, "src", "dst", "end_user_id_remap", mv_sources=set()
        )


def test_a_distributed_source_without_its_physical_table_is_refused():
    client, _ = _cluster_source(
        "Distributed('old', 'src', 'x', rand())"  # *_local is not a storage table
    )
    with pytest.raises(migrate.MigrationError, match="physical source table"):
        migrate.inspect_table(
            client, client, "src", "dst", "end_user_id_remap", mv_sources=set()
        )


# --- target-only columns (a later packaged additive schema on the target) ---

_TRACE_COLUMNS = [
    ("project_id", "UUID"),
    ("id", "UUID"),
    ("created_at", "DateTime64(6, 'UTC')"),
    ("_version", "UInt64"),
    ("is_deleted", "UInt8"),
]


def _side(columns, *, details=(), computed=(), keys="project_id, id"):
    """A fake server for inspect_table: one traces table, by statement shape."""

    def query(sql, parameters=None, settings=None):
        if "default_kind, default_expression" in sql:
            return SimpleNamespace(result_rows=list(details))
        if "default_kind IN" in sql:
            return SimpleNamespace(result_rows=[(c, "UInt8") for c in computed])
        if "FROM system.columns" in sql:
            return SimpleNamespace(result_rows=list(columns))
        if "sorting_key, primary_key, partition_key" in sql:
            return SimpleNamespace(
                result_rows=[
                    (keys, keys, "", "", f"ReplacingMergeTree ORDER BY ({keys})")
                ]
            )
        if "FROM system.tables" in sql:
            return SimpleNamespace(
                result_rows=[
                    (
                        "ReplacingMergeTree",
                        "ReplacingMergeTree(_version, is_deleted) ORDER BY (project_id, id)",
                        "project_id, id",
                    )
                ]
            )
        return SimpleNamespace(result_rows=[(0,)])  # created_at never moves

    return SimpleNamespace(query=query)


def _inspect(source, target):
    return migrate.inspect_table(
        source, target, "src", "dst", "traces", mv_sources=set()
    )


def test_identical_columns_record_no_target_defaults():
    spec = _inspect(_side(_TRACE_COLUMNS), _side(_TRACE_COLUMNS))
    assert spec.target_defaults == ()
    assert spec.columns == tuple(c for c, _ in _TRACE_COLUMNS)


def test_target_only_plain_default_columns_are_accepted_and_named():
    extra = [
        ("payload_encoding", "LowCardinality(String)"),
        ("item_hashes", "Array(String)"),
    ]
    details = [(c, "", "") for c, _ in _TRACE_COLUMNS] + [
        ("payload_encoding", "DEFAULT", "'inline'"),
        ("item_hashes", "DEFAULT", "[]"),
    ]
    spec = _inspect(
        _side(_TRACE_COLUMNS), _side(_TRACE_COLUMNS + extra, details=details)
    )
    assert spec.target_defaults == ("payload_encoding", "item_hashes")
    # The copy and its fingerprints name only the source columns.
    assert spec.columns == tuple(c for c, _ in _TRACE_COLUMNS)


@pytest.mark.parametrize(
    ("source", "target", "match"),
    [
        # A source-only column would be dropped by the copy.
        (_TRACE_COLUMNS + [("note", "String")], _TRACE_COLUMNS, "note"),
        # Types compare exactly, Nullable/LowCardinality included.
        (
            _TRACE_COLUMNS,
            [*_TRACE_COLUMNS[:4], ("is_deleted", "Nullable(UInt8)")],
            "is_deleted",
        ),
        # The same columns in another order keep the old refusal.
        (_TRACE_COLUMNS, list(reversed(_TRACE_COLUMNS)), "order"),
    ],
)
def test_dropped_retyped_or_reordered_columns_are_refused(source, target, match):
    with pytest.raises(migrate.MigrationError, match=match):
        _inspect(_side(source), _side(target))


@pytest.mark.parametrize(
    ("kind", "expression", "keys"),
    [
        ("", "", "project_id, id"),  # no default: an arbitrary zero value
        ("DEFAULT", "lower(note_source)", "project_id, id"),  # reads an uncopied column
        ("DEFAULT", "'x'", "project_id, id, extra"),  # inside a key
    ],
)
def test_unsafe_target_only_columns_are_refused(kind, expression, keys):
    columns = _TRACE_COLUMNS + [("extra", "String"), ("note_source", "String")]
    details = [
        ("extra", kind, expression),
        ("note_source", "DEFAULT", "''"),
    ]
    with pytest.raises(migrate.MigrationError, match="extra"):
        _inspect(_side(_TRACE_COLUMNS), _side(columns, details=details, keys=keys))


@pytest.mark.parametrize("kind", ["MATERIALIZED", "ALIAS"])
def test_target_only_computed_columns_are_refused(kind):
    # Computed columns are not insertable, so they never reach the column list;
    # a target-only one is refused on its own.
    with pytest.raises(migrate.MigrationError, match="computed column"):
        _inspect(
            _side(_TRACE_COLUMNS),
            _side(_TRACE_COLUMNS, computed=[f"{kind.lower()}_extra"]),
        )


# --- read-after-write: an acknowledged copy still replicating ---


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_a_partly_visible_copy_is_reread_until_it_matches():
    clock = _Clock()
    reads = iter([(3, 1), (7, 2), (10, 99)])
    got = migrate._await_visible(
        lambda: next(reads), (10, 99), clock=clock, sleep=clock.sleep
    )
    assert got == (10, 99) and clock.now > 0


@pytest.mark.parametrize("after", [(11, 99), (10, 98)])
def test_more_rows_or_another_digest_is_returned_without_waiting(after):
    clock = _Clock()
    got = migrate._await_visible(
        lambda: after, (10, 99), clock=clock, sleep=clock.sleep
    )
    assert got == after and clock.now == 0


def test_a_copy_that_never_becomes_visible_stops_exactly_at_the_deadline():
    clock = _Clock()
    got = migrate._await_visible(
        lambda: (3, 1), (10, 99), clock=clock, sleep=clock.sleep, limit=30
    )
    # The last pause is clamped: the wait never runs past its deadline.
    assert got == (3, 1) and clock.now == 30


_SPEC = migrate.TableSpec(
    name="traces",
    columns=("project_id", "id", "created_at", "_version", "is_deleted"),
    sorting_key="project_id, id",
    mode="latest",
    version="_version",
    project_column="project_id",
    time_column="created_at",
    mv_source=False,
)


def _one_chunk_plan():
    plan = migrate.MigrationPlan("src", "dst", 24, 10_000)
    plan.tables["traces"] = _SPEC
    plan.windows = [migrate.Window("traces", "p1", 1_792_195_200, 5, 1)]
    return plan


def _wired_backfill(monkeypatch, tmp_path, target_reads):
    """Run backfill over one chunk whose source print is (5, 77).

    The target answers (0, 0) before the copy, then ``target_reads`` in order
    (the last one repeats). The copy itself is a no-op.
    """
    source = SimpleNamespace(raw_query=lambda *a, **k: b"")
    target = object()
    reads = iter(target_reads)
    state = {"copied": False, "last": None}

    def fake_fingerprint(client, spec, database, plan, window=None, bucket=None):
        if client is source:
            return (5, 77)
        if not state["copied"]:
            return (0, 0)
        state["last"] = next(reads, state["last"])
        return state["last"]

    def fake_insert(*args, **kwargs):
        state["copied"] = True

    monkeypatch.setattr(migrate, "fingerprint", fake_fingerprint)
    monkeypatch.setattr(migrate, "durable_raw_insert", fake_insert)
    monkeypatch.setattr(migrate, "_selection", lambda *a, **k: ("SELECT 1", {}))
    plan = _one_chunk_plan()
    checkpoint = migrate.Checkpoint(tmp_path / "ckpt.jsonl", plan.identity)
    clock = _Clock()
    return (
        plan,
        checkpoint,
        clock,
        lambda: migrate.backfill(
            source,
            target,
            plan,
            checkpoint,
            log=lambda _line: None,
            clock=clock,
            sleep=clock.sleep,
        ),
    )


def test_backfill_waits_for_a_partly_visible_copy_and_receipts_it(
    monkeypatch, tmp_path
):
    plan, checkpoint, clock, run = _wired_backfill(
        monkeypatch, tmp_path, [(3, 11), (5, 77)]
    )
    stats = run()
    assert stats["inserted_chunks"] == 1 and stats["visibility_waits"] == 1
    assert stats["visibility_wait_max_s"] == stats["visibility_wait_p50_s"] == 0.25
    (receipt,) = [r for r in checkpoint.done.values() if r["status"] == "copied"]
    # Measured pause (fake clock), two reads.
    assert (receipt["visibility_polls"], receipt["visibility_wait_s"]) == (2, 0.25)


def test_backfill_refuses_a_copy_that_never_becomes_visible(monkeypatch, tmp_path):
    plan, checkpoint, clock, run = _wired_backfill(monkeypatch, tmp_path, [(3, 11)])
    with pytest.raises(migrate.MigrationError, match="differs after copy") as refused:
        run()
    message = str(refused.value)
    assert "source=[5, 77]" in message and "target=[3, 11]" in message
    assert f"over {migrate.VISIBILITY_WAIT_S}s" in message
    assert clock.now == migrate.VISIBILITY_WAIT_S  # stopped exactly at the cap
    assert not [r for r in checkpoint.done.values() if r.get("status") == "copied"]


def test_plan_output_names_target_default_columns():
    from io import StringIO

    from tracer.management.commands.ch25_cluster_migrate import Command

    plan = _one_chunk_plan()
    plan.tables["traces"] = dataclasses.replace(
        _SPEC, target_defaults=("payload_encoding", "item_scope_id")
    )
    command = Command(stdout=StringIO())
    command._run("plan", migrate, plan, None, None, None, {}, None, None)
    lines = command.stdout.getvalue().splitlines()
    assert any(
        line.startswith("  copy traces:")
        and line.endswith(" defaults=(payload_encoding, item_scope_id)")
        for line in lines
    ), lines
