"""Fresh-only OSS native CREATEs, using fixed packaged declarations.

The caller owns an authorized, database-bound client, transport deadlines and an
exclusive schema window. Fresh CREATEs require ALL native writers stopped. The
one named 040 upgrade below does not: a Distributed ``compose up`` does not stop
the running collector first, so a previous-release collector may keep inserting
during its ALTER. That is tolerated because the ALTER only adds columns with
constant defaults and those inserts never name them (covered with concurrent
inserts in test_trajectory_oss_upgrade_ch25.py). Stopping writers first is still
the recommended operator procedure. The injected transport
must disable automatic retries/redirects as well. This module does not
connect, select an environment, initialize PG/CDC, or run historical migrations.
CH_DATABASE/CH25_DATABASE/FI_CH_DATABASE alignment is a caller prerequisite.

Complete compatible retained layouts are inspect-only. An incomplete selected
layout must have no physical rows in ANY selected existing table: creating empty
rollups/remaps cannot reconstruct history. Partial CREATEs survive failure; there
is no retry, rollback, POPULATE, receipt insertion, or existing-object mutation,
with two bounded exceptions:
1. With a ClickHouse password, a compatible existing dictionary whose CLICKHOUSE
   source lacks the connecting user is re-created (CREATE OR REPLACE;
   dictionaries hold no rows) so it stops reading as passwordless default.
2. The one named upgrade ``native:040_trajectory_store``. When ``spans`` exists
   but the 040 trajectory store is incomplete, it runs exactly the packaged
   040 statements that are still needed, database-qualified and in file order:
   the trajectory_items table CREATE (absent table only), then the packaged
   six-column spans ALTER (any column absent). Every column has a constant
   default, so the ALTER is metadata-only: no mutation, no part rewrite, and
   existing rows read ``payload_encoding = 'inline'``. A subset of the six
   columns with exactly the packaged type/default (an interrupted ALTER) is a
   pending upgrade that the same IF NOT EXISTS statement resumes; any other
   type/default is refused. This is not a generic ALTER interpreter, and it
   writes no receipt: the physical layout is the record, so a rerun re-inspects
   and plans only what is still missing. The incomplete-layout row refusal
   exempts trajectory_items alone (a new, empty table that no retained span
   references).

Downgrade: the previous release here means the release that ships the tolerant
spans inspector (none or all six 040 columns, trajectory_items ignored); older
releases refuse the six columns, so this upgrade must ship at least one release
after that one. Such a downgrade boots on an upgraded layout only once this
upgrade ran to completion (that inspector refuses a partial subset, so rerun
``--phase native --apply`` until nothing is pending before any downgrade). It is
safe only while no span references trajectory items. What guarantees that on
every deployment is the collector's startup refusal
(fi-collector/pkg/trajectory/config.go ``Config.RequireDormant``), which stops
the collector on any setting that would write pointer rows or compacted
attributes. The oss_cdc_install native-phase refusal of
FI_TRAJECTORY_DEDUP_MODE is only an early check where the bootstrap shares the
collector's env (Standalone). The release that enables dedup must drop both
together, and from then on a downgrade below it is unsupported.

Existing table compatibility reuses the CDC functional column/engine/key/TTL
contract, NOT performance equivalence of codecs/indexes/projections/settings.
Fresh CREATEs retain those packaged declarations. Live CH25 SQL canonicalization,
MV result types, dictionary loading and ingest remain separate qualification.
"""

from __future__ import annotations

import re
from pathlib import Path

from tracer.services.clickhouse import oss_cdc_bootstrap as core
from tracer.services.clickhouse.v2.apply_schema_rewriter import (
    with_dictionary_credentials,
)

_ROOT = Path(__file__).with_name("v2") / "schema"
_READ = {"readonly": 1, "max_threads": 1, "max_execution_time": 5}
_TABLES_SQL = (
    "SELECT name, engine, engine_full, partition_key, sorting_key, primary_key, create_table_query "
    "FROM system.tables WHERE database = %(database)s AND name IN %(names)s"
)
# (filename, exact statement count, selected index).
# No glob, operator SQL/path, generic ALTER interpreter, or legacy file receipts.
_TABLES = {
    "traces": ("015_traces_and_trace_dict.sql", 3, 0),
    "end_users": ("017_end_users.sql", 2, 0),
    "trace_sessions": ("018_trace_sessions.sql", 2, 0),
    "end_user_id_remap": ("019_id_remap.sql", 2, 0),
    "trace_session_id_remap": ("019_id_remap.sql", 2, 1),
    "trajectory_items": ("040_trajectory_items.sql", 2, 0),
}
# The single named retained-layout upgrade and its fixed packaged statements
# (040_trajectory_items.sql: 2 statements, the CREATE then the spans ALTER).
NATIVE_040_UPGRADE = "native:040_trajectory_store"
NATIVE_UPGRADES = (NATIVE_040_UPGRADE,)
_040 = ("040_trajectory_items.sql", 2)
_040_CODEC = "CODEC(ZSTD(1))"
_TRAJECTORY_COLUMNS = tuple(core._TRAJECTORY_SPAN_COLUMNS)
_TRAJECTORY_ADDITIONS = frozenset(("spans", column) for column in _TRAJECTORY_COLUMNS)
_CURRENT_LISTS = {
    "list_current_root_facts": ("036_list_current_root_facts.sql", 2, 0),
    "list_current_members": ("036_list_current_root_facts.sql", 2, 1),
    "list_current_user_activity": ("037_list_current_user_activity.sql", 1, 0),
}
_ROLLUPS = {
    "spans_per_session": ("008_per_session_rollup.sql", 2, 0),
    "spans_hourly_rollup": ("010_hourly_downsample.sql", 2, 0),
    "trace_count_rollup": ("012_trace_name_and_count_rollup.sql", 5, 3),
}
_BACKFILL = {
    "spans_v2_dead_letter": ("003_dead_letter.sql", 1, 0),
    "backfill_checkpoints": ("006_backfill_checkpoints.sql", 1, 0),
}
# The UI-owned saved-tags table. It is created last and is additive: an install
# that already holds data gains it without the retained-rows refusal below,
# because it depends on no other object and nothing else depends on it.
_SAVED_TAGS = ("saved_tags", ("041_saved_tags.sql", 1, 0))
# Tables a retained install may gain on their own: new, empty, referenced by no
# retained row. 040's trajectory_items is listed too, so a release that also
# packages 040 here keeps both exemptions: with 040 and 041 both pending over
# retained rows, the missing set is exactly these and the bootstrap goes on.
_ADDITIVE = frozenset({"trajectory_items", _SAVED_TAGS[0]})
_EXTRAS = (
    (
        "007_additional_projections.sql",
        6,
        0,
        "PROJECTION",
        "proj_metrics_hourly_by_project",
    ),
    (
        "007_additional_projections.sql",
        6,
        1,
        "PROJECTION",
        "proj_metrics_hourly_by_obs_type",
    ),
    (
        "007_additional_projections.sql",
        6,
        2,
        "PROJECTION",
        "proj_metrics_hourly_by_model",
    ),
    ("012_trace_name_and_count_rollup.sql", 5, 2, "INDEX", "idx_trace_name"),
    ("021_session_and_user_projections.sql", 4, 0, "PROJECTION", "proj_by_session"),
    ("021_session_and_user_projections.sql", 4, 1, "PROJECTION", "proj_by_end_user"),
    ("022_attr_value_bloom_indexes.sql", 2, 0, "INDEX", "idx_attrs_str_values"),
    ("022_attr_value_bloom_indexes.sql", 2, 1, "INDEX", "idx_attrs_num_values"),
    ("023_attr_value_ngram_index.sql", 1, 0, "INDEX", "idx_attrs_str_ngram"),
    ("024_spans_created_at_index.sql", 1, 0, "INDEX", "auto_minmax_index_created_at"),
    (
        "039_environment_release_default_expr_and_indexes.sql",
        4,
        2,
        "INDEX",
        "idx_environment",
    ),
    (
        "039_environment_release_default_expr_and_indexes.sql",
        4,
        3,
        "INDEX",
        "idx_release",
    ),
)


class NativeBootstrapError(ValueError):
    """Fail closed; errors intentionally omit transport payloads/credentials."""


def _clean(sql):
    # Preserve raw strings/identifier spelling, unlike token-joining SQL.
    return core._TOKEN.sub(
        lambda m: "\n" if m[0].startswith(("--", "/*")) else m[0], sql
    ).strip()


def _statement(spec, prefix):
    filename, count, index = spec
    statements = core.apply_schema.split_statements((_ROOT / filename).read_text())
    if len(statements) != count:
        raise NativeBootstrapError("packaged native statement count changed")
    sql = _clean(statements[index])
    tokens = core._TOKEN.findall(sql)
    # The shared splitter can append the delimiter to a trailing inline comment
    # (002's last SETTINGS line). Comment removal then removes that delimiter.
    if ";" in (tokens[:-1] if tokens[-1:] == [";"] else tokens):
        raise NativeBootstrapError("expected one packaged native statement")
    if tokens[-1:] != [";"]:
        sql += ";"
    match = re.match(re.escape(prefix) + r"(?=\s|\()", sql)
    if match is None:
        raise NativeBootstrapError("packaged native selector changed")
    return sql


def _table_parts(sql):
    """Raw slices of a fixed CREATE body; only balanced delimiters/commas."""
    matches = list(core._TOKEN.finditer(sql))
    first = next(i for i, m in enumerate(matches) if m[0] == "(")
    start, stack, entries = matches[first].end(), ["("], []
    for match in matches[first + 1 :]:
        token = match[0]
        if token in ("(", "["):
            stack.append(token)
        elif token in (")", "]"):
            if not stack or stack.pop() != ("(" if token == ")" else "["):
                raise NativeBootstrapError("unbalanced native declaration")
            if not stack:
                entries.append(sql[start : match.start()].strip())
                return sql[: matches[first].start()], entries, sql[match.end() :]
        elif token == "," and len(stack) == 1:
            entries.append(sql[start : match.start()].strip())
            start = match.end()
    raise NativeBootstrapError("unterminated native declaration")


def _without_ttl(sql):
    # 020 removes TTLs. Fold that final state into NEW CREATEs only.
    head, entries, tail = _table_parts(sql)
    if "TTL" in core._clauses(core._tokens(tail)):
        tail, count = re.subn(r"\bTTL\b[\s\S]*?(?=\bSETTINGS\b)", "", tail)
        if count != 1:
            raise NativeBootstrapError("unexpected packaged TTL clause")
    return head + "(\n" + ",\n".join(entries) + "\n)" + tail


def _spans(database):
    sql = _statement(("002_spans_v2.sql", 2, 0), "CREATE TABLE IF NOT EXISTS spans")
    head, entries, tail = _table_parts(sql)
    overrides = dict(core._SPAN_COLUMNS)
    overrides["attributes_extra"] += " CODEC(ZSTD(3))"
    # Fresh spans carry the six 040 columns exactly as the packaged ALTER adds
    # them, so a fresh and an upgraded layout are the same contract.
    for column, declaration in _trajectory_declarations().items():
        overrides[column] = declaration
    if overrides["trace_name"].count("'trace_dict'") != 1:
        raise NativeBootstrapError("packaged trace-name dictionary changed")
    overrides["trace_name"] = overrides["trace_name"].replace(
        "'trace_dict'", f"'{database}.trace_dict'"
    )
    entries = [entry for entry in entries if core._tokens(entry)[0] not in overrides]
    entries.extend(f"{name} {declaration}" for name, declaration in overrides.items())
    for filename, count, index, kind, name in _EXTRAS:
        # Whitespace differs in the fixed files; normalize only the prefix.
        statements = core.apply_schema.split_statements((_ROOT / filename).read_text())
        if len(statements) != count:
            raise NativeBootstrapError("packaged native extra count changed")
        extra = _clean(statements[index])
        match = re.match(
            rf"ALTER\s+TABLE spans\s+ADD {kind} IF NOT EXISTS {name}(?=\s|\()", extra
        )
        if match is None or ";" in core._TOKEN.findall(extra)[:-1]:
            raise NativeBootstrapError("packaged native extra selector changed")
        entries.append(f"{kind} {name}" + extra[match.end() :].removesuffix(";"))
    names = [
        core._tokens(entry)[:2]
        if entry.startswith(("INDEX ", "PROJECTION "))
        else core._tokens(entry)[:1]
        for entry in entries
    ]
    if len(set(names)) != len(names):
        raise NativeBootstrapError("duplicate native declaration")
    return _without_ttl(head + "(\n" + ",\n".join(entries) + "\n)" + tail)


def _trajectory_declarations():
    """The six packaged 040 ADD COLUMN declarations, checked against the
    inspection contract (core._TRAJECTORY_SPAN_COLUMNS) token for token."""
    sql = _statement((*_040, 1), "ALTER TABLE spans")
    tokens = core._tokens(sql)[3:]
    declarations: dict[str, tuple[str, ...]] = {}
    for group in core._groups(tokens):
        if group[:5] != ("ADD", "COLUMN", "IF", "NOT", "EXISTS") or len(group) < 7:
            raise NativeBootstrapError("packaged 040 upgrade changed")
        declarations[group[5]] = group[6:]
    if tuple(declarations) != _TRAJECTORY_COLUMNS or any(
        declarations[column]
        != core._tokens(f"{core._TRAJECTORY_SPAN_COLUMNS[column]} {_040_CODEC}")
        for column in _TRAJECTORY_COLUMNS
    ):
        raise NativeBootstrapError("packaged 040 upgrade changed")
    return {
        column: f"{core._TRAJECTORY_SPAN_COLUMNS[column]} {_040_CODEC}"
        for column in _TRAJECTORY_COLUMNS
    }


def _valid_database(database):
    return (
        isinstance(database, str)
        and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", database) is not None
        and database.lower() not in {"system", "information_schema"}
    )


def native_upgrade_statements(database):
    """The fixed statements of ``native:040_trajectory_store``, in file order.

    ``{"trajectory_items": CREATE, "spans": ALTER}``: the packaged 040 text,
    database-qualified. Deliberately NOT a generic ALTER interpreter: only this
    exact six-column ALTER is permitted, and only bootstrap_native runs it,
    inside the caller's exclusive schema window. Writers should be stopped, but
    a previous-release collector still inserting is tolerated (see the module
    docstring).
    """
    if not _valid_database(database):
        raise NativeBootstrapError("explicit native database required")
    _trajectory_declarations()
    create = _without_ttl(
        _statement((*_040, 0), "CREATE TABLE IF NOT EXISTS trajectory_items")
    )
    alter = _statement((*_040, 1), "ALTER TABLE spans")
    prefixes = (
        ("CREATE TABLE IF NOT EXISTS trajectory_items", create),
        ("ALTER TABLE spans", alter),
    )
    for prefix, sql in prefixes:
        if not sql.startswith(prefix) or ";" in core._TOKEN.findall(sql)[:-1]:
            raise NativeBootstrapError("expected packaged 040 upgrade statement")
    statements = {
        "trajectory_items": create.replace(
            prefixes[0][0],
            f"CREATE TABLE IF NOT EXISTS {database}.trajectory_items",
            1,
        ),
        "spans": alter.replace(prefixes[1][0], f"ALTER TABLE {database}.spans", 1),
    }
    core._table(statements["trajectory_items"])
    return statements


def _qualify_reference(sql, keyword, name, database):
    # Locate exact fixed identifiers, never text inside strings/comments. Do not
    # strip an existing qualifier, including one pointing at a foreign database.
    matches = list(core._TOKEN.finditer(sql))
    refs = [
        matches[i + 1]
        for i, match in enumerate(matches[:-2])
        if match[0] == keyword
        and matches[i + 1][0] == name
        and matches[i + 2][0] != "."
    ]
    if len(refs) != 1:
        raise NativeBootstrapError("unexpected native MV source/destination")
    ref = refs[0]
    return sql[: ref.start()] + f"{database}.{name}" + sql[ref.end() :]


_SPANS_UPGRADE_FILE = ("039_environment_release_default_expr_and_indexes.sql", 4)
_SPANS_UPGRADE_COLUMNS = ("environment", "release")
_SPANS_UPGRADE_ADDITIONS = frozenset(
    ("spans", column) for column in _SPANS_UPGRADE_COLUMNS
)


def native_spans_upgrade_statements(database):
    """Metadata-only 039 statements for retained pre-028 spans tables.

    A spans table created before 028 has neither ``environment`` nor
    ``release``. The four packaged 039 statements (ADD COLUMN IF NOT EXISTS
    with constant defaults, MODIFY COLUMN DEFAULT expressions, ADD INDEX IF NOT
    EXISTS twice) are all metadata-only, database-qualified and in file order.
    They run before the 040 upgrade, which is independent of them.
    """
    if not _valid_database(database):
        raise NativeBootstrapError("explicit native database required")
    filename, count = _SPANS_UPGRADE_FILE
    return tuple(
        _qualify_reference(
            _statement((filename, count, index), "ALTER TABLE spans"),
            "TABLE",
            "spans",
            database,
        )
        for index in range(count)
    )


def native_definitions(
    database,
    *,
    include_backfill=False,
    include_dashboard_rollup=False,
    include_current_lists=False,
):
    """Ordered fresh CREATEs. Backfill is legacy PG-to-spans, NOT catalog repair.

    Dashboard opt-in only provisions its two objects; it does not change routing
    or claim coverage. No native eval logger or legacy lifecycle catalog is made.
    """
    if (
        not _valid_database(database)
        or type(include_backfill) is not bool
        or type(include_dashboard_rollup) is not bool
        or type(include_current_lists) is not bool
    ):
        raise NativeBootstrapError(
            "explicit native database and boolean options required"
        )
    tables = dict(_TABLES)
    if include_current_lists:
        tables.update(_CURRENT_LISTS)
    if include_backfill:
        tables.update(_BACKFILL)
    result = {
        name: _without_ttl(_statement(spec, f"CREATE TABLE IF NOT EXISTS {name}"))
        for name, spec in tables.items()
    }
    for table, name in (
        ("traces", "trace_dict"),
        ("end_users", "end_users_dict"),
        ("trace_sessions", "trace_sessions_dict"),
    ):
        filename, count, _ = _TABLES[table]
        prefix = (
            "CREATE OR REPLACE DICTIONARY"
            if table == "traces"
            else "CREATE DICTIONARY IF NOT EXISTS"
        )
        result[name] = _statement((filename, count, 1), f"{prefix} {name}").replace(
            "CREATE OR REPLACE DICTIONARY", "CREATE DICTIONARY IF NOT EXISTS", 1
        )
    result["spans"] = _spans(database)
    rollups = dict(_ROLLUPS)
    if include_dashboard_rollup:
        rollups["dashboard_attr_rollup"] = ("021_dashboard_attr_rollup.sql", 2, 0)
    for name, spec in rollups.items():
        result[name] = _without_ttl(
            _statement(spec, f"CREATE TABLE IF NOT EXISTS {name}")
        )
    for name, (filename, count, index) in rollups.items():
        sql = _statement(
            (filename, count, index + 1),
            f"CREATE MATERIALIZED VIEW IF NOT EXISTS {name}_mv",
        )
        sql = _qualify_reference(sql, "FROM", "spans", database)
        sql = _qualify_reference(sql, "TO", name, database)
        result[name + "_mv"] = sql
    name, spec = _SAVED_TAGS
    result[name] = _without_ttl(_statement(spec, f"CREATE TABLE IF NOT EXISTS {name}"))
    for name, sql in result.items():
        kind = (
            "MATERIALIZED VIEW"
            if name.endswith("_mv")
            else "DICTIONARY"
            if name.endswith("_dict")
            else "TABLE"
        )
        prefix = f"CREATE {kind} IF NOT EXISTS {name}"
        if not sql.startswith(prefix) or ";" in core._TOKEN.findall(sql)[:-1]:
            raise NativeBootstrapError("expected additive native CREATE")
        result[name] = sql.replace(
            prefix, f"CREATE {kind} IF NOT EXISTS {database}.{name}", 1
        )
        if kind == "TABLE":
            core._table(result[name])
    return result


def _rows(client, sql, parameters=None, width=None):
    rows = client.query(
        sql, parameters=parameters or {}, settings=dict(_READ)
    ).result_rows
    if not isinstance(rows, list | tuple) or any(
        not isinstance(row, list | tuple) or (width is not None and len(row) != width)
        for row in rows
    ):
        raise NativeBootstrapError("invalid native metadata response")
    return [tuple(row) for row in rows]


def _identity(sql, name, kind, database):
    tokens = core._tokens(sql)
    prefix = ("CREATE", *kind.split())
    if tokens[: len(prefix)] != prefix:
        raise NativeBootstrapError(f"{name}: incompatible CREATE kind")
    rest = tokens[len(prefix) :]
    if rest[:3] == ("IF", "NOT", "EXISTS"):
        rest = rest[3:]
    if rest[:3] == (database, ".", name):
        return rest[3:]
    if rest[:1] == (name,) and rest[1:2] != (".",):
        return rest[1:]
    raise NativeBootstrapError(f"{name}: incompatible CREATE identity")


def _mv_select(sql):
    depth = 0
    for match in core._TOKEN.finditer(sql):
        token = match[0]
        if token == "AS" and depth == 0:
            result = sql[match.end() :].strip().removesuffix(";").rstrip()
            if core._tokens(result)[:1] != ("SELECT",) or ";" in core._TOKEN.findall(
                result
            ):
                break
            return result
        depth += (token in ("(", "[")) - (token in (")", "]"))
    raise NativeBootstrapError("invalid native MV SELECT")


def _check_mv(client, name, row, ddl, database):
    if row[0] != "MaterializedView":
        raise NativeBootstrapError(f"{name}: expected MaterializedView")
    rest = _identity(row[-1], name, "MATERIALIZED VIEW", database)
    target = name.removesuffix("_mv")
    if rest[:4] != ("TO", database, ".", target) or rest[4:5] not in (("(",), ("AS",)):
        raise NativeBootstrapError(f"{name}: incompatible MV destination")
    actual, expected = _mv_select(row[-1]), _mv_select(ddl)
    if actual != expected:
        rows = _rows(
            client,
            "SELECT formatQuerySingleLine(%(actual)s), formatQuerySingleLine(%(expected)s)",
            {"actual": actual, "expected": expected},
            2,
        )
        if (
            len(rows) != 1
            or any(not isinstance(x, str) or not x for x in rows[0])
            or rows[0][0] != rows[0][1]
        ):
            raise NativeBootstrapError(f"{name}: incompatible MV SELECT")


def _check_spans(row, columns, ddl, database):
    """Native spans contract with the six 040 columns optional as a set.

    Present 040 columns must match the packaged type/default exactly; absent
    ones are a pending ``native:040_trajectory_store``. A retained pre-028
    spans may also lack the 039 ``environment``/``release`` columns, which the
    packaged 039 statements add (native_spans_upgrade_statements). Returns the
    absent 040 columns and the absent 039 columns.
    The shared CDC-side inspector (core._check_table) stays strict: only this
    native preflight accepts a subset, because only it can resume the ALTER.
    """
    for column in _TRAJECTORY_COLUMNS:
        if column in columns:
            data_type, kind, expression = columns[column]
            actual = (core._tokens(data_type), kind, core._tokens(expression))
            wanted = core._column(core._tokens(core._TRAJECTORY_SPAN_COLUMNS[column]))
            if actual != wanted:
                raise NativeBootstrapError(
                    "spans: incompatible 040 trajectory column type/default"
                )
    retained = {k: v for k, v in columns.items() if k not in _TRAJECTORY_COLUMNS}
    try:
        core._check_table(
            "spans",
            row,
            retained,
            {},
            ddl,
            database=database,
            native=True,
            allow_additions=True,
            additions=_TRAJECTORY_ADDITIONS | _SPANS_UPGRADE_ADDITIONS,
        )
    except core.BootstrapError as exc:
        raise NativeBootstrapError(
            f"spans: incompatible native table contract ({exc})"
        ) from None
    return (
        tuple(column for column in _TRAJECTORY_COLUMNS if column not in columns),
        tuple(column for column in _SPANS_UPGRADE_COLUMNS if column not in columns),
    )


def _spans_upgrade_names(columns):
    return tuple(f"spans.{column}" for column in columns)


def _outstanding(client, database, definitions):
    """Names still to apply: missing CREATEs, the absent 039 spans columns, then
    the pending upgrade name."""
    missing, upgrade, spans_columns = _inspect(client, database, definitions)
    return (
        missing
        + _spans_upgrade_names(spans_columns)
        + ((NATIVE_040_UPGRADE,) if upgrade else ())
    )


def _inspect(client, database, definitions):
    """SELECT-only preflight: (missing CREATE names, pending 040 upgrade steps,
    absent 039 spans columns)."""
    if _rows(client, "SELECT currentDatabase()", width=1) != [(database,)]:
        raise NativeBootstrapError("native client database does not match target")
    if _rows(
        client,
        "SELECT DISTINCT policy_name FROM system.storage_policies WHERE policy_name = 'tiered'",
        width=1,
    ) != [("tiered",)]:
        raise NativeBootstrapError("native tiered storage policy required")
    params = {"database": database, "names": tuple(definitions)}
    rows = _rows(client, _TABLES_SQL, params, 7)
    tables = {}
    for name, *row in rows:
        if (
            not isinstance(name, str)
            or name not in definitions
            or name in tables
            or any(not isinstance(x, str) for x in row)
        ):
            raise NativeBootstrapError("unexpected/duplicate native table metadata")
        tables[name] = tuple(row)
    columns = {name: {} for name in tables}
    for name, column, *shape in _rows(
        client,
        "SELECT table, name, type, default_kind, default_expression FROM system.columns "
        "WHERE database = %(database)s AND table IN %(names)s ORDER BY table, position",
        params,
        5,
    ):
        if (
            any(not isinstance(x, str) for x in (name, column, *shape))
            or name not in tables
            or not column
            or column in columns[name]
        ):
            raise NativeBootstrapError("unexpected/duplicate native column metadata")
        columns[name][column] = tuple(shape)
    missing = tuple(name for name in definitions if name not in tables)
    pending_columns: tuple[str, ...] = ()
    spans_columns: tuple[str, ...] = ()
    for name, row in tables.items():
        ddl = definitions[name]
        if name.endswith("_mv"):
            if "spans" not in tables or name.removesuffix("_mv") not in tables:
                raise NativeBootstrapError(f"{name}: missing native MV prerequisite")
            _check_mv(client, name, row, ddl, database)
        elif name.endswith("_dict"):
            source = {
                "trace_dict": "traces",
                "end_users_dict": "end_users",
                "trace_sessions_dict": "trace_sessions",
            }[name]
            if source not in tables:
                raise NativeBootstrapError(f"{name}: missing native dictionary source")
            _identity(row[-1], name, "DICTIONARY", database)
            try:
                core._check_dependent(name, row, ddl)
            except core.BootstrapError as exc:
                raise NativeBootstrapError(
                    f"{name}: incompatible native dictionary ({exc})"
                ) from None
        elif name == "spans":
            _identity(row[-1], name, "TABLE", database)
            pending_columns, spans_columns = _check_spans(
                row, columns[name], ddl, database
            )
        else:
            _identity(row[-1], name, "TABLE", database)
            try:
                core._check_table(
                    name, row, columns[name], {}, ddl, database=database, native=True
                )
            except core.BootstrapError as exc:
                raise NativeBootstrapError(
                    f"{name}: incompatible native table contract ({exc})"
                ) from None
    # An existing spans whose 040 store is incomplete gets the named upgrade.
    # trajectory_items then belongs to the upgrade, not to the CREATE list, and
    # is the only object whose absence is allowed next to retained rows.
    upgrade: tuple[str, ...] = ()
    if "spans" in tables:
        if "trajectory_items" not in tables:
            upgrade += ("trajectory_items",)
        if pending_columns:
            upgrade += ("spans",)
        if upgrade:
            missing = tuple(name for name in missing if name != "trajectory_items")
    # Do not start partial initialization over retained rows (including tombstones).
    # A missing additive table alone is not a partial layout.
    if set(missing) - _ADDITIVE:
        for name, row in tables.items():
            if row[0] in {"ReplacingMergeTree", "AggregatingMergeTree", "MergeTree"}:
                if _rows(client, f"SELECT 1 FROM {database}.{name} LIMIT 1", width=1):
                    raise NativeBootstrapError(
                        "incomplete native layout contains retained rows"
                    )
    if "spans" in tables:
        for name, ddl in definitions.items():
            if not name.endswith("_mv"):
                continue
            result = client.query(
                f"SELECT * FROM (\n{_mv_select(ddl)}\n) LIMIT 0", settings=dict(_READ)
            )
            header = tuple(
                zip(
                    result.column_names,
                    (t.name for t in result.column_types),
                    strict=True,
                )
            )
            target_columns = core._table(definitions[name.removesuffix("_mv")])[0]

            # LowCardinality(String) is a lossless target encoding, not a different
            # value domain (the optional ARRAY JOIN yields ordinary String).
            def insertion_type(tokens):
                return (
                    ("String",)
                    if tokens == ("LowCardinality", "(", "String", ")")
                    else tokens
                )

            actual_types = {n: insertion_type(core._tokens(t)) for n, t in header}
            target_types = {
                n: insertion_type(shape[0]) for n, shape in target_columns.items()
            }
            # WHERE excludes NULL values but CH keeps Nullable(UUID) in the
            # inferred SELECT header. Only this fixed, null-filtered identity
            # may be inserted into its UUID key; never unwrap aggregate states
            # or permit nullable payloads to acquire default values.
            nonnull_session_suffix = core._tokens(
                "WHERE is_deleted = 0 AND trace_session_id IS NOT NULL "
                "GROUP BY project_id, trace_session_id"
            )
            if (
                name == "spans_per_session_mv"
                and actual_types.get("trace_session_id")
                == ("Nullable", "(", "UUID", ")")
                and target_types.get("trace_session_id") == ("UUID",)
                and core._tokens(_mv_select(ddl))[-len(nonnull_session_suffix) :]
                == nonnull_session_suffix
            ):
                actual_types["trace_session_id"] = ("UUID",)
            if (
                result.result_rows not in ([], ())
                or not header
                or len(dict(header)) != len(header)
                or actual_types != target_types
            ):
                raise NativeBootstrapError(
                    f"{name}: incompatible inferred aggregate header"
                )
            if name in tables:
                try:
                    core._check_view_columns(name, columns[name], header)
                except core.BootstrapError as exc:
                    raise NativeBootstrapError(str(exc)) from None
    return missing, upgrade, spans_columns


def inspect_native(
    client,
    *,
    database,
    include_backfill=False,
    include_dashboard_rollup=False,
    include_current_lists=False,
):
    """SELECT-only full preflight; return missing names in dependency order.

    A pending retained-layout upgrade is listed last by its name
    (NATIVE_040_UPGRADE), so any non-empty result means "not ready".
    """
    try:
        definitions = native_definitions(
            database,
            include_backfill=include_backfill,
            include_dashboard_rollup=include_dashboard_rollup,
            include_current_lists=include_current_lists,
        )
        return _outstanding(client, database, definitions)
    except NativeBootstrapError:
        raise
    except Exception:
        raise NativeBootstrapError(
            "native inspection failed; no repair attempted"
        ) from None


def _stale_dictionaries(client, database, definitions, ch_user, ch_password):
    rows = _rows(
        client, _TABLES_SQL, {"database": database, "names": tuple(definitions)}, 7
    )
    names = tuple(name for name in definitions if name.endswith("_dict"))
    return core.stale_dictionary_credentials(
        rows, names, ch_user=ch_user, ch_password=ch_password
    )


def _update_dictionary_credentials(client, database, definitions, ch_user, ch_password):
    """Re-create existing dictionaries whose CLICKHOUSE source was not created
    with ``ch_user`` and ``ch_password`` (none, another user, or a password
    since rotated).

    Runs only with a password and only after the full layout passed inspection:
    a dictionary created before credentials were injected reads its source as
    ``default`` with an empty password and fails every dictGet (and every span
    insert, through spans.trace_name). Dictionaries hold no rows; ``CREATE OR
    REPLACE`` swaps the packaged definition atomically. No other object changes.
    """
    if not ch_password:
        return ()
    stale = _stale_dictionaries(client, database, definitions, ch_user, ch_password)
    for name in stale:
        try:
            client.command(
                with_dictionary_credentials(
                    core.replace_dictionary_ddl(definitions[name]),
                    ch_user,
                    ch_password,
                )
            )
        except Exception:
            raise NativeBootstrapError(
                f"dictionary credential update failed at {name}; partial state "
                "retained, no retry"
            ) from None
    if stale and (
        _outstanding(client, database, definitions)
        or _stale_dictionaries(client, database, definitions, ch_user, ch_password)
    ):
        raise NativeBootstrapError(
            "dictionary source credentials not visible after re-create"
        )
    return stale


def _write(client, statement, failure):
    """Run one native write. Any client error is terminal for this invocation
    and surfaces only as ``failure`` (no SQL, credentials or server text)."""
    try:
        client.command(statement)
    except Exception:
        raise NativeBootstrapError(failure) from None


def bootstrap_native(
    client,
    *,
    database,
    include_backfill=False,
    include_dashboard_rollup=False,
    include_current_lists=False,
    ch_user="default",
    ch_password="",
):
    """Preflight, CREATE absent objects once, postflight; return created names.

    A pending ``native:040_trajectory_store`` runs after the CREATEs and is
    returned by that name. Failure is terminal for this invocation. A caller
    must inspect partial state before an explicitly requested later invocation,
    not retry uncertain writes.

    ``ch_user``/``ch_password`` are the credentials the caller's client connects
    with. With a password, dictionaries are created with them in their
    CLICKHOUSE source, and existing ones without them are re-created (these
    count as created).
    """
    try:
        definitions = native_definitions(
            database,
            include_backfill=include_backfill,
            include_dashboard_rollup=include_dashboard_rollup,
            include_current_lists=include_current_lists,
        )
        missing, upgrade, spans_columns = _inspect(client, database, definitions)
        statements = native_upgrade_statements(database) if upgrade else {}
        for name in missing:
            _write(
                client,
                with_dictionary_credentials(definitions[name], ch_user, ch_password),
                f"native CREATE failed at {name}; partial state retained, no retry",
            )
            # Empty-server preflight cannot infer SELECT types before spans
            # exists. Verify that newly materialized prerequisite and all target
            # mappings before attaching any rollup/MV to future inserts.
            if name == "spans" and "spans" in _outstanding(
                client, database, definitions
            ):
                raise NativeBootstrapError(
                    "spans CREATE not visible; no rollup/MV creation attempted"
                )
        # 039 before 040, in file order; the two are independent.
        if spans_columns:
            for statement in native_spans_upgrade_statements(database):
                _write(
                    client,
                    statement,
                    "native spans upgrade failed; partial state retained, no retry",
                )
        for step in upgrade:
            _write(
                client,
                statements[step],
                f"{NATIVE_040_UPGRADE} failed at {step}; partial state "
                "retained, no retry",
            )
        done = (
            missing
            + _spans_upgrade_names(spans_columns)
            + ((NATIVE_040_UPGRADE,) if upgrade else ())
        )
        if done and _outstanding(client, database, definitions):
            raise NativeBootstrapError(
                "native postflight incomplete; partial state retained"
            )
        return done + _update_dictionary_credentials(
            client, database, definitions, ch_user, ch_password
        )
    except NativeBootstrapError:
        raise
    except Exception:
        raise NativeBootstrapError(
            "native bootstrap failed; partial state retained, no retry"
        ) from None
