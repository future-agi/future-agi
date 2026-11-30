"""ch25_cluster_migrate planning, safety and cutover/rollback contracts (offline).

SQL behaviour is proven against a real ClickHouse in
test_ch25_cluster_migrate_clickhouse.py; cluster-only checks use doubles here.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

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


def test_every_client_must_point_at_the_target():
    target, source = ("ch-cluster", "new_db"), ("ch-old", "old_db")
    assert migrate.endpoint_problems({"a": target, "b": target}, target, source) == []
    problems = migrate.endpoint_problems(
        {"a": target, "b": source, "c": ("x", "y")}, target, source
    )
    assert problems == [
        "b still points at the source",
        "c points at neither source nor target",
    ]


def test_cutover_check_reports_and_never_switches(monkeypatch, topology):
    plan = _plan()
    plan.windows = [migrate.Window("spans", None, 0, 5, 1)]
    monkeypatch.setattr(migrate, "reconcile", lambda *a: [("k", (1, 2), (1, 2), True)])
    monkeypatch.setattr(migrate, "outside_watermark", lambda *a: {})
    checkpoint = SimpleNamespace(done={migrate.chunk_id(plan.windows[0], 0): {}})
    target = HealthTarget()
    ok, report = migrate.cutover_check(
        object(),
        target,
        plan,
        checkpoint,
        watermark="2026-10-01T00:00:00Z",
        endpoints={"CH25": ("ch-cluster", "new_db")},
        topology=topology,
        source_endpoint=("ch-old", "old_db"),
        target_endpoint=("ch-cluster", "new_db"),
    )
    assert ok and report[-1].startswith("NO cutover was performed")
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
        endpoints={"CH25": ("ch-old", "old_db")},
        topology=topology,
        source_endpoint=("ch-old", "old_db"),
        target_endpoint=("ch-cluster", "new_db"),
    )
    assert not ok
    joined = "\n".join(report)
    assert (
        "1 pending chunk" in joined
        and "spans" in joined
        and "still points at the source" in joined
    )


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
    assert "CH25 -> host=ch-old database=old_db" in text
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
