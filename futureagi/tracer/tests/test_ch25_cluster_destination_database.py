"""The destination database follows the caller, never the process environment.

Offline contracts (recording doubles). The real 3x2 run is the hosted job.
"""

from types import SimpleNamespace

import pytest

from tracer.services.clickhouse import oss_outbox_cdc as outbox
from tracer.services.clickhouse.v2 import cluster_cdc

DESTINATION = "dest_database_c5"
ENVIRONMENT = "environment_database_c5"


class RecordingClient:
    def __init__(self, database="default", existing=("tracer_eval_logger",)):
        self.database = database
        self.existing = existing
        self.commands, self.queries = [], []

    def query(self, sql, parameters=None, settings=None):
        self.queries.append((sql, parameters or {}))
        if "engine = 'Distributed'" in sql:
            return SimpleNamespace(result_rows=[(name,) for name in self.existing])
        return SimpleNamespace(result_rows=[("id",)])  # only the key is present

    def command(self, sql, **kwargs):
        self.commands.append(sql)


@pytest.fixture
def cluster_env(monkeypatch):
    monkeypatch.setenv("CH_CLUSTER_ENABLED", "true")
    monkeypatch.setenv("CH_CLUSTER_NAME", "test_cluster")
    monkeypatch.setenv("CH_CLUSTER_KEEPER_PREFIX", "/tests/cluster")
    monkeypatch.setenv("CH_DATABASE", ENVIRONMENT)


def test_apply_cdc_adds_columns_in_the_destination_not_the_environment_database(
    monkeypatch, cluster_env
):
    monkeypatch.setattr(cluster_cdc, "cdc_plan", lambda *a, **k: [])
    for name in ("preflight", "verify", "verify_columns", "apply_plan"):
        monkeypatch.setattr(cluster_cdc, name, lambda *a, **k: None)
    reset = []
    monkeypatch.setattr(
        outbox, "_reset_snapshots", lambda pg, tables: reset.append(tables)
    )
    source = SimpleNamespace(
        tables={
            "tracer_eval_logger": SimpleNamespace(
                columns=[("id", "UUID"), ("new_field", "String")],
                primary_key=("id",),
            )
        }
    )
    config = SimpleNamespace(
        destination=SimpleNamespace(database=DESTINATION),
        include_usage_schema=False,
        ch_user="app",
        ch_password="unused",
    )
    client = RecordingClient(database="default")  # the bootstrap connects to default

    created, added, _ = cluster_cdc.apply_cdc(
        client, source, config=config, pg=object()
    )

    assert added == ["tracer_eval_logger.new_field"]
    assert reset, "the table must be re-snapshotted before the first ALTER"
    assert client.commands == [
        f"ALTER TABLE {DESTINATION}.tracer_eval_logger_local ON CLUSTER 'test_cluster' ADD COLUMN IF NOT EXISTS `new_field` String",
        f"ALTER TABLE {DESTINATION}.tracer_eval_logger ON CLUSTER 'test_cluster' ADD COLUMN IF NOT EXISTS `new_field` String",
    ]
    assert not any(ENVIRONMENT in sql for sql in client.commands)
    # The pre-existing alias lookup must also use the destination, not the
    # administrative client's current database ("default").
    lookup = next(
        item for item in client.queries if "engine = 'Distributed'" in item[0]
    )
    assert lookup[1] == {"database": DESTINATION}
    assert "currentDatabase()" not in lookup[0]
    assert created == ()


def test_apply_cdc_treats_a_table_in_another_database_as_absent(
    monkeypatch, cluster_env
):
    """No Distributed alias in the destination: nothing may be altered there."""
    monkeypatch.setattr(cluster_cdc, "cdc_plan", lambda *a, **k: [])
    for name in ("preflight", "verify", "verify_columns", "apply_plan"):
        monkeypatch.setattr(cluster_cdc, name, lambda *a, **k: None)
    source = SimpleNamespace(
        tables={
            "tracer_eval_logger": SimpleNamespace(
                columns=[("id", "UUID"), ("new_field", "String")],
                primary_key=("id",),
            )
        }
    )
    config = SimpleNamespace(
        destination=SimpleNamespace(database=DESTINATION),
        include_usage_schema=False,
        ch_user="app",
        ch_password="unused",
    )
    client = RecordingClient(existing=())
    created, added, _ = cluster_cdc.apply_cdc(
        client, source, config=config, pg=object()
    )
    assert client.commands == [] and added == []
    assert created == ("tracer_eval_logger",)


@pytest.mark.parametrize("operation", ["apply_cdc", "check_cdc"])
def test_cdc_permission_inventory_precedes_bootstrap_and_upgrade(
    monkeypatch, cluster_env, operation
):
    """Recording-only: refused authority must precede ANY destination changes."""
    from tracer.services.clickhouse.v2.cluster_schema import ClusterSchemaError

    source = SimpleNamespace(
        tables={"tracer_eval_logger": object(), "trace_session": object()}
    )
    config = SimpleNamespace(
        destination=SimpleNamespace(database=DESTINATION),
        include_usage_schema=False,
        ch_user="outbox",
        ch_password="unused",
    )
    monkeypatch.setattr(cluster_cdc, "cdc_plan", lambda *a, **k: [])
    seen = []

    def preflight(client, topology, *, principals, connect):
        seen.extend(principals)
        assert client.commands == [] and client.queries == []
        raise ClusterSchemaError("INSERT permission not established")

    monkeypatch.setattr(cluster_cdc, "preflight", preflight)
    client = RecordingClient()
    kwargs = {"config": config}
    if operation == "apply_cdc":
        kwargs["pg"] = object()
    with pytest.raises(ClusterSchemaError, match="INSERT permission"):
        getattr(cluster_cdc, operation)(client, source, **kwargs)
    assert seen[0].insert_destinations == (
        (DESTINATION, "trace_session"),
        (DESTINATION, "tracer_eval_logger"),
    )
    assert client.commands == [] and client.queries == []


def test_runtime_drift_uses_the_drain_clients_database(monkeypatch, cluster_env):
    """The drain adds columns through ``_add_drift``: the client is bound to the
    destination, which must win over a different CH_DATABASE in the environment."""
    monkeypatch.setattr(outbox, "_reset_snapshots", lambda *a: None)
    monkeypatch.setattr(
        outbox,
        "inspect_source",
        lambda *a, **k: SimpleNamespace(
            tables={
                "tracer_eval_logger": SimpleNamespace(
                    columns=[("id", "UUID"), ("late_field", "Nullable(String)")]
                )
            }
        ),
    )
    monkeypatch.setattr(outbox, "_pg_query", lambda pg: None)
    client = RecordingClient(database="drain_database_c5")
    specs = {
        "tracer_eval_logger": SimpleNamespace(drift=("late_field",), ch_columns=["id"])
    }
    added, errors = outbox._add_drift(object(), client, specs, object())
    assert added == ["tracer_eval_logger.late_field"] and errors == {}
    assert len(client.commands) == 2
    assert all(
        "ALTER TABLE drain_database_c5.tracer_eval_logger" in sql
        for sql in client.commands
    )
    assert not any(ENVIRONMENT in sql for sql in client.commands)


def test_add_column_without_an_explicit_database_fails_closed_on_default(monkeypatch):
    monkeypatch.setenv("CH_CLUSTER_NAME", "test_cluster")
    monkeypatch.setenv("CH_CLUSTER_KEEPER_PREFIX", "/tests/cluster")
    monkeypatch.setenv("CH_DATABASE", "default")
    client = RecordingClient()
    with pytest.raises(ValueError, match="non-default database"):
        cluster_cdc.add_column(client, "tracer_eval_logger", "x", "String")
    assert client.commands == []
