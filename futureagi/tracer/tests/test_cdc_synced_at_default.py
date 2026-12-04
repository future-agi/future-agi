"""PeerDB CDC landing tables give ``_peerdb_synced_at`` a default.

PeerDB normalize leaves ``_peerdb_synced_at`` to the column default. Landing
tables created from ``schema.py`` without one hold 1970-01-01 on every row, so
readers that window on arrival time never match. ``schema.py`` now declares
``DEFAULT now64(6)``, and two operator-run files add the default on existing
clusters: ``_041`` for EU (all landing tables) and ``_042`` for US (only
``tracer_eval_logger``; PeerDB created the other US tables with a default).

The live tests run the US statement on the ClickHouse sidecar: the server
accepts the default-only form, keeps each column type, rewrites no part, and
only rows inserted after it get the arrival time.
"""

from __future__ import annotations

import os
import re
from contextlib import ExitStack
from pathlib import Path

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse import schema
from tracer.services.clickhouse.v2.apply_schema import discover_files
from tracer.services.clickhouse.v2.apply_schema_rewriter import (
    extract_table_name,
    rewrite_for_replicated,
    split_statements,
)

SCHEMA_DIR = Path(schema.__file__).resolve().parent / "v2" / "schema"
EU_FILE = "operator/_041_cdc_synced_at_default_eu.sql"
US_FILE = "operator/_042_cdc_synced_at_default_us.sql"
DEFAULT_COLUMN = "_peerdb_synced_at DateTime64(6) DEFAULT now64(6),"

# The landing tables PeerDB mirrors on hosted clusters (one mirror each).
EU_TABLES = (
    "tracer_eval_logger",
    "trace_annotation",
    "model_hub_score",
    "model_hub_dataset",
    "model_hub_column",
    "model_hub_row",
    "model_hub_cell",
    "simulate_test_execution",
    "simulate_call_execution",
    "usage_apicalllog",
    "simulate_scenarios",
    "simulate_agent_definition",
    "simulate_agent_version",
    "simulate_run_test",
    "model_hub_promptversion",
    "model_hub_prompttemplate",
    "model_hub_promptlabel",
)
US_TABLES = ("tracer_eval_logger",)


def _statement(table: str) -> str:
    return (
        f"ALTER TABLE default.{table} MODIFY COLUMN _peerdb_synced_at DEFAULT now64(6);"
    )


def _landing_ddl() -> dict[str, str]:
    """Every schema.py CDC landing CREATE, by table name."""
    ddl = {}
    for name, value in vars(schema).items():
        if not name.startswith("CDC_") or not isinstance(value, str):
            continue
        if "_peerdb_synced_at" not in value:
            continue
        match = re.search(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", value)
        assert match, name
        ddl[match.group(1)] = value
    return ddl


def test_every_landing_table_declares_the_synced_at_default():
    ddl = _landing_ddl()

    assert set(EU_TABLES) <= set(ddl)
    for table, create in ddl.items():
        declarations = re.findall(r"_peerdb_synced_at\s+DateTime64\(\d\)[^\n]*", create)
        assert declarations == [DEFAULT_COLUMN], table


@pytest.mark.parametrize(
    ("filename", "tables"), [(EU_FILE, EU_TABLES), (US_FILE, US_TABLES)]
)
def test_operator_file_sets_only_the_default(filename, tables):
    statements = split_statements((SCHEMA_DIR / filename).read_text())

    assert statements == [_statement(table) for table in tables]
    # Each statement is one the replicated apply rewrites with ON CLUSTER.
    assert all(extract_table_name(statement) for statement in statements)


def test_operator_files_stay_out_of_the_full_schema_glob():
    applied = {f.path.resolve() for f in discover_files(SCHEMA_DIR, None)}
    # ClickHouse init (docker-entrypoint-initdb.d) runs the top-level files of
    # the mounted schema directory, so the operator files must not be there.
    top_level = {p.name for p in SCHEMA_DIR.glob("*.sql")}

    for name in (EU_FILE, US_FILE):
        assert (SCHEMA_DIR / name).resolve() not in applied
        assert Path(name).name not in top_level
    (named,) = discover_files(SCHEMA_DIR, [US_FILE])
    assert named.path.resolve() == (SCHEMA_DIR / US_FILE).resolve()


def test_replicated_rewrite_adds_the_cluster_after_the_table():
    rewritten = rewrite_for_replicated(
        _statement("tracer_eval_logger"),
        table_name="default.tracer_eval_logger",
        cluster="c",
        zk_prefix="/clickhouse/tables",
    )

    assert rewritten == (
        "ALTER TABLE default.tracer_eval_logger ON CLUSTER 'c' MODIFY COLUMN "
        "_peerdb_synced_at DEFAULT now64(6);"
    )


@pytest.fixture
def ch():
    with ExitStack() as stack:
        try:
            database = stack.enter_context(_ch_test_owned_database("test_synced_at_"))
            client = stack.enter_context(_ch_test_native_client(database=database))
        except pytest.skip.Exception as exc:
            # The CI job names its sidecar, so a skip there would hide the check.
            if os.environ.get("GITHUB_ACTIONS") == "true":
                pytest.fail(f"ClickHouse sidecar required in CI: {exc}")
            raise
        yield client, database


@pytest.mark.integration
@pytest.mark.parametrize("precision", [6, 9])
def test_default_only_alter_on_the_server(ch, precision):
    client, database = ch
    client.execute(
        "CREATE TABLE tracer_eval_logger (id UInt32, "
        f"_peerdb_synced_at DateTime64({precision}), _peerdb_version Int64) "
        "ENGINE = ReplacingMergeTree(_peerdb_version) ORDER BY id"
    )
    insert = "INSERT INTO tracer_eval_logger (id, _peerdb_version) VALUES"
    client.execute(insert, [(1, 1)])

    (statement,) = split_statements((SCHEMA_DIR / US_FILE).read_text())
    client.execute(statement.replace("default.", f"{database}.", 1))
    client.execute(insert, [(2, 1)])

    column = client.execute(
        "SELECT type, default_kind, default_expression FROM system.columns "
        "WHERE database = %(db)s AND table = 'tracer_eval_logger' "
        "AND name = '_peerdb_synced_at'",
        {"db": database},
    )
    assert column == [(f"DateTime64({precision})", "DEFAULT", "now64(6)")]
    synced = dict(
        client.execute(
            "SELECT id, toUnixTimestamp(_peerdb_synced_at) FROM tracer_eval_logger"
        )
    )
    # The row that landed before keeps 1970; the row after gets its arrival time.
    assert synced[1] == 0
    assert synced[2] > 1_700_000_000
    mutations = client.execute(
        "SELECT count() FROM system.mutations WHERE database = %(db)s",
        {"db": database},
    )
    assert mutations == [(0,)]
