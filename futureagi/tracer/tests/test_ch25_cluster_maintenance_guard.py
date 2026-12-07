"""Every ClickHouse statement in management/backfill/maintenance code is classified.

A command either has a reviewed cluster form (each call site below says how it
behaves on a sharded cluster) or refuses cluster mode before connecting. A new
or changed call site, or a new ClickHouse-touching command, fails this test
until it is classified here. Offline (AST + recording doubles).
"""

from __future__ import annotations

import ast
import re
import sys
from collections import Counter
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from tracer.services.clickhouse.v2 import cluster_runtime as runtime
from tracer.services.clickhouse.v2.cluster_commands import UNSUPPORTED_IN_CLUSTER_MODE
from tracer.services.clickhouse.v2.cluster_schema import SHARD_KEYS

ROOT = Path(__file__).resolve().parents[2]
_ATTRS = {
    "command",
    "execute",
    "insert",
    "raw_insert",
    "insert_df",
    "query",
    "raw_query",
}
_NAMES = {"durable_insert", "durable_raw_insert", "durable_command"}
_SCOPE = re.compile(r"clickhouse|get_v2_config|ch_client", re.IGNORECASE)
_EXTRA = (
    "tracer/services/clickhouse/v2/backfill.py",
    "tracer/services/clickhouse/v2/validate.py",
    "tracer/services/clickhouse/v2/cluster_migrate.py",
    "tracer/services/clickhouse/v2/cluster_health.py",
)

# Classifications (what the statement does on a sharded cluster):
DURABLE = "write: durable_* helper (cluster durability settings per statement)"
ROUTED = "maintenance: cluster_runtime builder -> <table>_local / dictionary ON CLUSTER"
READ = "read: logical Distributed table or system metadata; no mutation"
PG = "PostgreSQL, not ClickHouse"
LOCAL = "process-local (not a database statement)"
SINGLE_NODE = "single-node branch only: cluster mode returns before it"
SOURCE = "migration source: SELECT only, readonly=2 enforced by the server"
HEALTH = "health/diagnosis read: single SELECT, readonly=2 enforced by the server"

INVENTORY = {
    "tracer/services/clickhouse/v2/backfill.py": {
        "<module>: sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))": LOCAL,
        "_upsert_checkpoint: durable_insert(ch_http, 'backfill_checkpoints')": DURABLE,
        "_completed_windows: ch_http.query(\"\\n        SELECT toString(project_id), hour_bucket\\n        FROM   backfill_checkpoints FINAL\\n        WHERE  status = 'completed'\\n    \")": READ,
        "_dead_letter_insert: durable_insert(ch_http, 'spans_v2_dead_letter')": DURABLE,
        "_pg_conn: conn.execute(\"SET TIME ZONE 'UTC'\")": PG,
        "_discover_windows: cur.execute(sql, params)": PG,
        "_stream_window: cur.execute(_WINDOW_FETCH_SQL, {'project_id': project_id, 'hour_start': hour_start, 'hour_end': hour_end, 'last_ts': last_ts, 'last_id': last_id, 'batch_size': batch_size})": PG,
        "_process_window: durable_insert(ch_bulk, 'spans')": DURABLE,
        "_cmd_status: ch_http.query('\\n        SELECT status, count(), sum(rows_in_pg), sum(rows_in_ch), sum(dead_letter_count)\\n        FROM   backfill_checkpoints FINAL\\n        GROUP  BY status\\n        ORDER  BY status\\n    ')": READ,
        "main: ch_http.command(optimize_statement('spans', database=args.ch_db, final=True, deduplicate=True))": ROUTED,
    },
    "tracer/management/commands/ch25_backfill_traces.py": {
        "Command.handle: durable_insert(client, 'traces')": DURABLE,
        "Command.handle: client.command(reload_dictionary_statement('trace_dict', database=database))": ROUTED,
        "Command.handle: client.command(mutation_statement('spans', 'MATERIALIZE COLUMN trace_name', database=database))": ROUTED,
        "Command.handle: client.query('SELECT count() FROM traces FINAL WHERE is_deleted = 0')": READ,
    },
    "tracer/management/commands/ch25_backfill_curated_dimensions.py": {
        "Command._backfill_end_users: durable_insert(client, 'end_users')": DURABLE,
        "Command._backfill_trace_sessions: durable_insert(client, 'trace_sessions')": DURABLE,
        "Command.handle: client.command(reload_dictionary_statement('end_users_dict', database=database))": ROUTED,
        "Command.handle: client.command(reload_dictionary_statement('trace_sessions_dict', database=database))": ROUTED,
        "Command.handle: client.query('SELECT count() FROM end_users FINAL WHERE is_deleted = 0')": READ,
        "Command.handle: client.query('SELECT count() FROM trace_sessions FINAL WHERE is_deleted = 0')": READ,
    },
    "tracer/management/commands/ch25_build_id_remap.py": {
        "Command._insert_batch: durable_insert(client, table)": DURABLE,
    },
    "tracer/management/commands/ch25_doctor.py": {
        "Command._clear_checkpoints: ch.command(mutation_statement('backfill_checkpoints', 'DELETE WHERE project_id = %(p)s AND toDate(hour_bucket) = toDate(%(d)s)', database=get_v2_config()['database']))": ROUTED,
    },
    "tfc/management/commands/bootstrap_install.py": {
        "property_catalog: admin.command(f'CREATE DATABASE IF NOT EXISTS `{target}`')": SINGLE_NODE,
        "property_catalog: catalog.command(statement)": SINGLE_NODE,
        "property_catalog: admin.query(validation.read_text().strip().rstrip(';'))": SINGLE_NODE,
        "property_catalog: admin.command(f'CREATE USER IF NOT EXISTS {user} {identified}')": SINGLE_NODE,
        "property_catalog: admin.command(f'ALTER USER {user} {identified}{extra}')": SINGLE_NODE,
        "property_catalog: admin.command(f'GRANT SELECT, INSERT ON `{target}`.{table} TO observed_catalog_writer')": SINGLE_NODE,
        "property_catalog: admin.command(f'GRANT SELECT ON `{target}`.{table} TO observed_catalog_reader')": SINGLE_NODE,
    },
    "tracer/services/clickhouse/v2/validate.py": {
        "<module>: sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))": LOCAL,
        "_pg_conn: conn.execute(\"SET TIME ZONE 'UTC'\")": PG,
        "layer_a_counts: cur.execute": PG,
        "layer_a_counts: ch.query": READ,
        "_sample_pg_ids: cur.execute": PG,
        "layer_b_deep_equal: cur.execute": PG,
        "layer_b_deep_equal: ch.query": READ,
        "layer_c_queries: cur.execute(pg_sql, {**q.pg_params, **pg_scope_params})": PG,
        "layer_c_queries: ch.query(ch_sql)": READ,
    },
    "tracer/services/clickhouse/v2/cluster_migrate.py": {
        "ReadOnlySource.query: self._client.query(sql)": SOURCE,
        "ReadOnlySource.raw_query: self._client.raw_query(sql)": SOURCE,
        "_columns: client.query": READ,
        "_target_defaults: target.query": READ,
        "_computed_columns: client.query": READ,
        "_distributed_source: source.query": SOURCE,
        "inspect_table: source.query": SOURCE,
        "build_plan: source.query": SOURCE,
        "fingerprint: client.query": READ,
        "discover: source.query(sql)": SOURCE,
        "reload_dictionaries: target.query": READ,
        "reload_dictionaries: target.command(sql)": ROUTED,
        "backfill: source.raw_query(sql, parameters)": SOURCE,
        "backfill: durable_raw_insert(target, f'{plan.target_database}.{spec.name}')": DURABLE,
        "outside_watermark: client.query": READ,
        "cluster_health: client.query": READ,
        "storage_incarnation: client.query": READ,
    },
    "tracer/management/commands/eval_sampling_overflow_audit.py": {
        "pg_snapshot: cursor.execute": PG,
        # Builds a SamplingQuery object; the reads go through stream_query.
        "preview_pair: subject.query": LOCAL,
        "namespace_statement: subject.query": LOCAL,
        "statement_sizes.query: subject.query": LOCAL,
        "slice_diagnostics: subject.query": LOCAL,
    },
    "tracer/services/clickhouse/v2/cluster_health.py": {
        "ReadOnlyHealthClient.query: self._client.query": HEALTH,
        "collect.rows: reader.query": HEALTH,
        "_collect_schema: reader.query": HEALTH,
        "diagnose_skew.query: reader.query": HEALTH,
        "diagnose_skew: reader.query": HEALTH,
    },
}
# Commands whose ClickHouse use is delegated or absent (no direct statements).
NO_DIRECT_STATEMENTS = {
    "tracer/management/commands/provision_sql_reader.py",
    "tracer/management/commands/provision_sql_service.py",
    "model_hub/management/commands/backfill_queue_item_source_preview.py",
    "model_hub/management/commands/backfill_score_tracer_project.py",  # read stream only
    "tracer/management/commands/ch25_backfill.py",  # runs backfill.py (inventoried)
    "tracer/management/commands/ch25_backfill_session_overlay.py",  # PostgreSQL only
    "tracer/management/commands/ch25_cluster_health.py",  # cluster_health.py
    "tracer/management/commands/ch25_cluster_migrate.py",  # cluster_migrate.py
    "tracer/management/commands/ch25_cluster_schema.py",  # cluster_apply (versioned DDL)
    "tracer/management/commands/ch25_validate.py",  # runs validate.py (inventoried)
}


def _command_module(name):
    (path,) = ROOT.glob(f"*/management/commands/{name}.py")
    return str(path.relative_to(ROOT))


# ch25_apply_schema predates this registry; it refuses cluster mode itself.
REFUSED = {_command_module(name) for name in UNSUPPORTED_IN_CLUSTER_MODE} | {
    "tracer/management/commands/ch25_apply_schema.py"
}
_DESTRUCTIVE = re.compile(
    r"^\s*f?['\"]\s*(OPTIMIZE|ALTER|TRUNCATE|DELETE|DROP|SYSTEM|RENAME|EXCHANGE|DETACH|ATTACH)\b",
    re.IGNORECASE,
)


def _sites(path: Path):
    tree = ast.parse(path.read_text())
    found = []

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                visit(child, [*scope, child.name])
                continue
            if isinstance(child, ast.Call):
                func = child.func
                if (isinstance(func, ast.Attribute) and func.attr in _ATTRS) or (
                    isinstance(func, ast.Name) and func.id in _NAMES
                ):
                    found.append((".".join(scope) or "<module>", func, child))
            visit(child, scope)

    visit(tree, [])
    return found


def _key(scope, func, call, inventory):
    full = f"{scope}: {ast.unparse(func)}({', '.join(ast.unparse(a) for a in call.args[:2])})"
    short = f"{scope}: {ast.unparse(func)}"
    # Long PostgreSQL/read statements are classified by scope + callee.
    return full if full in inventory or short not in inventory else short


def _scope():
    modules = {
        str(path.relative_to(ROOT))
        for path in ROOT.glob("*/management/commands/*.py")
        if path.name != "__init__.py" and _SCOPE.search(path.read_text())
    }
    return modules | set(_EXTRA)


def test_every_clickhouse_touching_module_is_classified():
    classified = set(INVENTORY) | NO_DIRECT_STATEMENTS | REFUSED
    assert sorted(_scope() - classified) == [], "classify the new ClickHouse module"
    assert sorted(classified - _scope()) == [], "stale classification"


@pytest.mark.parametrize("module", sorted(INVENTORY))
def test_every_statement_call_site_is_classified(module):
    inventory = INVENTORY[module]
    seen = Counter(
        _key(scope, func, call, inventory)
        for scope, func, call in _sites(ROOT / module)
    )
    unclassified = sorted(set(seen) - set(inventory))
    assert unclassified == [], f"unclassified ClickHouse statement(s) in {module}"
    assert sorted(set(inventory) - set(seen)) == [], "stale inventory entry"


@pytest.mark.parametrize("module", sorted(set(INVENTORY) | NO_DIRECT_STATEMENTS))
def test_cluster_aware_modules_never_send_raw_maintenance_sql_or_plain_inserts(module):
    for scope, func, call in _sites(ROOT / module):
        if not call.args:
            continue
        first = ast.unparse(call.args[0])
        if INVENTORY.get(module, {}).get(
            _key(scope, func, call, INVENTORY.get(module, {}))
        ) in {SINGLE_NODE, PG}:
            continue
        assert not _DESTRUCTIVE.match(first), (
            f"{module} {scope}: route through cluster_runtime"
        )
        if isinstance(func, ast.Attribute) and func.attr in {
            "insert",
            "raw_insert",
            "insert_df",
        }:
            assert ast.unparse(func) == "sys.path.insert", (
                f"{module} {scope}: use durable_insert"
            )


@pytest.mark.parametrize(
    "command,args",
    [
        ("ch25_cutover", ["--yes"]),
        ("ch25_remove_pg", []),
        ("recreate_clickhouse_mv", ["eval_metrics_hourly_mv", "--dry-run"]),
        ("backfill_eval_score", []),
        ("provision_grouping_features", ["--apply"]),
        ("convert_vector_table_to_replicated", ["--table", "syn"]),
        ("migrate_ch_vector_tables", []),
        ("migrate_legacy_default_tables_to_replicated", []),
        ("backfill_missing_kb_embeddings", []),
        ("gt_roundtrip_test", []),
        ("ch25_apply_schema", []),
    ],
)
def test_unsupported_commands_refuse_before_connecting(monkeypatch, command, args):
    import clickhouse_connect

    from tracer.services.clickhouse import client as legacy_client

    monkeypatch.setenv("CH_CLUSTER_ENABLED", "true")

    def connected(*a, **k):
        raise AssertionError("a ClickHouse connection was opened before the refusal")

    monkeypatch.setattr(clickhouse_connect, "get_client", connected)
    monkeypatch.setattr(legacy_client, "get_clickhouse_client", connected)
    monkeypatch.setattr(legacy_client.ClickHouseClient, "__init__", connected)
    with pytest.raises(CommandError, match="cluster"):
        call_command(command, *args)


# Repository-wide (not only management commands): Python code outside the
# cluster helpers must neither write a cluster table with a bare client insert
# nor embed maintenance/write SQL that names one. Each exemption says why it
# cannot run against a cluster database.
_CLUSTER_TABLES = frozenset(SHARD_KEYS)
_STATEMENT = re.compile(
    r"\b(INSERT\s+INTO|OPTIMIZE\s+TABLE|ALTER\s+TABLE|TRUNCATE(?:\s+TABLE)?|DELETE\s+FROM|"
    r"DROP\s+TABLE|RENAME\s+TABLE|EXCHANGE\s+TABLES)\s+(?:IF\s+EXISTS\s+)?"
    r"(?:`?[A-Za-z_][A-Za-z_0-9]*`?\.)?`?([A-Za-z_][A-Za-z_0-9]*)`?",
    re.IGNORECASE,
)
_WRITE_ATTRS = {"insert", "raw_insert", "insert_df", "insert_arrow"}
SQL_EXEMPT = {
    # get_backfill_statements(): legacy single-node PeerDB seed SQL with no
    # production caller; the cluster database is filled by ch25_cluster_migrate.
    ("tracer/services/clickhouse/schema.py", "INSERT INTO", "spans"),
    # SQL workbench capability corpus: statements the read-only workbench must
    # *reject*; they are inputs to its compiler, never executed as writes.
    ("scripts/sql_workbench/capability_check.py", "DROP TABLE", "spans"),
    ("scripts/sql_workbench/capability_check.py", "INSERT INTO", "spans"),
    # Benchmark seed for an owned, disposable single-node test database that
    # the script drops on exit; it never runs against a deployment.
    ("tracer/benchmarks/skills_cohort_summary_benchmark.py", "INSERT INTO", "spans"),
}


def _literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        # An interpolated value stands for an unknown identifier, so
        # f"OPTIMIZE TABLE {db}.spans" still names spans.
        return "".join(
            part.value if isinstance(part, ast.Constant) else "_interpolated_"
            for part in node.values
        )
    return None


def _documentation(tree):
    """Docstrings and argparse help texts: prose, never executed."""
    ids = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and _literal(body[0].value):
                ids.add(id(body[0].value))
        if isinstance(node, ast.keyword) and node.arg == "help":
            ids.update(id(child) for child in ast.walk(node.value))
        if isinstance(node, ast.JoinedStr):
            # Scanned once as the whole f-string, not again per fragment.
            ids.update(id(part) for part in node.values)
    return ids


def _production_modules():
    for path in sorted(ROOT.rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        parts = relative.split("/")
        if (
            {".venv", "node_modules", "tests", "migrations", "__pycache__"} & set(parts)
            or path.name.startswith("test_")
            or path.name == "conftest.py"
            or relative.startswith("ee/cloud/")
            or relative.startswith("tracer/services/clickhouse/v2/cluster_")
        ):
            continue
        yield relative, path


def cluster_table_violations():
    found = []
    for relative, path in _production_modules():
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        prose = _documentation(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _WRITE_ATTRS
                and node.args
            ):
                table = _literal(node.args[0])
                if table and table.split(".")[-1].strip("`") in _CLUSTER_TABLES:
                    found.append(
                        f"{relative}:{node.lineno}: bare {node.func.attr}({table!r})"
                    )
            if isinstance(node, ast.Constant | ast.JoinedStr) and id(node) not in prose:
                text = _literal(node)
                for match in _STATEMENT.finditer(text or ""):
                    verb = " ".join(match[1].upper().split())
                    if match[2] in _CLUSTER_TABLES and (
                        (relative, verb, match[2]) not in SQL_EXEMPT
                    ):
                        found.append(f"{relative}:{node.lineno}: {verb} {match[2]}")
    return found


def test_no_python_code_bypasses_the_cluster_write_and_maintenance_helpers():
    assert cluster_table_violations() == []


def test_repository_scan_detects_a_bare_write_and_raw_maintenance_sql(
    tmp_path, monkeypatch
):
    """The scan is not vacuous: a planted bare insert and raw OPTIMIZE are found."""
    module = tmp_path / "tracer" / "planted.py"
    module.parent.mkdir()
    module.write_text(
        '"""OPTIMIZE TABLE spans is fine inside a docstring."""\n'
        "def write(client):\n"
        "    client.insert('trace_sessions', [[1]], column_names=['x'])\n"
        "    client.command(f'OPTIMIZE TABLE {db}.spans FINAL')\n"
        "    client.command('ALTER TABLE traces DELETE WHERE 1')\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    assert cluster_table_violations() == [
        "tracer/planted.py:3: bare insert('trace_sessions')",
        "tracer/planted.py:4: OPTIMIZE TABLE spans",
        "tracer/planted.py:5: ALTER TABLE traces",
    ]


def test_registry_matches_the_refusing_commands():
    for module in REFUSED - {"tracer/management/commands/ch25_apply_schema.py"}:
        text = (ROOT / module).read_text()
        name = Path(module).stem
        assert f'refuse_command_in_cluster_mode("{name}")' in text, module


@pytest.mark.parametrize(
    "build,expected",
    [
        (
            lambda: runtime.optimize_statement(
                "spans", database="db1", deduplicate=True
            ),
            "OPTIMIZE TABLE db1.spans_local ON CLUSTER 'c1' FINAL DEDUPLICATE",
        ),
        (
            lambda: runtime.mutation_statement(
                "backfill_checkpoints", "DELETE WHERE 1", database="db1"
            ),
            "ALTER TABLE db1.backfill_checkpoints_local ON CLUSTER 'c1' DELETE WHERE 1",
        ),
        (
            lambda: runtime.reload_dictionary_statement("trace_dict", database="db1"),
            "SYSTEM RELOAD DICTIONARY ON CLUSTER 'c1' db1.trace_dict",
        ),
    ],
)
def test_cluster_maintenance_targets_physical_tables_on_every_node(
    monkeypatch, build, expected
):
    monkeypatch.setenv("CH_CLUSTER_ENABLED", "true")
    monkeypatch.setenv("CH_CLUSTER_NAME", "c1")
    assert build() == expected
    assert runtime.maintenance_settings(mutation=True)["mutations_sync"] == 2


def test_single_node_maintenance_statements_are_unchanged(monkeypatch):
    monkeypatch.delenv("CH_CLUSTER_ENABLED", raising=False)
    assert runtime.optimize_statement("spans", database="x", deduplicate=True) == (
        "OPTIMIZE TABLE spans FINAL DEDUPLICATE"
    )
    assert runtime.reload_dictionary_statement("trace_dict", database="x") == (
        "SYSTEM RELOAD DICTIONARY trace_dict"
    )
    assert runtime.mutation_statement(
        "spans", "MATERIALIZE COLUMN trace_name", database="x"
    ) == ("ALTER TABLE spans MATERIALIZE COLUMN trace_name")
    assert runtime.maintenance_settings({"mutations_sync": 2}, mutation=True) == {
        "mutations_sync": 2
    }


@pytest.mark.parametrize(
    "build",
    [
        lambda: runtime.optimize_statement("spans_local", database="db1"),
        lambda: runtime.optimize_statement("spans", database="default"),
        lambda: runtime.mutation_statement("spans", "DROP COLUMN x", database="db1"),
    ],
)
def test_cluster_maintenance_refuses_unreviewed_targets(monkeypatch, build):
    monkeypatch.setenv("CH_CLUSTER_ENABLED", "true")
    monkeypatch.setenv("CH_CLUSTER_NAME", "c1")
    with pytest.raises(runtime.ClusterModeError):
        build()
