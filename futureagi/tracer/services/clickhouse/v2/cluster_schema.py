"""Additive sharded schema plans. Historical single-node migrations stay untouched.

Only packaged CREATE declarations enter this compiler, never operator SQL. Local
replicated tables own storage and materialized views; public names route reads
and inserts through Distributed. A topology change is a new-database migration,
not an engine conversion or an invitation to rehash an installed baseline.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .apply_schema_rewriter import (
    _clickhouse_sources,
    _source_pairs,
    rewrite_for_replicated,
    split_statements,
)
from .cluster_runtime import cluster_enabled as _runtime_cluster_enabled
from .cluster_runtime import read_consistency_settings, validate_cluster_name
from .schema_topology import validate_keeper_prefix

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z_0-9]{0,127}$")
_CREATE = re.compile(
    r"^CREATE\s+(?P<replace>OR\s+REPLACE\s+)?"
    r"(?P<kind>TABLE|MATERIALIZED VIEW|DICTIONARY|VIEW)\s+"
    r"(?P<if_missing>IF\s+NOT\s+EXISTS\s+)?"
    r"(?:(?P<db>[A-Za-z_][A-Za-z_0-9]*)\.)?(?P<name>[A-Za-z_][A-Za-z_0-9]*)\b",
    re.IGNORECASE,
)
_TOKEN = re.compile(
    r"'(?:\\.|''|[^'\\])*'|`[^`]*`|--[^\n]*|/\*[\s\S]*?\*/|[A-Za-z_][A-Za-z_0-9]*|\S"
)

# Never include mutable session/user labels in the routing identity: a late
# association/update must return to the shard holding the original RMT row.
SHARD_KEYS = {
    "spans": "cityHash64(project_id, trace_id)",
    "traces": "cityHash64(project_id, toString(id))",
    "end_users": "cityHash64(project_id, end_user_id)",
    "trace_sessions": "cityHash64(project_id, trace_session_id)",
    "end_user_id_remap": "cityHash64(old_id)",
    "trace_session_id_remap": "cityHash64(old_id)",
    "tracer_eval_logger_v2": "cityHash64(id)",
    "eval_per_config": "cityHash64(custom_eval_config_id)",
    "spans_v2_dead_letter": "cityHash64(pg_id)",
    "backfill_checkpoints": "cityHash64(project_id)",
    "spans_per_session": "cityHash64(project_id)",
    "spans_hourly_rollup": "cityHash64(project_id)",
    "trace_count_rollup": "cityHash64(project_id)",
    "dashboard_attr_rollup": "cityHash64(project_id)",
    "span_user_rollup": "cityHash64(project_id)",
    "property_definition_catalog": "cityHash64(workspace_id)",
    "span_attribute_value_catalog": "cityHash64(project_id)",
    "property_catalog_checkpoints": "cityHash64(workspace_id)",
    "property_catalog_activations": "cityHash64(workspace_id)",
    "property_catalog_deliveries": "cityHash64(workspace_id)",
    "property_catalog_source_streams": "cityHash64(workspace_id)",
    "observed_attribute_keys": "cityHash64(project_id)",
    "observed_attribute_values": "cityHash64(project_id)",
}
QUERY_SETTINGS = {
    "distributed_product_mode": "global",
    "prefer_global_in_and_join": 1,
    "distributed_group_by_no_merge": 0,
    "optimize_skip_unused_shards": 0,
    "optimize_distributed_group_by_sharding_key": 0,
    "max_parallel_replicas": 1,
    "skip_unavailable_shards": 0,
}

#: Config-defined named collection that holds the dictionary source credentials
#: on every node (``from_env`` password). Replicated DDL never carries them.
DEFAULT_DICTIONARY_COLLECTION = "futureagi_dictionary_source"
# Connection keys a cluster dictionary DDL must not carry: credentials/endpoint
# come only from the node-local named collection.
_SOURCE_CONNECTION_KEYS = frozenset(
    {"user", "username", "password", "host", "hostname", "port", "secure", "name"}
)


def read_settings(env=None):
    """Global read semantics plus the replica-staleness bound (Distributed reads)."""
    return {**QUERY_SETTINGS, **read_consistency_settings(env)}


def dictionary_collection(env=None):
    env = os.environ if env is None else env
    name = env.get("CH_CLUSTER_DICTIONARY_COLLECTION", DEFAULT_DICTIONARY_COLLECTION)
    if not _IDENTIFIER.fullmatch(name):
        raise ClusterSchemaError(
            "dictionary named collection must be a plain identifier"
        )
    return name


class ClusterSchemaError(ValueError):
    """Unsafe topology, unsupported DDL, or schema drift; no automatic repair."""


@dataclass(frozen=True)
class ClusterTopology:
    database: str
    cluster: str
    keeper_prefix: str
    shards: int = 3
    replicas: int = 2
    insert_quorum: int = 2

    def __post_init__(self):
        if not _IDENTIFIER.fullmatch(self.database) or self.database.lower() in {
            "default",
            "system",
            "information_schema",
        }:
            raise ClusterSchemaError(
                "cluster mode requires an explicit new non-default database"
            )
        validate_cluster_name(self.cluster)
        validate_keeper_prefix(self.keeper_prefix)
        for value in (self.shards, self.replicas, self.insert_quorum):
            if type(value) is not int or value < 1:
                raise ClusterSchemaError(
                    "shards, replicas and quorum must be positive integers"
                )
        if self.replicas < 2 or self.insert_quorum > self.replicas:
            raise ClusterSchemaError(
                "at least two replicas and quorum <= replicas required"
            )

    @property
    def identity(self):
        return (
            f"cluster/v1;db={self.database};cluster={self.cluster};"
            f"keeper={self.keeper_prefix};shards={self.shards};replicas={self.replicas}"
        )

    @property
    def on_cluster(self):
        return f"ON CLUSTER '{self.cluster}'"

    @classmethod
    def from_env(cls, database=None, env=None):
        env = os.environ if env is None else env
        return cls(
            database=database or env.get("CH_DATABASE", "default"),
            cluster=env.get("CH_CLUSTER_NAME", ""),
            keeper_prefix=env.get("CH_CLUSTER_KEEPER_PREFIX", ""),
            shards=int(env.get("CH_CLUSTER_SHARDS", "3")),
            replicas=int(env.get("CH_CLUSTER_REPLICAS", "2")),
            insert_quorum=int(env.get("CH_CLUSTER_INSERT_QUORUM", "2")),
        )


def cluster_enabled(env=None):
    return _runtime_cluster_enabled(env)


def with_dictionary_collection(sql, collection):
    """Bind every ``SOURCE(CLICKHOUSE(...))`` to a node-local named collection.

    Executed (not checksummed) form of a packaged dictionary step. The text that
    enters the Keeper DDL queue names the collection; the user/password live in
    each node's server config. A source that already carries connection keys is
    refused rather than forwarded through ON CLUSTER.
    """
    if not _IDENTIFIER.fullmatch(collection or ""):
        raise ClusterSchemaError(
            "dictionary named collection must be a plain identifier"
        )
    sources = _clickhouse_sources(sql)
    for start, _end, arguments in reversed(sources):
        keys = {pair[0] for pair in _source_pairs(arguments)}
        if keys & _SOURCE_CONNECTION_KEYS:
            raise ClusterSchemaError(
                "cluster dictionary DDL must not carry connection credentials; "
                "they belong to the node-local named collection"
            )
        sql = sql[:start] + f"NAME {collection} " + sql[start:]
    return sql


@dataclass(frozen=True)
class SchemaStep:
    key: str
    name: str
    engine: str
    sql: str

    @property
    def checksum(self):
        return hashlib.sha256(self.sql.encode()).hexdigest()


def _clean(sql):
    return (
        _TOKEN.sub(lambda m: " " if m[0].startswith(("--", "/*")) else m[0], sql)
        .strip()
        .rstrip(";")
    )


def _local_references(sql, tables, database, *, local=True):
    # Rewrite relation positions only, never literals, output columns or aliases.
    tokens = list(_TOKEN.finditer(sql))
    edits = []
    for index, token in enumerate(tokens[:-1]):
        if token[0].upper() not in {"FROM", "JOIN", "TO"}:
            continue
        if (
            token[0].upper() == "JOIN"
            and index
            and tokens[index - 1][0].upper() == "ARRAY"
        ):
            continue  # ARRAY JOIN expands expressions, not a relation
        first = tokens[index + 1]
        if first[0] == "(":
            continue  # a subquery; its own FROM is visited separately
        last = first
        name = first[0].strip("`")
        if index + 3 < len(tokens) and tokens[index + 2][0] == ".":
            if name != database:
                raise ClusterSchemaError(
                    "materialized view references a foreign database"
                )
            last = tokens[index + 3]
            name = last[0].strip("`")
        if name not in tables:
            raise ClusterSchemaError(
                f"materialized view references unknown local table: {name}"
            )
        suffix = "_local" if local else ""
        edits.append((first.start(), last.end(), f"{database}.{name}{suffix}"))
    for start, end, replacement in reversed(edits):
        sql = sql[:start] + replacement + sql[end:]
    return sql


def engine_signature(sql):
    """Exact constructor tokens, ignoring only whitespace/comments/backticks.

    Do not compare substrings: identical targets with rand() instead of the
    immutable hash would split versions across shards and break FINAL.
    """
    tokens = [
        m[0].strip("`")
        for m in _TOKEN.finditer(sql)
        if not m[0].startswith(("--", "/*")) and m[0] != ";"
    ]
    start = tokens.index("ENGINE") + 1 if "ENGINE" in tokens else 0
    if tokens[start : start + 1] == ["="]:
        start += 1
    if len(tokens) <= start:
        raise ClusterSchemaError("missing engine constructor")
    if tokens[start + 1 : start + 2] != ["("]:
        return (tokens[start],)
    depth = 0
    for index in range(start + 1, len(tokens)):
        depth += (tokens[index] == "(") - (tokens[index] == ")")
        if depth == 0:
            return tuple(tokens[start : index + 1])
    raise ClusterSchemaError("unbalanced engine constructor")


def _validate_shard_key(sql, table, key):
    """Check the reviewed key against actual CREATE columns before any DDL."""
    argument = r"(?:[A-Za-z_][A-Za-z_0-9]*|toString\([A-Za-z_][A-Za-z_0-9]*\))"
    if not re.fullmatch(rf"cityHash64\(\s*{argument}(?:\s*,\s*{argument})*\s*\)", key):
        raise ClusterSchemaError(
            f"{table}: shard key must hash explicit immutable columns"
        )
    create_match = _CREATE.match(sql)
    if create_match is None:
        raise ClusterSchemaError(f"{table}: invalid CREATE statement")
    tokens = [m[0] for m in _TOKEN.finditer(sql[create_match.end() :])]
    if not tokens or tokens[0] != "(":
        raise ClusterSchemaError(f"{table}: explicit CREATE columns required")
    columns: set[str] = set()
    entry: list[str] = []
    depth = 1
    for token in tokens[1:]:
        if (token == "," and depth == 1) or (token == ")" and depth == 1):
            if entry and entry[0].upper() not in {"INDEX", "PROJECTION", "CONSTRAINT"}:
                columns.add(entry[0].strip("`"))
            entry = []
            if token == ")":
                break
            continue
        depth += (token in {"(", "["}) - (token in {")", "]"})
        entry.append(token)
    else:
        raise ClusterSchemaError(f"{table}: unterminated CREATE columns")
    references = {m[0] for m in _TOKEN.finditer(key) if _IDENTIFIER.fullmatch(m[0])} - {
        "cityHash64",
        "toString",
    }
    missing = references - columns
    if missing:
        raise ClusterSchemaError(
            f"{table}: shard key references missing columns: {', '.join(sorted(missing))}"
        )


def compile_definitions(
    definitions, topology, *, version, shard_keys=None, known_tables=()
):
    keys = {**SHARD_KEYS, **(shard_keys or {})}
    parsed = []
    for sql in definitions:
        sql = _clean(sql).replace("__database__", topology.database)
        match = _CREATE.match(sql)
        if (
            not match
            or (match["db"] and match["db"] != topology.database)
            or (match["replace"] and match["if_missing"])
            or (
                match["kind"].upper() != "VIEW"
                and not (
                    version == "028_reconcile_metadata_dictionaries"
                    and match["kind"].upper() == "DICTIONARY"
                    and match["name"]
                    in {"trace_dict", "end_users_dict", "trace_sessions_dict"}
                    and match["replace"]
                )
                and (match["replace"] or not match["if_missing"])
            )
        ):
            raise ClusterSchemaError(
                "only additive CREATEs or ordinary view replacements in the selected database are allowed"
            )
        parsed.append((match["kind"].upper(), match["name"], sql, match))
    names = [name for _, name, _, _ in parsed]
    if len(set(names)) != len(names):
        raise ClusterSchemaError("duplicate schema object")
    tables = set(known_tables) | {
        name for kind, name, _, _ in parsed if kind == "TABLE"
    }
    local, aliases, dictionaries, views = [], [], [], []
    for kind, name, sql, match in parsed:
        qualified = f"{topology.database}.{name}"
        # Ordinary views may refresh their SELECT * projection after ADD COLUMN.
        # Keep replacement semantics; plain CREATE is made retryable. Existing
        # IF NOT EXISTS statements retain their exact historical checksums.
        header = (
            f"CREATE OR REPLACE {kind} {qualified}"
            if match["replace"]
            else f"CREATE {kind} IF NOT EXISTS {qualified}"
        )
        sql = header + sql[match.end() :]
        if kind == "TABLE":
            physical = name + "_local"
            rewritten = sql.replace(
                header, f"CREATE TABLE IF NOT EXISTS {topology.database}.{physical}", 1
            )
            rewritten = rewrite_for_replicated(
                rewritten,
                table_name=physical,
                cluster=topology.cluster,
                zk_prefix=f"{topology.keeper_prefix}/{topology.database}",
            )
            engine_match = re.search(r"ENGINE\s*=\s*(\w+)", rewritten)
            if engine_match is None:
                raise ClusterSchemaError(f"{name}: CREATE has no engine")
            engine = engine_match[1]
            local.append(
                SchemaStep(f"{version}/{physical}", physical, engine, rewritten)
            )
            key = keys.get(name)
            if key is None:
                raise ClusterSchemaError(
                    f"explicit immutable shard key required for {name}"
                )
            _validate_shard_key(sql, name, key)
            alias = (
                f"{header} {topology.on_cluster} AS {topology.database}.{physical} "
                f"ENGINE = Distributed('{topology.cluster}', '{topology.database}', '{physical}', {key})"
            )
            aliases.append(SchemaStep(f"{version}/{name}", name, "Distributed", alias))
        elif kind == "DICTIONARY":
            sql = sql.replace(header, f"{header} {topology.on_cluster}", 1)
            # Load all shards, not just this replica's physical dimension table.
            if not re.search(r"\bDB\s+'", sql):
                sql = sql.replace(
                    "SOURCE(CLICKHOUSE(",
                    f"SOURCE(CLICKHOUSE(DB '{topology.database}' ",
                    1,
                )
            dictionaries.append(
                SchemaStep(f"{version}/{name}", name, "Dictionary", sql)
            )
        else:
            if kind == "MATERIALIZED VIEW":
                sql = _local_references(sql, tables, topology.database)
            else:
                sql = _local_references(sql, tables, topology.database, local=False)
            sql = sql.replace(header, f"{header} {topology.on_cluster}", 1)
            views.append(
                SchemaStep(
                    f"{version}/{name}",
                    name,
                    "MaterializedView" if kind == "MATERIALIZED VIEW" else "View",
                    sql,
                )
            )
    # Dictionaries resolve lazily. All local tables + aliases exist before any
    # materialized view attaches, so each inserted block fans out only once.
    span_local = [step for step in local if step.name == "spans_local"]
    span_alias = [step for step in aliases if step.name == "spans"]
    return (
        [step for step in local if step not in span_local]
        + [step for step in aliases if step not in span_alias]
        + dictionaries
        + span_local
        + span_alias
        + views
    )


def native_plan(topology, *, baseline_dir=None, schema_dir=None):
    baseline_dir = baseline_dir or Path(__file__).with_name("cluster_schema")
    schema_dir = schema_dir or Path(__file__).with_name("schema")
    # 002-027 are folded into the immutable baseline. Future packaged schemas
    # are compiled automatically but need explicit, reviewed routing annotations.
    paths = sorted(baseline_dir.glob("*.sql"))
    paths += sorted(
        path
        for path in schema_dir.glob("*.sql")
        if path.name[:3].isdigit() and int(path.name[:3]) > 27
    )
    steps: list[SchemaStep] = []
    known_tables: set[str] = set()
    installed_keys: dict[str, str] = {}
    for path in paths:
        text = path.read_text()
        shard_keys = {}
        for table, expression in re.findall(
            r"^-- cluster-shard-key: ([A-Za-z_][A-Za-z_0-9]*) = ([^\n]+)$",
            text,
            re.MULTILINE,
        ):
            if table in shard_keys or any(
                m[0] == ";" for m in _TOKEN.finditer(expression)
            ):
                raise ClusterSchemaError(
                    "invalid/duplicate packaged shard-key declaration"
                )
            expression = expression.strip()
            if not re.fullmatch(
                r"cityHash64\([A-Za-z_][A-Za-z_0-9]*(?:\s*,\s*[A-Za-z_][A-Za-z_0-9]*)*\)",
                expression,
            ):
                raise ClusterSchemaError(
                    "packaged shard keys must hash an explicit immutable column list"
                )
            if table in installed_keys and re.sub(r"\s+", "", expression) != re.sub(
                r"\s+", "", installed_keys[table]
            ):
                raise ClusterSchemaError(
                    f"{table}: an upgrade cannot change the installed shard key"
                )
            shard_keys[table] = expression
        statements = split_statements(text)
        creates = [sql for sql in statements if not _clean(sql).startswith("ALTER ")]
        additions = [sql for sql in statements if _clean(sql).startswith("ALTER ")]
        created = compile_definitions(
            creates,
            topology,
            version=path.stem,
            shard_keys={**installed_keys, **shard_keys},
            known_tables=known_tables,
        )
        declared = {step.name for step in created if step.engine == "Distributed"}
        if set(shard_keys) - (declared | known_tables):
            raise ClusterSchemaError(
                "shard-key declaration has no matching CREATE TABLE in the cumulative schema"
            )
        for name in declared:
            key = shard_keys.get(name, installed_keys.get(name, SHARD_KEYS.get(name)))
            if key is None:  # compile refuses this first; keep the map total
                raise ClusterSchemaError(
                    f"explicit immutable shard key required for {name}"
                )
            installed_keys[name] = key
        # Added columns must exist before views that reference them are analyzed.
        deferred_views = [
            step for step in created if step.engine in {"View", "MaterializedView"}
        ]
        steps.extend(step for step in created if step not in deferred_views)
        known_tables.update(
            step.name for step in created if step.engine == "Distributed"
        )
        for sql in additions:
            for action in _additive_actions(sql):
                steps.extend(
                    compile_addition(
                        action, topology, version=path.stem, known_tables=known_tables
                    )
                )
        steps.extend(deferred_views)
    return steps


def _additive_actions(sql):
    """Split packaged multi-column ALTERs without splitting types or expressions.

    Each action must independently pass compile_addition's closed grammar. Keep
    the original bytes for single-action migrations (immutable receipt hashes).
    """
    sql = _clean(sql)
    head = re.match(r"ALTER TABLE [\w.]+\s+", sql)
    if head is None:
        raise ClusterSchemaError("invalid packaged ALTER TABLE")
    prefix = sql[: head.end()].rstrip() + " "
    start, depth = head.end(), 0
    for token in _TOKEN.finditer(sql, head.end()):
        if token[0] in ("(", "["):
            depth += 1
        elif token[0] in (")", "]"):
            depth -= 1
            if depth < 0:
                raise ClusterSchemaError("unbalanced packaged ALTER")
        elif token[0] == "," and not depth:
            yield prefix + sql[start : token.start()].strip()
            start = token.end()
    if depth:
        raise ClusterSchemaError("unbalanced packaged ALTER")
    yield sql if start == head.end() else prefix + sql[start:].strip()


def compile_addition(sql, topology, *, version, known_tables):
    """The upgrade grammar is deliberately additive; no MODIFY/DROP/mutation."""
    sql = _clean(sql).replace("__database__", topology.database)
    match = re.fullmatch(
        r"ALTER TABLE (?:(?P<db>[A-Za-z_][A-Za-z_0-9]*)\.)?(?P<table>[A-Za-z_][A-Za-z_0-9]*)\s+"
        r"ADD (?P<kind>COLUMN|INDEX|PROJECTION) IF NOT EXISTS (?P<field>[A-Za-z_][A-Za-z_0-9]*)\s+(?P<body>[\s\S]+)",
        sql,
    )
    if (
        not match
        or match["table"] not in known_tables
        or (match["db"] and match["db"] != topology.database)
    ):
        raise ClusterSchemaError(
            "only named additive upgrades to known cluster tables are allowed"
        )
    # A migration is one action; reject a second ALTER action hidden after it.
    tokens = [
        m[0].upper() for m in _TOKEN.finditer(match["body"]) if not m[0].startswith("'")
    ]
    if any(
        token in {";", "DROP", "DELETE", "UPDATE", "MODIFY", "RENAME", "ADD"}
        for token in tokens
    ):
        raise ClusterSchemaError("destructive/multiple migration actions are forbidden")
    names = [match["table"] + "_local"]
    if match["kind"] == "COLUMN":
        names.append(match["table"])
    return [
        SchemaStep(
            f"{version}/add/{name}/{match['kind']}/{match['field']}",
            name,
            "",
            f"ALTER TABLE {topology.database}.{name} {topology.on_cluster} ADD {match['kind']} IF NOT EXISTS {match['field']} {match['body']}",
        )
        for name in names
    ]
