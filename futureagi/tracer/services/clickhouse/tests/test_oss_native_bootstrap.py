"""Service-free native contracts. Metadata doubles are NOT CH runtime proof."""

from __future__ import annotations

import copy
import socket
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tracer.services.clickhouse import oss_cdc_bootstrap as cdc
from tracer.services.clickhouse import oss_native_bootstrap as native

DATABASE = "offline_native"
UPGRADE = "native:040_trajectory_store"
# Test-side sentinel naming the spans ALTER in fail_create/ignore_create.
UPGRADE_ALTER = "spans:040_alter"
# Independent copy of the six 040 spans columns (040_trajectory_items.sql).
TRAJECTORY_COLUMNS = (
    "input_item_hashes",
    "output_item_hashes",
    "tool_def_hashes",
    "item_scope_id",
    "payload_encoding",
    "payload_envelope",
)
DEFAULT_NAMES = (
    "traces end_users trace_sessions end_user_id_remap trace_session_id_remap "
    "trajectory_items "
    "trace_dict end_users_dict trace_sessions_dict spans spans_per_session "
    "spans_hourly_rollup trace_count_rollup spans_per_session_mv "
    "spans_hourly_rollup_mv trace_count_rollup_mv saved_tags"
).split()
# Independent expected aggregate result headers, not inferred by production code.
DT = "DateTime('UTC')"
DT64 = "DateTime64(6, 'UTC')"
COUNT = "AggregateFunction(count)"
SUM = "AggregateFunction(sum, Int64)"
QUANTILES = "AggregateFunction(quantilesTDigest(0.5, 0.95, 0.99), Int32)"
ERRORS = "AggregateFunction(countIf, UInt8)"
TOKENS = [
    (n, SUM) for n in ("total_tokens_sum", "prompt_tokens_sum", "completion_tokens_sum")
]
HEADERS = {
    "spans_per_session_mv": [
        ("project_id", "UUID"),
        ("trace_session_id", "Nullable(UUID)"),
        ("hour_first_seen", DT),
        ("span_count", COUNT),
        *TOKENS,
        ("cost_sum", "AggregateFunction(sum, Float64)"),
        ("latency_q", QUANTILES),
        ("first_seen", f"AggregateFunction(min, {DT64})"),
        ("last_seen", f"AggregateFunction(max, Nullable({DT64}))"),
        ("error_count", ERRORS),
    ],
    "spans_hourly_rollup_mv": [
        ("hour", DT),
        ("project_id", "UUID"),
        ("observation_type", "LowCardinality(String)"),
        ("model", "LowCardinality(String)"),
        ("provider", "LowCardinality(String)"),
        ("n", COUNT),
        ("error_count", ERRORS),
        *TOKENS,
        ("cost_sum", "AggregateFunction(sum, Float64)"),
        ("latency_q", QUANTILES),
    ],
    "trace_count_rollup_mv": [
        ("project_id", "UUID"),
        ("hour", DT),
        ("uniq_traces_state", "AggregateFunction(uniqExact, String)"),
    ],
    "dashboard_attr_rollup_mv": [
        ("project_id", "UUID"),
        ("hour", DT),
        ("attr_key", "String"),
        ("attr_value", "String"),
        ("n", COUNT),
        ("latency_sum", SUM),
    ],
}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    guards = []
    for owner, name in (
        (socket, "socket"),
        (socket, "create_connection"),
        (socket, "getaddrinfo"),
        (cdc.apply_schema.clickhouse_connect, "get_client"),
        (cdc.apply_schema, "main"),
        (cdc.apply_schema, "apply_file"),
        (Path, "glob"),
    ):
        guard = Mock(side_effect=AssertionError("external operation forbidden"))
        monkeypatch.setattr(owner, name, guard)
        guards.append(guard)
    yield
    for guard in guards:
        guard.assert_not_called()


class MemoryClient:
    """Mechanical metadata transport double; no SQL execution/CH canonicalizer."""

    def __init__(self, complete=False, **options):
        self.definitions = native.native_definitions(DATABASE, **options)
        self.tables, self.columns, self.data = {}, {}, {}
        self.events = []
        self.database, self.policy = DATABASE, True
        self.fail_query, self.fail_create, self.ignore_create = None, None, None
        self.rewrite_rows = lambda sql, rows: rows
        self.headers = copy.deepcopy(HEADERS)
        self.header_rows = []
        self.formatted = None
        if complete:
            for name, ddl in self.definitions.items():
                self.install(name, ddl)

    @property
    def writes(self):
        return [sql for kind, sql in self.events if kind == "command"]

    def install(self, name, ddl):
        if name.endswith("_dict"):
            row = ("Dictionary", "", "", "", "", ddl)
            cols = {}
        elif name.endswith("_mv"):
            row = ("MaterializedView", "", "", "", "", ddl)
            cols = {n: (t, "", "") for n, t in HEADERS[name]}
        else:
            parsed, _, clauses = cdc._table(ddl)
            row = (
                clauses["ENGINE"][0],
                " ".join(clauses["ENGINE"]),
                " ".join(cdc._key(clauses.get("PARTITION", ()))),
                " ".join(cdc._key(clauses["ORDER"])),
                " ".join(cdc._key(clauses.get("PRIMARY", clauses["ORDER"]))),
                ddl,
            )

            def _fmt(tokens):
                return " ".join(
                    f"`{token}`"
                    if "." in token
                    and len(token) > 1
                    and not token.startswith("'")
                    and not token.replace(".", "", 1).isdigit()
                    else token
                    for token in tokens
                )

            cols = {n: (_fmt(t), k, _fmt(e)) for n, (t, k, e) in parsed.items()}
        self.tables[name], self.columns[name] = row, cols
        self.data[name] = False

    def remove(self, name):
        del self.tables[name]
        del self.columns[name]

    def query(self, sql, parameters=None, settings=None):
        self.events.append(("query", sql))
        assert sql.startswith("SELECT ")
        assert settings == {"readonly": 1, "max_threads": 1, "max_execution_time": 5}
        if self.fail_query and self.fail_query in sql:
            raise RuntimeError("secret-password://sensitive-query-payload")
        if sql == "SELECT currentDatabase()":
            rows = [(self.database,)]
        elif "system.storage_policies" in sql:
            # ClickHouse lists one row per volume, not one per policy.
            rows = [("tiered",), ("tiered",)] if self.policy else []
            if sql.startswith("SELECT DISTINCT policy_name "):
                rows = list(dict.fromkeys(rows))
        elif "FROM system.tables" in sql:
            assert parameters == {
                "database": DATABASE,
                "names": tuple(self.definitions),
            }
            rows = [(n, *row) for n, row in self.tables.items()]
        elif (
            sql == "SELECT engine FROM system.databases WHERE name = currentDatabase()"
        ):
            # The Skills extension refuses a replicated or remote database.
            rows = [("Atomic",)]
        elif "FROM system.columns" in sql:
            rows = [
                (n, col, *shape)
                for n, cols in self.columns.items()
                for col, shape in cols.items()
            ]
        elif sql.startswith("SELECT 1 FROM "):
            name = sql.split()[3].split(".")[1]
            assert sql.endswith(" LIMIT 1")
            rows = [(1,)] if self.data[name] else []
        elif "formatQuerySingleLine" in sql:
            # Token spelling only; actual server parentheses/type semantics unproven.
            rows = (
                self.formatted
                if self.formatted is not None
                else [
                    tuple(
                        " ".join(cdc._tokens(parameters[key]))
                        for key in ("actual", "expected")
                    )
                ]
            )
        elif sql.startswith("SELECT * FROM (\n"):
            name = next(
                n
                for n, ddl in self.definitions.items()
                if n.endswith("_mv") and native._mv_select(ddl) in sql
            )
            header = self.headers[name]
            return SimpleNamespace(
                result_rows=self.header_rows,
                column_names=tuple(n for n, _ in header),
                column_types=tuple(SimpleNamespace(name=t) for _, t in header),
            )
        else:
            raise AssertionError("unexpected query")
        return SimpleNamespace(result_rows=self.rewrite_rows(sql, rows))

    def command(self, sql):
        self.events.append(("command", sql))
        if sql == native.native_upgrade_statements(DATABASE)["spans"]:
            # ADD COLUMN IF NOT EXISTS: only absent columns appear, in file order.
            assert "spans" in self.tables
            if self.fail_create == UPGRADE_ALTER:
                raise RuntimeError("secret-password://uncertain-write")
            if self.ignore_create != UPGRADE_ALTER:
                parsed, _, _ = cdc._table(self.definitions["spans"])
                for column in TRAJECTORY_COLUMNS:
                    if column not in self.columns["spans"]:
                        t, k, e = parsed[column]
                        self.columns["spans"][column] = (
                            " ".join(t),
                            k,
                            " ".join(e),
                        )
            return
        upgrade_stmts = native.native_spans_upgrade_statements(DATABASE)
        if sql in upgrade_stmts:
            assert "spans" in self.tables
            if sql == upgrade_stmts[1]:
                full_cols, _, _ = cdc._table(self.definitions["spans"])
                for col in ("environment", "release"):
                    t, k, e = full_cols[col]
                    self.columns["spans"][col] = (" ".join(t), k, " ".join(e))
            return
        name = next(n for n, ddl in self.definitions.items() if ddl == sql)
        assert sql.startswith(
            (
                "CREATE TABLE IF NOT EXISTS ",
                "CREATE DICTIONARY IF NOT EXISTS ",
                "CREATE MATERIALIZED VIEW IF NOT EXISTS ",
            )
        )
        assert name not in self.tables
        if name == self.fail_create:
            raise RuntimeError("secret-password://uncertain-write")
        if name != self.ignore_create:
            self.install(name, sql)


def test_default_manifest_final_fields_and_order():
    definitions = native.native_definitions(DATABASE)
    assert list(definitions) == DEFAULT_NAMES
    columns, indexes, clauses = cdc._table(definitions["spans"])
    assert columns["attributes_extra"] == (("String",), "DEFAULT", ("'{}'",))
    assert "attributes_extra String DEFAULT '{}' CODEC(ZSTD(3))" in definitions["spans"]
    assert columns["max_tokens"][0] == ("Nullable", "(", "Int32", ")")
    assert columns["_peerdb_is_deleted"] == (("UInt8",), "ALIAS", ("is_deleted",))
    assert columns["environment"][:2] == (
        ("LowCardinality", "(", "String", ")"),
        "DEFAULT",
    )
    assert columns["release"][:2] == (
        ("LowCardinality", "(", "String", ")"),
        "DEFAULT",
    )
    assert f"'{DATABASE}.trace_dict'" in definitions["spans"]
    assert set(indexes) >= {
        "idx_trace_name",
        "idx_attrs_str_values",
        "idx_attrs_num_values",
        "idx_attrs_str_ngram",
        "auto_minmax_index_created_at",
        "idx_environment",
        "idx_release",
    }
    assert "storage_policy" in clauses["SETTINGS"]
    for name in (
        "proj_metrics_hourly_by_project",
        "proj_metrics_hourly_by_obs_type",
        "proj_metrics_hourly_by_model",
        "proj_by_session",
        "proj_by_end_user",
    ):
        assert "PROJECTION " + name in definitions["spans"]
    for name, ddl in definitions.items():
        tokens = cdc._tokens(ddl)
        assert tokens[0] == "CREATE"
        assert not set(tokens) & {
            "ALTER",
            "DROP",
            "INSERT",
            "UPDATE",
            "DELETE",
            "POPULATE",
            "TTL",
            "REPLACE",
        }
        assert f"{DATABASE}.{name}" in ddl
    assert "String DEFAULT '{}'" in definitions["spans"]


@pytest.mark.parametrize(
    "options,extra",
    [
        ({"include_backfill": True}, {"spans_v2_dead_letter", "backfill_checkpoints"}),
        (
            {"include_dashboard_rollup": True},
            {"dashboard_attr_rollup", "dashboard_attr_rollup_mv"},
        ),
    ],
)
def test_explicit_optional_paths(options, extra):
    definitions = native.native_definitions(DATABASE, **options)
    assert set(definitions) == set(DEFAULT_NAMES) | extra
    assert (
        not {
            "schema_versions",
            "tracer_eval_logger_v2",
            "eval_per_config",
            "span_user_rollup",
        }
        & definitions.keys()
    )
    client = MemoryClient(**options)
    assert set(native.bootstrap_native(client, database=DATABASE, **options)) == set(
        definitions
    )


def test_fresh_then_retained_complete_is_zero_writes():
    client = MemoryClient()
    assert native.inspect_native(client, database=DATABASE) == tuple(DEFAULT_NAMES)
    assert not client.writes
    assert native.bootstrap_native(client, database=DATABASE) == tuple(DEFAULT_NAMES)
    assert len(client.writes) == len(DEFAULT_NAMES)
    before = (
        copy.deepcopy(client.tables),
        copy.deepcopy(client.columns),
        list(client.writes),
    )
    client.data["spans"] = True
    assert native.bootstrap_native(client, database=DATABASE) == ()
    assert before == (client.tables, client.columns, client.writes)


@pytest.mark.parametrize("name", DEFAULT_NAMES)
def test_each_existing_object_is_inspect_only(name):
    client = MemoryClient(complete=True)
    before = copy.deepcopy(client.tables[name])
    assert native.inspect_native(client, database=DATABASE) == ()
    assert client.tables[name] == before and not client.writes


def test_retained_pre_039_spans_with_028_defaults_is_inspect_only():
    # A spans table bootstrapped before 039 keeps the 028 constant defaults:
    # nothing on the native path ALTERs it, so the upgrade Job must accept it.
    client = MemoryClient(complete=True)
    client.columns["spans"]["environment"] = (
        "LowCardinality(String)",
        "DEFAULT",
        "'default'",
    )
    client.columns["spans"]["release"] = ("LowCardinality(String)", "DEFAULT", "''")
    client.data["spans"] = True
    assert native.inspect_native(client, database=DATABASE) == ()
    assert native.bootstrap_native(client, database=DATABASE) == ()
    assert not client.writes


def test_retained_pre_028_spans_upgrades_environment_and_release_with_039():
    client = MemoryClient(complete=True)
    del client.columns["spans"]["environment"]
    del client.columns["spans"]["release"]
    client.data["spans"] = True

    assert native.inspect_native(client, database=DATABASE) == (
        "spans.environment",
        "spans.release",
    )
    assert not client.writes

    created = native.bootstrap_native(client, database=DATABASE)
    assert created == ("spans.environment", "spans.release")
    assert client.writes == list(native.native_spans_upgrade_statements(DATABASE))
    assert native.inspect_native(client, database=DATABASE) == ()
    assert native.bootstrap_native(client, database=DATABASE) == ()
    assert len(client.writes) == 4


@pytest.mark.parametrize(
    "column,shape",
    [
        ("environment", ("LowCardinality(String)", "DEFAULT", "'prod'")),
        ("environment", ("String", "DEFAULT", "'default'")),
        ("environment", ("LowCardinality(String)", "MATERIALIZED", "'default'")),
        ("release", ("LowCardinality(String)", "DEFAULT", "'default'")),
        ("release", ("LowCardinality(String)", "", "")),
    ],
)
def test_other_environment_release_shapes_still_fail_inspection(column, shape):
    client = MemoryClient(complete=True)
    client.columns["spans"][column] = shape
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


@pytest.mark.parametrize(
    "missing",
    ["spans_per_session_mv", "trace_count_rollup", "end_user_id_remap", "traces"],
)
def test_missing_prerequisites_over_retained_spans_fail_before_any_write(missing):
    client = MemoryClient(complete=True)
    client.remove(missing)
    client.data["spans"] = True
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_incomplete_layout_with_curated_history_also_refuses():
    client = MemoryClient()
    client.install("traces", client.definitions["traces"])
    client.data["traces"] = True
    with pytest.raises(native.NativeBootstrapError, match="retained rows"):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_empty_partial_prefix_can_be_explicitly_resumed():
    client = MemoryClient()
    for name in DEFAULT_NAMES[:9]:
        client.install(name, client.definitions[name])
    assert native.bootstrap_native(client, database=DATABASE) == tuple(
        DEFAULT_NAMES[9:]
    )
    assert len(client.writes) == 8


def test_missing_saved_tags_alone_is_added_over_retained_rows():
    client = MemoryClient(complete=True)
    client.remove("saved_tags")
    client.data["spans"] = True
    assert native.bootstrap_native(client, database=DATABASE) == ("saved_tags",)
    assert len(client.writes) == 1


@pytest.mark.parametrize("other", ["trace_count_rollup_mv", "end_users_dict"])
def test_missing_saved_tags_with_another_object_over_retained_rows_refuses(other):
    # The exemption covers the additive tables only: any other missing object
    # still makes the layout partial, and retained rows refuse it.
    client = MemoryClient(complete=True)
    client.remove("saved_tags")
    client.remove(other)
    client.data["spans"] = True
    with pytest.raises(native.NativeBootstrapError, match="retained rows"):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_additive_exemption_keeps_both_040_and_041_tables():
    # A merge with the 040 bootstrap upgrade must keep both exemptions, or a
    # retained install with 040 and 041 both pending is refused.
    assert native._ADDITIVE == frozenset({"trajectory_items", "saved_tags"})


@pytest.mark.parametrize("field,value", [(0, "String"), (1, "DEFAULT"), (2, "'wrong'")])
def test_late_existing_column_mismatch_prevents_earlier_creates(field, value):
    client = MemoryClient()
    client.install("trace_count_rollup", client.definitions["trace_count_rollup"])
    shape = list(client.columns["trace_count_rollup"]["project_id"])
    shape[field] = value
    client.columns["trace_count_rollup"]["project_id"] = tuple(shape)
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


@pytest.mark.parametrize(
    "field,value",
    [
        (0, "MergeTree"),
        (1, "ReplacingMergeTree(other)"),
        (2, "project_id"),
        (3, "id"),
        (4, "id"),
    ],
)
def test_existing_engine_and_keys_are_not_repaired(field, value):
    client = MemoryClient(complete=True)
    row = list(client.tables["traces"])
    row[field] = value
    client.tables["traces"] = tuple(row)
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


@pytest.mark.parametrize(
    "name,old,new",
    [
        ("trace_dict", "TABLE 'traces'", "TABLE 'tracer_trace'"),
        ("trace_dict", "TABLE 'traces'", "DB 'foreign' TABLE 'traces'"),
        ("spans", f"'{DATABASE}.trace_dict'", "'foreign.trace_dict'"),
        ("traces", f"{DATABASE}.traces", "foreign.traces"),
        (
            "trace_count_rollup_mv",
            f"TO {DATABASE}.trace_count_rollup",
            "TO foreign.trace_count_rollup",
        ),
        ("trace_count_rollup_mv", f"FROM {DATABASE}.spans", "FROM foreign.spans"),
        ("trace_count_rollup_mv", "is_deleted = 0", "is_deleted = 1"),
        ("traces", "SETTINGS", "TTL created_at + INTERVAL 1 DAY DELETE SETTINGS"),
    ],
)
def test_one_sided_physical_drift_fails(name, old, new):
    client = MemoryClient(complete=True)
    ddl = client.tables[name][-1]
    assert old in ddl
    client.install(name, ddl.replace(old, new))
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


@pytest.mark.parametrize(
    "bad", ["", "system", "INFORMATION_SCHEMA", "foreign.db", "db;DROP", "a'", 5, None]
)
def test_bad_target_fails_without_any_client_call(bad):
    client = MemoryClient()
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=bad)
    assert not client.events


@pytest.mark.parametrize("option", ["include_backfill", "include_dashboard_rollup"])
@pytest.mark.parametrize("value", ["true", 1, None])
def test_options_are_actual_booleans(option, value):
    with pytest.raises(native.NativeBootstrapError):
        native.native_definitions(DATABASE, **{option: value})


@pytest.mark.parametrize(
    "attribute,value", [("database", "foreign"), ("policy", False)]
)
def test_target_and_policy_preflight(attribute, value):
    client = MemoryClient()
    setattr(client, attribute, value)
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_multi_volume_policy_is_a_single_required_policy():
    client = MemoryClient()
    assert native.inspect_native(client, database=DATABASE) == tuple(DEFAULT_NAMES)
    assert not client.writes
    policy_reads = [
        sql for kind, sql in client.events if "system.storage_policies" in sql
    ]
    assert policy_reads == [
        "SELECT DISTINCT policy_name FROM system.storage_policies WHERE policy_name = 'tiered'"
    ]


@pytest.mark.parametrize(
    "query",
    [
        "currentDatabase",
        "system.storage_policies",
        "system.tables",
        "system.columns",
        "SELECT 1 FROM",
        "SELECT * FROM",
    ],
)
def test_failed_read_is_terminal_and_redacted(query):
    client = MemoryClient(complete=True)
    client.remove("trace_count_rollup_mv")
    client.fail_query = query
    with pytest.raises(native.NativeBootstrapError) as exc:
        native.bootstrap_native(client, database=DATABASE)
    assert "secret-password" not in "".join(traceback.format_exception(exc.value))
    assert not client.writes


@pytest.mark.parametrize(
    "malformed", [None, {}, [None], [("bad",)], [("x",) * 7], "raw-secret"]
)
def test_malformed_table_inventory_never_becomes_empty(malformed):
    client = MemoryClient()
    client.rewrite_rows = lambda sql, rows: (
        malformed if "FROM system.tables" in sql else rows
    )
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


@pytest.mark.parametrize("query", ["system.tables", "system.columns"])
def test_duplicate_metadata_rejected(query):
    client = MemoryClient(complete=True)
    client.rewrite_rows = lambda sql, rows: rows + rows[:1] if query in sql else rows
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


@pytest.mark.parametrize("mutation", ["type", "name", "duplicate", "empty", "rows"])
def test_actual_select_header_negative_before_missing_mv_write(mutation):
    client = MemoryClient(complete=True)
    client.remove("trace_count_rollup_mv")
    header = client.headers["trace_count_rollup_mv"]
    if mutation == "type":
        header[-1] = (header[-1][0], "AggregateFunction(uniq, String)")
    elif mutation == "name":
        header[-1] = ("wrong", header[-1][1])
    elif mutation == "duplicate":
        header.append(header[0])
    elif mutation == "empty":
        header.clear()
    else:
        client.header_rows = [(1,)]
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_stored_mv_output_metadata_must_match_inferred_header():
    client = MemoryClient(complete=True)
    client.columns["trace_count_rollup_mv"]["project_id"] = ("String", "", "")
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [("same",)],
        [("same", "same", "extra")],
        [(None, None)],
        [("a", "b")],
        [("", "")],
    ],
)
def test_malformed_or_different_formatter_result(rows):
    client = MemoryClient(complete=True)
    row = client.tables["trace_count_rollup_mv"]
    client.tables["trace_count_rollup_mv"] = (
        *row[:-1],
        row[-1].replace("is_deleted = 0", "(is_deleted = 0)"),
    )
    client.formatted = rows
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_uncertain_create_stops_without_retry_or_cleanup():
    client = MemoryClient()
    client.fail_create = "trace_dict"
    with pytest.raises(
        native.NativeBootstrapError, match="partial state retained, no retry"
    ) as exc:
        native.bootstrap_native(client, database=DATABASE)
    assert len(client.writes) == 7
    assert set(client.tables) == set(DEFAULT_NAMES[:6])
    assert "secret-password" not in "".join(traceback.format_exception(exc.value))


def test_silent_create_failure_is_not_success_or_replayed():
    client = MemoryClient()
    client.ignore_create = "trace_count_rollup_mv"
    with pytest.raises(native.NativeBootstrapError, match="postflight incomplete"):
        native.bootstrap_native(client, database=DATABASE)
    assert len(client.writes) == len(DEFAULT_NAMES)


@pytest.mark.parametrize(
    "replacement",
    ["DROP TABLE traces;\n", "CREATE TABLE IF NOT EXISTS foreign (x UInt8);\n"],
)
def test_fixed_file_selector_rejects_changed_statement_before_calls(
    monkeypatch, replacement
):
    client = MemoryClient()
    read_text = Path.read_text

    def changed(path, *args, **kwargs):
        return (
            replacement
            if path.name == "015_traces_and_trace_dict.sql"
            else read_text(path, *args, **kwargs)
        )

    monkeypatch.setattr(Path, "read_text", changed)
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.events


def test_retained_performance_differences_are_not_silently_repaired():
    # This core's existing-table gate is functional, not codec/projection parity.
    client = MemoryClient(complete=True)
    row = client.tables["traces"]
    client.tables["traces"] = (
        *row[:-1],
        row[-1].replace("CODEC(ZSTD(3))", "CODEC(LZ4)"),
    )
    assert native.bootstrap_native(client, database=DATABASE) == ()
    assert not client.writes


def test_qualification_preserves_quoted_literals_and_identifiers():
    raw = "SELECT 'FROM spans', `FROM spans`, 'NULL', 'a;--b' FROM spans WHERE x = 'TO target';"
    assert native._qualify_reference(raw, "FROM", "spans", DATABASE) == raw.replace(
        " FROM spans WHERE", f" FROM {DATABASE}.spans WHERE"
    )
    assert (
        native._clean("SELECT '--no', '/*no*/', `a.b` -- comment\nFROM spans;")
        == "SELECT '--no', '/*no*/', `a.b` \n\nFROM spans;"
    )


@pytest.mark.parametrize(
    "source", ["foreign.spans", "spans.foreign", "other", "`spans`"]
)
def test_fixed_reference_rejects_unknown_or_already_qualified_source(source):
    with pytest.raises(native.NativeBootstrapError):
        native._qualify_reference(
            f"SELECT 'FROM spans' FROM {source};", "FROM", "spans", DATABASE
        )


def test_mv_formatter_transport_exception_redacted_without_executing_stored_sql():
    client = MemoryClient(complete=True)
    row = client.tables["trace_count_rollup_mv"]
    client.tables["trace_count_rollup_mv"] = (
        *row[:-1],
        row[-1].replace("is_deleted = 0", "(is_deleted = 0)"),
    )
    client.fail_query = "formatQuerySingleLine"
    with pytest.raises(native.NativeBootstrapError) as exc:
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes
    assert "secret-password" not in "".join(traceback.format_exception(exc.value))
    assert not any(
        "FROM (" in sql and "(is_deleted = 0)" in sql for _, sql in client.events
    )


def test_formatter_success_still_requires_exact_mv_header():
    client = MemoryClient(complete=True)
    row = client.tables["trace_count_rollup_mv"]
    client.tables["trace_count_rollup_mv"] = (
        *row[:-1],
        row[-1].replace("is_deleted = 0", "(is_deleted = 0)"),
    )
    client.formatted = [("same normalized SELECT", "same normalized SELECT")]
    assert native.inspect_native(client, database=DATABASE) == ()
    client.columns["trace_count_rollup_mv"]["project_id"] = (
        "UUID",
        "DEFAULT",
        "generateUUIDv4()",
    )
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_missing_existing_column_and_extra_metadata_are_rejected():
    client = MemoryClient(complete=True)
    del client.columns["traces"]["id"]
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_silent_late_corruption_fails_postflight_without_retry():
    client = MemoryClient()
    command = client.command

    def corrupt(sql):
        command(sql)
        if sql == client.definitions["trace_count_rollup_mv"]:
            client.columns["traces"]["id"] = ("String", "", "")

    client.command = corrupt
    with pytest.raises(native.NativeBootstrapError, match="traces: incompatible"):
        native.bootstrap_native(client, database=DATABASE)
    assert len(client.writes) == len(DEFAULT_NAMES)


def test_late_incompatible_object_precedes_any_retained_row_scan():
    client = MemoryClient(complete=True)
    client.remove("trace_count_rollup_mv")
    client.columns["trace_count_rollup"]["project_id"] = ("String", "", "")
    with pytest.raises(native.NativeBootstrapError):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes
    assert not any(sql.startswith("SELECT 1 FROM") for _, sql in client.events)


def test_expected_aggregate_state_types_are_independent_of_declaration_generation():
    definitions = native.native_definitions(DATABASE)
    for name in ("spans_per_session", "spans_hourly_rollup", "trace_count_rollup"):
        columns = cdc._table(definitions[name])[0]
        assert {n: shape[0] for n, shape in columns.items()} == {
            n: cdc._tokens(
                "UUID" if name == "spans_per_session" and n == "trace_session_id" else t
            )
            for n, t in HEADERS[name + "_mv"]
        }


def test_null_filtered_session_key_preserves_real_nullable_select_header():
    client = MemoryClient()
    assert native.bootstrap_native(client, database=DATABASE) == tuple(DEFAULT_NAMES)
    assert (
        client.columns["spans_per_session_mv"]["trace_session_id"][0]
        == "Nullable(UUID)"
    )
    assert cdc._tokens(client.columns["spans_per_session"]["trace_session_id"][0]) == (
        "UUID",
    )


def test_nullable_session_key_without_fixed_nonnull_predicate_is_rejected(monkeypatch):
    original = native._mv_select
    monkeypatch.setattr(
        native,
        "_mv_select",
        lambda sql: original(sql).replace("AND trace_session_id IS NOT NULL", ""),
    )
    client = MemoryClient()
    with pytest.raises(native.NativeBootstrapError, match="inferred aggregate header"):
        native.bootstrap_native(client, database=DATABASE)
    assert list(client.tables) == DEFAULT_NAMES[:10]


@pytest.mark.parametrize("column", ["project_id", "span_count", "total_tokens_sum"])
def test_other_nullable_inputs_are_not_permitted_by_session_identity_exception(column):
    client = MemoryClient()
    client.headers["spans_per_session_mv"] = [
        (n, f"Nullable({t})" if n == column else t)
        for n, t in client.headers["spans_per_session_mv"]
    ]
    with pytest.raises(native.NativeBootstrapError, match="inferred aggregate header"):
        native.bootstrap_native(client, database=DATABASE)
    assert list(client.tables) == DEFAULT_NAMES[:10]


def test_fresh_header_mismatch_after_spans_stops_before_rollup_or_mv_create():
    client = MemoryClient()
    client.headers["trace_count_rollup_mv"][-1] = (
        "uniq_traces_state",
        "AggregateFunction(uniq, String)",
    )
    with pytest.raises(native.NativeBootstrapError, match="inferred aggregate header"):
        native.bootstrap_native(client, database=DATABASE)
    assert list(client.tables) == DEFAULT_NAMES[:10]
    assert len(client.writes) == 10
    assert not any("CREATE MATERIALIZED VIEW" in sql for sql in client.writes)
    assert not any(
        name in client.tables
        for name in ("spans_per_session", "spans_hourly_rollup", "trace_count_rollup")
    )


def test_invisible_spans_create_does_not_allow_dependents_or_retry():
    client = MemoryClient()
    client.ignore_create = "spans"
    with pytest.raises(native.NativeBootstrapError, match="spans CREATE not visible"):
        native.bootstrap_native(client, database=DATABASE)
    assert len(client.writes) == 10
    assert not any("CREATE MATERIALIZED VIEW" in sql for sql in client.writes)


def test_all_optional_fresh_tables_have_final_no_ttl_but_retained_ttl_is_untouched():
    client = MemoryClient(include_backfill=True, include_dashboard_rollup=True)
    for name, ddl in client.definitions.items():
        if not name.endswith(("_dict", "_mv")):
            assert "TTL" not in cdc._table(ddl)[2]
    assert (
        len(
            native.bootstrap_native(
                client,
                database=DATABASE,
                include_backfill=True,
                include_dashboard_rollup=True,
            )
        )
        == len(DEFAULT_NAMES) + 4
    )
    row = client.tables["spans_v2_dead_letter"]
    client.tables["spans_v2_dead_letter"] = (
        *row[:-1],
        row[-1].replace(
            "SETTINGS", "TTL attempted_at + INTERVAL 30 DAY DELETE SETTINGS"
        ),
    )
    before = copy.deepcopy(client.tables), list(client.writes)
    with pytest.raises(
        native.NativeBootstrapError, match="spans_v2_dead_letter: incompatible"
    ):
        native.bootstrap_native(
            client,
            database=DATABASE,
            include_backfill=True,
            include_dashboard_rollup=True,
        )
    assert (client.tables, client.writes) == before


def test_current_fact_opt_in_adds_only_packaged_immutable_tables():
    client = MemoryClient(include_current_lists=True)
    created = native.bootstrap_native(
        client, database=DATABASE, include_current_lists=True
    )
    assert set(created) == set(DEFAULT_NAMES) | {
        "list_current_root_facts",
        "list_current_members",
        "list_current_user_activity",
    }
    for name in (
        "list_current_root_facts",
        "list_current_members",
        "list_current_user_activity",
    ):
        ddl = client.definitions[name]
        assert "ReplacingMergeTree(_version)" in ddl
        assert "generation, attempt_id" in ddl
        assert "TTL" not in cdc._table(ddl)[2]
    assert (
        native.inspect_native(client, database=DATABASE, include_current_lists=True)
        == ()
    )


@pytest.mark.parametrize("value", [1, "true", None])
def test_current_fact_bootstrap_option_requires_explicit_boolean(value):
    with pytest.raises(native.NativeBootstrapError):
        native.native_definitions(DATABASE, include_current_lists=value)


def test_native_table_contract_errors_preserve_column_names_without_defaults():
    client = MemoryClient(complete=True)
    client.columns["spans"]["latency_ms"] = (
        "Int32",
        "DEFAULT",
        "'secret-default-value'",
    )
    with pytest.raises(native.NativeBootstrapError) as caught:
        native.bootstrap_native(client, database=DATABASE)
    message = str(caught.value)
    assert "spans: incompatible native table contract" in message
    assert "spans.latency_ms" in message
    assert "secret-default-value" not in message

    client2 = MemoryClient(complete=True)
    client2.columns["spans"]["extra_unexpected_col"] = ("String", "", "")
    with pytest.raises(native.NativeBootstrapError) as caught2:
        native.bootstrap_native(client2, database=DATABASE)
    message2 = str(caught2.value)
    assert "spans: incompatible native table contract" in message2
    assert "extra_unexpected_col" in message2


def _pre040_client(*, rows=True, keep=()):
    """A retained layout as the previous release left it: no trajectory_items
    and spans without the 040 columns (``keep`` leaves a hand-applied subset).
    """
    client = MemoryClient(complete=True)
    client.remove("trajectory_items")
    for column in TRAJECTORY_COLUMNS:
        if column not in keep:
            del client.columns["spans"][column]
    if rows:
        client.data["spans"] = client.data["traces"] = True
    return client


def _pre040_spans_ddl(client):
    """The spans CREATE of the previous release: the same declarations
    without the six 040 columns (that release's inspection contract)."""
    head, entries, tail = native._table_parts(client.definitions["spans"])
    entries = [e for e in entries if cdc._tokens(e)[0] not in TRAJECTORY_COLUMNS]
    assert len(entries) == len(native._table_parts(client.definitions["spans"])[1]) - 6
    return head + "(\n" + ",\n".join(entries) + "\n)" + tail


def _040_columns(client):
    return {c: client.columns["spans"][c] for c in TRAJECTORY_COLUMNS}


def test_fresh_install_includes_040():
    definitions = native.native_definitions(DATABASE)
    upgrade = native.native_upgrade_statements(DATABASE)
    assert native.NATIVE_040_UPGRADE == UPGRADE
    assert native.NATIVE_UPGRADES == (UPGRADE,)
    assert definitions["trajectory_items"] == upgrade["trajectory_items"]
    assert definitions["trajectory_items"].startswith(
        f"CREATE TABLE IF NOT EXISTS {DATABASE}.trajectory_items\n"
    )
    columns, _, clauses = cdc._table(definitions["spans"])
    # Fresh spans carry exactly the packaged 040 declarations, codec included.
    packaged = (
        native.Path(native.__file__).with_name("v2")
        / "schema"
        / "040_trajectory_items.sql"
    ).read_text()
    for column in TRAJECTORY_COLUMNS:
        line = next(
            line.strip().removesuffix(",").removesuffix(";")
            for line in packaged.splitlines()
            if f"IF NOT EXISTS {column} " in line
        )
        declaration = " ".join(line.split()[6:])
        assert f"{column} {declaration}" in " ".join(definitions["spans"].split())
        assert columns[column] == cdc._column(cdc._tokens(declaration))
    assert "TTL" not in clauses
    client = MemoryClient()
    assert native.bootstrap_native(client, database=DATABASE) == tuple(DEFAULT_NAMES)
    assert not any(sql.startswith("ALTER") for sql in client.writes)
    assert native.inspect_native(client, database=DATABASE) == ()


def test_upgrade_statements_are_the_packaged_040_text():
    upgrade = native.native_upgrade_statements(DATABASE)
    assert list(upgrade) == ["trajectory_items", "spans"]
    alter = upgrade["spans"]
    assert alter.startswith(f"ALTER TABLE {DATABASE}.spans\n")
    groups = cdc._groups(cdc._tokens(alter)[5:])
    assert [g[:6] for g in groups] == [
        ("ADD", "COLUMN", "IF", "NOT", "EXISTS", column)
        for column in TRAJECTORY_COLUMNS
    ]
    assert not {"DROP", "MODIFY", "UPDATE", "DELETE", "MATERIALIZE"} & set(
        cdc._tokens(alter)
    )
    for bad in ("", "system", "a.b", None):
        with pytest.raises(native.NativeBootstrapError):
            native.native_upgrade_statements(bad)


def test_retained_pre040_plans_exactly_create_then_alter():
    client = _pre040_client()
    # The previous release's strict inspector accepts this layout as is.
    cdc._check_table(
        "spans",
        client.tables["spans"],
        client.columns["spans"],
        {},
        _pre040_spans_ddl(client),
        database=DATABASE,
        native=True,
    )
    assert native.inspect_native(client, database=DATABASE) == (UPGRADE,)
    assert not client.writes
    upgrade = native.native_upgrade_statements(DATABASE)
    assert native.bootstrap_native(client, database=DATABASE) == (UPGRADE,)
    assert client.writes == [upgrade["trajectory_items"], upgrade["spans"]]
    assert "trajectory_items" in client.tables
    parsed, _, _ = cdc._table(client.definitions["spans"])
    assert _040_columns(client) == {
        c: (" ".join(parsed[c][0]), parsed[c][1], " ".join(parsed[c][2]))
        for c in TRAJECTORY_COLUMNS
    }
    # Retained rows were never read to plan the upgrade (no incomplete-layout
    # refusal: trajectory_items is the only exempt object).
    assert not any(sql.startswith("SELECT 1 FROM ") for kind, sql in client.events)


def test_retained_pre_028_spans_runs_039_then_040():
    # A retained spans from before 028 lacks environment/release and the six
    # 040 columns: the packaged 039 statements run first, then 040, once.
    client = _pre040_client()
    del client.columns["spans"]["environment"]
    del client.columns["spans"]["release"]
    names = ("spans.environment", "spans.release", UPGRADE)
    assert native.inspect_native(client, database=DATABASE) == names
    assert not client.writes
    upgrade = native.native_upgrade_statements(DATABASE)
    assert native.bootstrap_native(client, database=DATABASE) == names
    assert client.writes == [
        *native.native_spans_upgrade_statements(DATABASE),
        upgrade["trajectory_items"],
        upgrade["spans"],
    ]
    assert native.inspect_native(client, database=DATABASE) == ()
    assert native.bootstrap_native(client, database=DATABASE) == ()
    assert len(client.writes) == 6


def test_second_run_is_noop():
    client = _pre040_client()
    native.bootstrap_native(client, database=DATABASE)
    before = (copy.deepcopy(client.tables), copy.deepcopy(client.columns))
    writes = list(client.writes)
    assert native.inspect_native(client, database=DATABASE) == ()
    assert native.bootstrap_native(client, database=DATABASE) == ()
    assert client.writes == writes
    assert before == (client.tables, client.columns)
    # The previous release's strict spans inspector, with its own pre-040
    # spans contract, accepts the result (a downgrade still boots).
    cdc._check_table(
        "spans",
        client.tables["spans"],
        client.columns["spans"],
        {},
        _pre040_spans_ddl(client),
        database=DATABASE,
        native=True,
    )


@pytest.mark.parametrize(
    "keep",
    [TRAJECTORY_COLUMNS[:1], TRAJECTORY_COLUMNS[:3], TRAJECTORY_COLUMNS[:5]],
    ids=["one", "three", "five"],
)
@pytest.mark.parametrize("table", [True, False], ids=["items", "no-items"])
def test_partial_exact_subset_resumes_in_r2(keep, table):
    client = _pre040_client(keep=keep)
    if table:
        client.install("trajectory_items", client.definitions["trajectory_items"])
    upgrade = native.native_upgrade_statements(DATABASE)
    assert native.inspect_native(client, database=DATABASE) == (UPGRADE,)
    assert native.bootstrap_native(client, database=DATABASE) == (UPGRADE,)
    expected = ([] if table else [upgrade["trajectory_items"]]) + [upgrade["spans"]]
    assert client.writes == expected
    assert set(client.columns["spans"]) >= set(TRAJECTORY_COLUMNS)
    assert native.inspect_native(client, database=DATABASE) == ()
    # The strict shared inspector still refuses a partial set (CDC phase and
    # the outbox health check), so only this preflight can resume it.
    partial = _pre040_client(keep=keep)
    with pytest.raises(cdc.BootstrapError, match="partial 040"):
        cdc._check_table(
            "spans",
            partial.tables["spans"],
            partial.columns["spans"],
            {},
            _pre040_spans_ddl(partial),
            database=DATABASE,
            native=True,
        )


def test_all_six_columns_without_items_table_creates_only_the_table():
    client = _pre040_client(keep=TRAJECTORY_COLUMNS)
    assert native.bootstrap_native(client, database=DATABASE) == (UPGRADE,)
    assert client.writes == [
        native.native_upgrade_statements(DATABASE)["trajectory_items"]
    ]


@pytest.mark.parametrize(
    "column,shape",
    [
        ("payload_encoding", ("String", "DEFAULT", "'inline'")),
        ("payload_encoding", ("LowCardinality(String)", "DEFAULT", "'items_v1'")),
        ("input_item_hashes", ("Array(String)", "MATERIALIZED", "[]")),
        ("item_scope_id", ("Nullable(String)", "", "")),
    ],
)
@pytest.mark.parametrize("subset", [False, True], ids=["all-six", "subset"])
def test_wrong_040_type_refused(column, shape, subset):
    keep = TRAJECTORY_COLUMNS if not subset else (column,)
    client = _pre040_client(keep=keep)
    client.columns["spans"][column] = shape
    with pytest.raises(native.NativeBootstrapError, match="spans: incompatible"):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_wrong_items_table_refused_before_alter():
    client = _pre040_client()
    ddl = client.definitions["trajectory_items"]
    client.install("trajectory_items", ddl.replace("FixedString(32)", "String", 1))
    with pytest.raises(native.NativeBootstrapError, match="trajectory_items"):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


@pytest.mark.parametrize(
    "missing", ["trace_count_rollup_mv", "end_user_id_remap", "spans_hourly_rollup_mv"]
)
def test_retained_rows_missing_other_table_still_refused(missing):
    client = _pre040_client()
    client.remove(missing)
    with pytest.raises(native.NativeBootstrapError, match="retained rows"):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_missing_core_spans_column_is_not_an_upgrade():
    client = _pre040_client()
    del client.columns["spans"]["model"]
    with pytest.raises(native.NativeBootstrapError, match="spans: incompatible"):
        native.bootstrap_native(client, database=DATABASE)
    assert not client.writes


def test_interrupted_upgrade_is_terminal_then_resumes():
    client = _pre040_client()
    client.fail_create = UPGRADE_ALTER
    with pytest.raises(native.NativeBootstrapError, match=UPGRADE) as exc:
        native.bootstrap_native(client, database=DATABASE)
    assert "secret-password" not in "".join(traceback.format_exception(exc.value))
    assert len(client.writes) == 2 and "trajectory_items" in client.tables
    client.fail_create = None
    assert native.bootstrap_native(client, database=DATABASE) == (UPGRADE,)
    assert client.writes[2:] == [native.native_upgrade_statements(DATABASE)["spans"]]
    assert native.inspect_native(client, database=DATABASE) == ()


def test_silent_alter_failure_fails_postflight():
    client = _pre040_client()
    client.ignore_create = UPGRADE_ALTER
    with pytest.raises(native.NativeBootstrapError, match="postflight incomplete"):
        native.bootstrap_native(client, database=DATABASE)
    assert len(client.writes) == 2


def test_empty_pre040_partial_layout_creates_then_upgrades():
    """A previous-release fresh install that stopped part way, without rows."""
    client = _pre040_client(rows=False)
    for name in ("spans_hourly_rollup_mv", "trace_count_rollup_mv"):
        client.remove(name)
    upgrade = native.native_upgrade_statements(DATABASE)
    assert native.bootstrap_native(client, database=DATABASE) == (
        "spans_hourly_rollup_mv",
        "trace_count_rollup_mv",
        UPGRADE,
    )
    assert client.writes[-2:] == [upgrade["trajectory_items"], upgrade["spans"]]
    assert native.inspect_native(client, database=DATABASE) == ()
