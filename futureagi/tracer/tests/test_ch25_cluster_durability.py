"""Cluster write durability, principal validation, credential-free DDL, reads.

Offline contracts with recording doubles; the real 3x2 run is the hosted job.
"""

from __future__ import annotations

import datetime as dt
import inspect
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2 import cluster_runtime as runtime
from tracer.services.clickhouse.v2.cluster_apply import (
    Principal,
    apply_plan,
    executed_sql,
    preflight,
    validate_principals,
)
from tracer.services.clickhouse.v2.cluster_schema import (
    DEFAULT_DICTIONARY_COLLECTION,
    ClusterSchemaError,
    ClusterTopology,
    native_plan,
    read_settings,
    with_dictionary_collection,
)

CLUSTER_ENV = {
    "CH_CLUSTER_ENABLED": "true",
    "CH_CLUSTER_NAME": "test_cluster",
    "CH_CLUSTER_KEEPER_PREFIX": "/tests/cluster",
    "CH_CLUSTER_REPLICAS": "2",
    "CH_CLUSTER_INSERT_QUORUM": "2",
}
SECRET = "sentinel-Secret-7f3c"


@pytest.fixture
def cluster_mode(monkeypatch):
    for key, value in CLUSTER_ENV.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def topology():
    return ClusterTopology("test_cluster_v1", "test_cluster", "/tests/cluster")


class Recorder:
    """Records every client call with its exact keyword arguments."""

    def __init__(self, rows=None):
        self.calls, self.rows = [], rows or {}
        self.database = "test_cluster_v1"

    def insert(self, table, data, **kwargs):
        self.calls.append(("insert", table, kwargs))

    def raw_insert(self, table, **kwargs):
        self.calls.append(("raw_insert", table, kwargs))

    def command(self, sql, **kwargs):
        self.calls.append(("command", sql, kwargs))

    def query(self, sql, parameters=None, settings=None):
        self.calls.append(("query", sql, parameters))
        for marker, rows in self.rows.items():
            if marker in sql:
                return SimpleNamespace(result_rows=rows)
        return SimpleNamespace(result_rows=[])

    def close(self):
        pass


# ---------------------------------------------------------------- C1 helper


def test_single_node_insert_call_is_unchanged(monkeypatch):
    monkeypatch.delenv("CH_CLUSTER_ENABLED", raising=False)
    client = Recorder()
    runtime.durable_insert(client, "spans", [[1]], column_names=["id"])
    assert client.calls == [("insert", "spans", {"column_names": ["id"]})]


def test_cluster_insert_carries_the_durability_profile(cluster_mode):
    client = Recorder()
    runtime.durable_insert(client, "spans", [[1]], column_names=["id"])
    ((_, _, kwargs),) = client.calls
    assert kwargs["settings"] == {
        "async_insert": 0,
        "distributed_foreground_insert": 1,
        "insert_quorum": 2,
        "insert_quorum_timeout": 10_000,
        "insert_deduplicate": 1,
        "deduplicate_blocks_in_dependent_materialized_views": 1,
    }


@pytest.mark.parametrize(
    "weaker",
    [
        {"async_insert": 1},
        {"insert_quorum": 1},
        {"distributed_foreground_insert": 0},
        {"insert_deduplicate": 0},
        {"insert_quorum_timeout": 0},
    ],
)
def test_cluster_insert_refuses_weaker_settings(cluster_mode, weaker):
    client = Recorder()
    with pytest.raises(runtime.ClusterModeError):
        runtime.durable_insert(client, "spans", [[1]], settings=weaker)
    assert client.calls == []


def test_bundled_quorum_is_a_floor_not_a_ceiling(monkeypatch, cluster_mode):
    monkeypatch.setenv("CH_CLUSTER_INSERT_QUORUM", "1")
    assert runtime.durability_settings()["insert_quorum"] == 1
    assert runtime.write_settings({"insert_quorum": 2})["insert_quorum"] == 2
    with pytest.raises(runtime.ClusterModeError):
        runtime.write_settings({"insert_quorum": 3})
    monkeypatch.setenv("CH_CLUSTER_REPLICAS", "3")
    assert runtime.write_settings({"insert_quorum": 3})["insert_quorum"] == 3


def test_quorum_timeout_may_be_tightened_and_other_settings_pass(cluster_mode):
    merged = runtime.write_settings(
        {"insert_quorum_timeout": 1000, "max_memory_usage": 5}
    )
    assert merged["insert_quorum_timeout"] == 1000 and merged["max_memory_usage"] == 5
    assert merged["insert_quorum"] == 2


def test_quorum_above_replicas_fails_closed(monkeypatch, cluster_mode):
    monkeypatch.setenv("CH_CLUSTER_INSERT_QUORUM", "3")
    with pytest.raises(runtime.ClusterModeError, match="quorum"):
        runtime.durability_settings()


def test_durable_command_only_executes_inserts(cluster_mode):
    with pytest.raises(runtime.ClusterModeError):
        runtime.durable_command(Recorder(), "ALTER TABLE spans DELETE WHERE 1")


def test_curated_dual_write_routes_through_the_durable_helper(
    monkeypatch, cluster_mode
):
    import uuid

    from tracer.services.clickhouse.v2 import curated_writer

    client = Recorder()
    monkeypatch.setattr(curated_writer, "dual_write_enabled", lambda: True)
    monkeypatch.setattr(curated_writer, "_get_client", lambda: client)
    curated_writer.mirror_curated_dimensions_to_clickhouse(
        end_users=[
            curated_writer.CuratedEndUser(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), "u")
        ],
        sessions=[curated_writer.CuratedSession(uuid.uuid4(), uuid.uuid4(), "s")],
    )
    assert [call[1] for call in client.calls] == ["end_users", "trace_sessions"]
    assert all(call[2]["settings"]["insert_quorum"] == 2 for call in client.calls)


def test_trace_dual_write_routes_through_the_durable_helper(monkeypatch, cluster_mode):
    import tracer.models.trace as trace_models
    from tracer.services.clickhouse.v2 import trace_writer

    client = Recorder()
    monkeypatch.setattr(trace_writer, "dual_write_enabled", lambda: True)
    monkeypatch.setattr(trace_writer, "_get_client", lambda: client)
    monkeypatch.setattr(trace_writer, "_trace_to_row", lambda t: ["row"])
    manager = SimpleNamespace(filter=lambda **kwargs: [object()])
    manager.using = lambda alias: manager  # like a Django manager pinned to "default"
    fake = SimpleNamespace(all_objects=manager, objects=manager)
    monkeypatch.setattr(trace_models, "Trace", fake)
    trace_writer.mirror_traces_to_clickhouse(["t1"])
    ((_, table, kwargs),) = client.calls
    assert (
        table == "traces" and kwargs["settings"]["distributed_foreground_insert"] == 1
    )


def test_distributed_quorum_cannot_bypass_direct_local_trace_intent(
    monkeypatch, cluster_mode, settings
):
    from tracer.services.clickhouse.v2 import trace_writer
    from tracer.services.derived_metrics.base_list_current_source import (
        SourceUnavailable,
    )

    settings.FI_SESSIONS_SOURCE_INTENTS_ENABLED = True
    settings.FI_SESSIONS_SOURCE_INTENT_LANE = "direct-local-mergetree-v1"
    client = Recorder()
    monkeypatch.setattr(trace_writer, "_get_client", lambda: client)
    with pytest.raises(SourceUnavailable):
        trace_writer.insert_trace_rows([["unfenced"]])
    assert client.calls == []


def test_outbox_apply_routes_upserts_and_tombstones_through_the_helper(
    monkeypatch, cluster_mode
):
    from collections import Counter
    from contextlib import nullcontext

    from tracer.services.clickhouse import oss_outbox_cdc as outbox

    class Cursor:
        def execute(self, sql, params):
            self.rows = [(1, "a", None)]

        def fetchmany(self, n):
            rows, self.rows = self.rows, []
            return rows

    pg = SimpleNamespace(
        transaction=nullcontext, cursor=lambda name=None: nullcontext(Cursor())
    )
    spec = outbox.TableSpec(
        name="model_hub_promptlabel",
        columns=("id", "name"),
        types={
            "id": "Int64",
            "name": "String",
            "_peerdb_is_deleted": "UInt8",
            "_peerdb_version": "UInt64",
        },
        ch_columns=frozenset(),
        select_sql="SELECT id, name, NULL FROM t",
        pk_is_uuid=False,
        drift=(),
    )
    client = Recorder()
    outbox.apply_keys(pg, client, spec, [1, 2], outbox.VersionClock(), Counter())
    assert [call[0] for call in client.calls] == [
        "insert",
        "insert",
    ]  # upsert + tombstone
    assert all(call[2]["settings"]["insert_quorum"] == 2 for call in client.calls)


def test_standalone_backfill_routes_checkpoints_dead_letters_and_optimize(
    monkeypatch, cluster_mode
):
    from tracer.services.clickhouse.v2 import backfill

    client = Recorder()
    backfill._upsert_checkpoint(
        client, project_id="p", hour_bucket=dt.datetime(2026, 1, 1), status="done"
    )
    backfill._dead_letter_insert(
        client,
        [
            {
                "pg_id": "1",
                "project_id": None,
                "trace_id": None,
                "raw_pg_row": "{}",
                "error_class": "E",
                "error_message": "m",
                "error_stage": "adapter",
                "attempted_at": dt.datetime(2026, 1, 1),
                "backfill_run_id": "r",
            }
        ],
    )
    assert [c[1] for c in client.calls] == [
        "backfill_checkpoints",
        "spans_v2_dead_letter",
    ]
    assert all(c[2]["settings"]["async_insert"] == 0 for c in client.calls)

    http = Recorder()
    monkeypatch.setattr(backfill, "_ch_http", lambda args: http)
    monkeypatch.setattr(backfill, "_ch_bulk", lambda args: Recorder())
    monkeypatch.setattr(backfill, "_pg_conn", lambda args: object())
    monkeypatch.setattr(backfill, "_configure_logging", lambda: None)
    monkeypatch.setattr(
        backfill,
        "_discover_windows",
        lambda *a: [("p", dt.datetime(2026, 1, 1, tzinfo=dt.UTC), 1)],
    )
    monkeypatch.setattr(backfill, "_completed_windows", lambda ch: set())
    monkeypatch.setattr(
        backfill,
        "_process_window",
        lambda *a, **k: {
            "rows_in_pg": 0,
            "rows_inserted": 0,
            "rows_in_ch": 0,
            "dead_letter_count": 0,
            "status": "completed",
        },
    )
    assert backfill.main(["--ch-db", "test_cluster_v1", "--optimize-every", "1"]) == 0
    optimize = [c for c in http.calls if c[0] == "command"]
    assert optimize == [
        (
            "command",
            "OPTIMIZE TABLE test_cluster_v1.spans_local ON CLUSTER 'test_cluster' FINAL DEDUPLICATE",
            {"settings": runtime.CLUSTER_DDL_SETTINGS},
        )
    ]


# ----------------------------------------------------- C1 principal preflight


def _admin_rows(topology, *, admin_overrides=None, profile_rows=None, users=None):
    hosts = [f"h{n}" for n in range(6)]
    required = {
        "async_insert": "0",
        "distributed_foreground_insert": "1",
        "insert_quorum": "2",
        "insert_deduplicate": "1",
        "deduplicate_blocks_in_dependent_materialized_views": "1",
        **{k: str(v) for k, v in read_settings().items()},
        **(admin_overrides or {}),
    }
    return {
        "FROM system.clusters WHERE": [(s, r, True) for s in (1, 2, 3) for r in (1, 2)],
        "system.macros": [
            row
            for n, host in enumerate(hosts)
            for row in (
                (host, "shard", str(n // 2 + 1)),
                (host, "replica", str(n % 2 + 1)),
            )
        ],
        "system.clusters) WHERE": [(host, n // 2 + 1) for n, host in enumerate(hosts)],
        "system.settings)": [(h, k, v) for h in hosts for k, v in required.items()],
        "system.users)": users
        if users is not None
        else [(h, name) for h in hosts for name in ("default", "app")],
        "system.settings_profile_elements)": profile_rows
        if profile_rows is not None
        else [
            (h, "default", None, None, "insert_quorum", "2", None, None, None, None)
            for h in hosts
        ],
    }


def _session(values):
    def connect(principal):
        return Recorder(
            {
                "system.settings WHERE": [(k, v) for k, v in values.items()],
                "CHECK GRANT INSERT ON": [[1]],
            }
        )

    return connect


GOOD = {
    "async_insert": "0",
    "distributed_foreground_insert": "1",
    "insert_quorum": "2",
    "insert_deduplicate": "1",
    "deduplicate_blocks_in_dependent_materialized_views": "1",
    "readonly": "0",
    **{k: str(v) for k, v in read_settings().items()},
}


def test_preflight_accepts_compliant_principals(topology):
    admin = Recorder(_admin_rows(topology))
    assert (
        preflight(
            admin,
            topology,
            principals=[
                Principal(
                    "writer",
                    "app",
                    "pw",
                    writes=True,
                    insert_destinations=((topology.database, "spans"),),
                )
            ],
            connect=_session(GOOD),
        )
        == 6
    )


@pytest.mark.parametrize(
    "override,problem",
    [
        ({"insert_quorum": "1"}, "insert_quorum"),
        ({"async_insert": "1"}, "async_insert"),
        ({"readonly": "1"}, "readonly"),
        ({"fallback_to_stale_replicas_for_distributed_queries": "1"}, "fallback"),
        ({"max_replica_delay_for_distributed_queries": "300"}, "max_replica_delay"),
        ({"max_replica_delay_for_distributed_queries": "0"}, "max_replica_delay"),
    ],
)
def test_principal_with_a_weaker_session_profile_is_refused(
    topology, override, problem
):
    """The admin's clusterAllReplicas view is compliant; the writer's own login is not."""
    admin = Recorder(_admin_rows(topology))
    with pytest.raises(ClusterSchemaError, match=problem):
        preflight(
            admin,
            topology,
            principals=[
                Principal(
                    "writer",
                    "app",
                    "pw",
                    writes=True,
                    insert_destinations=((topology.database, "spans"),),
                )
            ],
            connect=_session({**GOOD, **override}),
        )


def test_tighter_staleness_bound_is_accepted(topology):
    admin = Recorder(_admin_rows(topology))
    tighter = {**GOOD, "max_replica_delay_for_distributed_queries": "5"}
    preflight(
        admin,
        topology,
        principals=[Principal("reader", "app", "pw")],
        connect=_session(tighter),
    )


def test_principal_missing_on_a_node_is_refused(topology):
    users = [(f"h{n}", "app") for n in range(5)]
    admin = Recorder(_admin_rows(topology, users=users))
    with pytest.raises(ClusterSchemaError, match="every cluster node"):
        validate_principals(
            admin, topology, [Principal("w", "app", "pw")], _session(GOOD)
        )


def test_node_specific_profiles_are_refused(topology):
    rows = [
        (f"h{n}", "default", None, None, "insert_quorum", "2", None, None, None, None)
        for n in range(6)
    ]
    rows[3] = (
        "h3",
        "default",
        None,
        None,
        "insert_quorum",
        "1",
        None,
        None,
        None,
        None,
    )
    admin = Recorder(_admin_rows(topology, profile_rows=rows))
    with pytest.raises(ClusterSchemaError, match="differ between cluster nodes"):
        validate_principals(
            admin, topology, [Principal("w", "app", "pw")], _session(GOOD)
        )


def test_one_user_with_two_credentials_is_refused(topology):
    admin = Recorder(_admin_rows(topology))
    with pytest.raises(ClusterSchemaError, match="two credentials"):
        validate_principals(
            admin,
            topology,
            [Principal("a", "app", "one"), Principal("b", "app", "two")],
            _session(GOOD),
        )


def test_admin_profile_must_bound_stale_reads(topology):
    admin = Recorder(
        _admin_rows(
            topology,
            admin_overrides={"fallback_to_stale_replicas_for_distributed_queries": "1"},
        )
    )
    with pytest.raises(ClusterSchemaError, match="global-read profile"):
        preflight(admin, topology)


def test_principal_password_never_reaches_a_statement(topology):
    admin = Recorder(_admin_rows(topology))
    sessions = []

    def connect(principal):
        sessions.append(principal.password)
        return _session(GOOD)(principal)

    validate_principals(
        admin,
        topology,
        [
            Principal(
                "w",
                "app",
                SECRET,
                writes=True,
                insert_destinations=((topology.database, "spans"),),
            )
        ],
        connect,
    )
    assert sessions == [SECRET]
    assert SECRET not in repr(admin.calls)
    assert SECRET not in repr(Principal("w", "app", SECRET))


READER = {
    **{k: str(v) for k, v in read_settings().items()},
    # A server-locked reader profile: no write profile, readonly=1.
    "readonly": "1",
    "insert_quorum": "0",
    "async_insert": "1",
}


def test_declared_read_only_login_is_validated_as_a_reader(topology):
    """A locked readonly=1 reader carries the read profile, not the write one."""
    admin = Recorder(_admin_rows(topology))
    principal = Principal("reader", "app", "pw", readonly=True)
    assert validate_principals(admin, topology, [principal], _session(READER)) == [
        "reader"
    ]
    with pytest.raises(ClusterSchemaError, match="insert_quorum"):
        validate_principals(
            admin,
            topology,
            [
                Principal(
                    "writer",
                    "app",
                    "pw",
                    writes=True,
                    insert_destinations=((topology.database, "spans"),),
                )
            ],
            _session(READER),
        )


def test_declared_read_only_login_must_be_read_only_on_the_server(topology):
    admin = Recorder(_admin_rows(topology))
    with pytest.raises(ClusterSchemaError, match="declared read-only"):
        validate_principals(
            admin,
            topology,
            [Principal("reader", "app", "pw", readonly=True)],
            _session({**READER, "readonly": "0"}),
        )


def test_one_login_cannot_be_both_a_declared_reader_and_a_writer(topology):
    admin = Recorder(_admin_rows(topology))
    with pytest.raises(ClusterSchemaError, match="both read-only and a writer"):
        validate_principals(
            admin,
            topology,
            [
                Principal(
                    "v2",
                    "app",
                    "pw",
                    writes=True,
                    insert_destinations=((topology.database, "spans"),),
                ),
                Principal("legacy", "app", "pw", readonly=True),
            ],
            _session(GOOD),
        )


@pytest.mark.parametrize(
    "v2_flag,legacy_flag,expected",
    [
        (
            False,
            "false",
            {"v2-application": (True, False), "legacy-application": (True, False)},
        ),
        (
            True,
            "true",
            {"v2-application": (False, True), "legacy-application": (False, True)},
        ),
        (
            True,
            "false",
            {"v2-application": (False, True), "legacy-application": (True, False)},
        ),
    ],
)
def test_application_principals_follow_the_server_enforced_readonly_flags(
    monkeypatch, settings, v2_flag, legacy_flag, expected
):
    from tracer.services.clickhouse.v2 import cluster_commands

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_v2_config",
        lambda: {
            "user": "app",
            "password": "pw",
            "database": "native_db",
            "server_enforced_readonly": v2_flag,
        },
    )
    settings.CLICKHOUSE = {
        "CH_USERNAME": "legacy",
        "CH_PASSWORD": "pw2",
        "CH_SERVER_ENFORCED_READONLY": legacy_flag,
    }
    principals = {
        p.role: (p.writes, p.readonly)
        for p in cluster_commands.application_principals()
    }
    assert principals == expected
    declared = cluster_commands.application_principals()
    assert all(p.reads for p in declared)
    for principal in declared:
        assert bool(principal.insert_destinations) == principal.writes
        assert all(
            table != "*" and not table.endswith("_local")
            for _, table in principal.insert_destinations
        )
    if not v2_flag:
        assert ("native_db", "spans") in declared[0].insert_destinations
        assert ("native_db", "traces") in declared[0].insert_destinations
    if not cluster_commands._declared_readonly(legacy_flag):
        assert ("default", "observation_spans") in declared[1].insert_destinations
        assert all(db == "default" for db, _ in declared[1].insert_destinations)


@pytest.mark.parametrize("mode", ["backfill", "cutover_check"])
@pytest.mark.parametrize(
    "selected", [[], ["derived_metric_inputs", "derived_metric_commits"]]
)
def test_migration_preflight_includes_exact_selected_copy_destinations(
    monkeypatch, cluster_mode, topology, mode, selected, tmp_path
):
    from django.core.management.base import CommandError

    from tracer.management.commands.ch25_cluster_migrate import Command
    from tracer.services.clickhouse.v2 import (
        cluster_apply,
        cluster_commands,
        cluster_migrate,
    )

    cfg = {
        "host": "target",
        "http_port": 8123,
        "database": topology.database,
        "user": "app",
        "password": "unused",
    }
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_v2_config", lambda: cfg)
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kw: Recorder())
    monkeypatch.setattr(
        "model_hub.apps.explicit_management_mutation_authorized", lambda *a: True
    )
    monkeypatch.setattr(cluster_commands, "application_principals", lambda: [])
    # The validated source-aware plan, not the schema-wide table inventory,
    # defines the copy destinations. Real planning is covered by scope tests.
    expected = selected or [*cluster_migrate._ORDER, "spans"]
    monkeypatch.setattr(
        cluster_migrate,
        "build_plan",
        lambda *a, **k: SimpleNamespace(tables=dict.fromkeys(expected)),
    )
    seen = []

    def stop_before_copy(client, topology, *, principals, connect):
        assert client.calls == []
        seen.extend(principals)
        raise ClusterSchemaError("INSERT permission not established")

    monkeypatch.setattr(cluster_apply, "preflight", stop_before_copy)
    command = Command()
    parser = command.create_parser("manage.py", "ch25_cluster_migrate")
    argv = [
        "--source-host",
        "source",
        "--source-database",
        "old",
        "--" + mode.replace("_", "-"),
        "--checkpoint",
        "unused",
        "--watermark",
        "2026-10-01T00:00:00Z",
    ]
    inventory = tmp_path / "inventory.json"
    inventory.write_text("{}")
    argv += ["--client-inventory", str(inventory)]
    for table in selected:
        argv += ["--table", table]
    if mode == "cutover_check" and selected:
        with pytest.raises(
            CommandError, match="global cutover requires an unfiltered plan"
        ):
            command.handle(**vars(parser.parse_args(argv)))
        assert not seen
        return
    with pytest.raises(CommandError, match="INSERT permission"):
        command.handle(**vars(parser.parse_args(argv)))
    assert seen[0].role == "migration-writer"
    assert seen[0].insert_destinations == tuple(
        (topology.database, table) for table in expected
    )


# ------------------------------------------------------- C3 credential-free DDL


def test_dictionary_source_is_bound_to_the_named_collection():
    sql = "CREATE DICTIONARY IF NOT EXISTS db.d (id UUID) PRIMARY KEY id SOURCE(CLICKHOUSE(DB 'db' TABLE 'traces')) LIFETIME(60) LAYOUT(HASHED())"
    out = with_dictionary_collection(sql, "futureagi_dictionary_source")
    assert (
        "SOURCE(CLICKHOUSE(NAME futureagi_dictionary_source DB 'db' TABLE 'traces'))"
        in out
    )


@pytest.mark.parametrize(
    "keys", ["USER 'app' PASSWORD 'x'", "HOST 'h' PORT 9000", "NAME other"]
)
def test_dictionary_source_with_connection_keys_is_refused(keys):
    sql = f"CREATE DICTIONARY IF NOT EXISTS db.d (id UUID) PRIMARY KEY id SOURCE(CLICKHOUSE({keys} TABLE 't')) LIFETIME(60) LAYOUT(HASHED())"
    with pytest.raises(ClusterSchemaError, match="credentials"):
        with_dictionary_collection(sql, "c")


def test_apply_plan_accepts_no_credential_arguments():
    parameters = inspect.signature(apply_plan).parameters
    assert "password" not in parameters and "user" not in parameters


class DDLRecorder:
    """Minimal cluster double that records every statement apply_plan emits."""

    def __init__(self, steps, collections=6):
        self.steps, self.objects, self.receipts = steps, {}, []
        self.commands, self.collections = [], collections

    def query(self, sql, parameters=None, settings=None):
        if "system.named_collections" in sql:
            return SimpleNamespace(
                result_rows=[(f"n{i}",) for i in range(self.collections)]
            )
        if "system.tables" in sql:
            return SimpleNamespace(
                result_rows=[
                    (f"n{i}", name, engine, ddl)
                    for name, (engine, ddl) in self.objects.items()
                    for i in range(6)
                ]
            )
        if "cluster_schema_versions" in sql:
            return SimpleNamespace(result_rows=self.receipts)
        raise AssertionError(sql)

    def command(self, sql, **kwargs):
        self.commands.append((sql, kwargs))
        if "cluster_schema_versions" in sql and sql.startswith("CREATE TABLE"):
            self.objects["cluster_schema_versions"] = ("ReplicatedMergeTree", sql)
        for step in self.steps:
            if sql == executed_sql(step, DEFAULT_DICTIONARY_COLLECTION) and step.engine:
                self.objects[step.name] = (step.engine, sql)

    def insert(self, table, rows, column_names, settings):
        self.receipts.extend(tuple(row) for row in rows)


def _secret_env(monkeypatch):
    for key in (
        "CH_PASSWORD",
        "CH25_PASSWORD",
        "DST_CH_PASSWORD",
        "CLICKHOUSE_PASSWORD",
    ):
        monkeypatch.setenv(key, SECRET)


def test_native_plan_ddl_contains_no_secret(monkeypatch, topology):
    _secret_env(monkeypatch)
    plan = native_plan(topology)
    client = DDLRecorder(plan)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.cluster_apply.preflight", lambda *a, **k: 6
    )
    assert apply_plan(client, topology, plan) == len(plan)
    emitted = [sql for sql, _ in client.commands]
    dictionaries = [sql for sql in emitted if "DICTIONARY" in sql]
    assert len(dictionaries) == 6  # three original steps plus the separate 028 repair
    assert (
        sum(sql.startswith("CREATE OR REPLACE DICTIONARY") for sql in dictionaries) == 3
    )
    assert all("NAME futureagi_dictionary_source" in sql for sql in dictionaries)
    for sql, kwargs in client.commands:
        assert SECRET not in sql and SECRET not in repr(kwargs)
        assert " PASSWORD " not in sql.upper().replace("_PASSWORD", "")


def test_cdc_dictionaries_are_credential_free(monkeypatch, topology):
    from tracer.services.clickhouse.tests.test_oss_cdc_bootstrap import source_client
    from tracer.services.clickhouse.v2.cluster_cdc import cdc_plan

    _secret_env(monkeypatch)
    steps = cdc_plan(
        source_client().inspect_source(), topology, include_usage_schema=True
    )
    from tracer.services.clickhouse import oss_cdc_bootstrap as core

    dictionaries = [s for s in steps if s.engine == "Dictionary"]
    expected = [n for n in core.DEPENDENT if n not in core._VIEW_PREREQUISITES]
    assert sorted(s.name for s in dictionaries) == sorted(expected)
    for step in dictionaries:
        sql = executed_sql(step, DEFAULT_DICTIONARY_COLLECTION)
        assert "NAME futureagi_dictionary_source" in sql and SECRET not in sql
        assert "PASSWORD" not in sql.upper()


def test_dictionary_ddl_waits_for_the_collection_on_every_node(monkeypatch, topology):
    plan = native_plan(topology)
    client = DDLRecorder(plan, collections=5)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.cluster_apply.preflight", lambda *a, **k: 6
    )
    with pytest.raises(ClusterSchemaError, match="named collection"):
        apply_plan(client, topology, plan)
    assert not any("DICTIONARY" in sql for sql, _ in client.commands)


def test_catalog_users_send_only_a_salted_digest(monkeypatch, topology):
    import hashlib

    from tracer.services.clickhouse.v2 import cluster_cdc

    statements = []
    client = SimpleNamespace(
        command=lambda sql, **kwargs: statements.append((sql, kwargs))
    )
    monkeypatch.setattr(cluster_cdc.ClusterTopology, "from_env", lambda *a: topology)
    monkeypatch.setattr(cluster_cdc, "verify_columns", lambda *a: None)
    monkeypatch.setattr(cluster_cdc, "apply_plan", lambda *a: None)
    monkeypatch.setattr(cluster_cdc, "validate_principals", lambda *a: None)
    cluster_cdc.apply_observed_catalog(
        client,
        database=topology.database,
        writer_password=SECRET,
        reader_password=SECRET + "r",
    )
    users = [(sql, kw) for sql, kw in statements if " USER " in f" {sql}"]
    assert len(users) == 4
    for sql, kwargs in statements:
        assert (
            SECRET not in sql
            and SECRET not in repr(kwargs)
            and "parameters" not in kwargs
        )
    digest_sql = users[0][0]
    digest, salt = (
        digest_sql.split("BY '")[1].split("'")[0],
        digest_sql.split("SALT '")[1].split("'")[0],
    )
    assert hashlib.sha256((SECRET + salt).encode()).hexdigest() == digest


def test_catalog_principals_are_a_writer_and_a_proven_read_only_reader(
    monkeypatch, topology
):
    from tracer.services.clickhouse.v2 import cluster_cdc

    seen = []
    client = SimpleNamespace(command=lambda sql, **kwargs: None)
    monkeypatch.setattr(cluster_cdc.ClusterTopology, "from_env", lambda *a: topology)
    monkeypatch.setattr(cluster_cdc, "verify_columns", lambda *a: None)
    monkeypatch.setattr(cluster_cdc, "apply_plan", lambda *a: None)
    monkeypatch.setattr(
        cluster_cdc,
        "validate_principals",
        lambda _client, _topology, principals, connect: seen.extend(principals),
    )
    cluster_cdc.apply_observed_catalog(
        client,
        database=topology.database,
        writer_password="w",
        reader_password="r",
        connect=object(),
    )
    roles = {p.role: (p.user, p.writes, p.reads, p.readonly) for p in seen}
    assert roles == {
        "catalog-writer": ("observed_catalog_writer", True, True, False),
        "catalog-reader": ("observed_catalog_reader", False, True, True),
    }
    assert seen[0].insert_destinations == (
        (topology.database, "observed_attribute_keys"),
        (topology.database, "observed_attribute_values"),
    )
    assert seen[1].insert_destinations == ()


def test_catalog_principals_need_a_session_factory(monkeypatch, topology):
    from tracer.services.clickhouse.v2 import cluster_cdc

    client = SimpleNamespace(command=lambda sql, **kwargs: None)
    monkeypatch.setattr(cluster_cdc.ClusterTopology, "from_env", lambda *a: topology)
    monkeypatch.setattr(cluster_cdc, "verify_columns", lambda *a: None)
    monkeypatch.setattr(cluster_cdc, "apply_plan", lambda *a: None)
    with pytest.raises(ClusterSchemaError, match="session factory"):
        cluster_cdc.apply_observed_catalog(
            client, database=topology.database, writer_password="w", reader_password="r"
        )


# ------------------------------------------------------------- C4 read profile


def test_read_profile_bounds_replica_staleness(monkeypatch, cluster_mode):
    from tracer.services.clickhouse.application_read_policy import (
        application_read_settings,
    )

    settings = application_read_settings(
        {"fallback_to_stale_replicas_for_distributed_queries": 1}
    )
    assert settings["fallback_to_stale_replicas_for_distributed_queries"] == 0
    assert settings["max_replica_delay_for_distributed_queries"] == 30
    assert settings["select_sequential_consistency"] == 0
    monkeypatch.setenv("CH_CLUSTER_MAX_REPLICA_DELAY_S", "5")
    assert read_settings()["max_replica_delay_for_distributed_queries"] == 5
    monkeypatch.setenv("CH_CLUSTER_MAX_REPLICA_DELAY_S", "0")
    with pytest.raises(runtime.ClusterModeError):
        read_settings()


def test_single_node_reads_are_unchanged(monkeypatch):
    from tracer.services.clickhouse.application_read_policy import (
        application_read_settings,
    )

    monkeypatch.delenv("CH_CLUSTER_ENABLED", raising=False)
    settings = application_read_settings({})
    assert "fallback_to_stale_replicas_for_distributed_queries" not in settings
    assert "max_replica_delay_for_distributed_queries" not in settings


def test_session_delete_tombstone_routes_through_the_durable_helper(
    monkeypatch, cluster_mode
):
    """The CH-only session delete marker is a cluster write (quorum, foreground)."""
    import uuid

    from tracer.models import trace_session as session_models
    from tracer.services.clickhouse.v2 import curated_writer
    from tracer.views import trace_session

    client = Recorder()
    deleted = []
    monkeypatch.setattr(curated_writer, "_get_client", lambda: client)
    monkeypatch.setattr(
        trace_session,
        "_resolve_ch_session_fields",
        lambda request, pk: {"project_id": uuid.uuid4(), "external_session_id": "e"},
    )
    import contextlib

    from tracer.services import analysis_retention

    project_id = uuid.uuid4()
    monkeypatch.setattr(
        trace_session,
        "_resolve_ch_session_fields",
        lambda request, pk: {"project_id": project_id, "external_session_id": "e"},
    )
    # The PostgreSQL overlay marker is committed first; only the ClickHouse
    # marker that follows is under test here.
    monkeypatch.setattr(trace_session.transaction, "atomic", contextlib.nullcontext)
    locked = SimpleNamespace(
        filter=lambda **kw: SimpleNamespace(values_list=lambda *a, **k: [project_id])
    )
    monkeypatch.setattr(
        trace_session.Project,
        "_base_manager",
        SimpleNamespace(select_for_update=lambda **kw: locked),
    )
    overlay = SimpleNamespace(pk=1, project_id=project_id)
    monkeypatch.setattr(
        session_models.TraceSessionOverlay,
        "_base_manager",
        SimpleNamespace(
            select_for_update=lambda **kw: SimpleNamespace(
                get_or_create=lambda **kw: (overlay, True)
            ),
            filter=lambda **kw: SimpleNamespace(
                update=lambda **fields: deleted.append(fields)
            ),
        ),
    )
    monkeypatch.setattr(
        analysis_retention, "retire_analysis_sources", lambda **kw: None
    )
    view = SimpleNamespace(kwargs={"pk": str(uuid.uuid4())})
    response = trace_session.TraceSessionView._destroy_ch_only_session(view, None)
    assert response.status_code == 204 and deleted and deleted[0]["deleted"] is True
    ((kind, table, kwargs),) = client.calls
    assert (kind, table) == ("insert", "trace_sessions")
    assert kwargs["settings"]["insert_quorum"] == 2
    assert kwargs["settings"]["distributed_foreground_insert"] == 1
