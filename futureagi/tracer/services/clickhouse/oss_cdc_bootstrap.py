"""Bounded OSS CDC schema core; no CLI, connections, PeerDB calls or PG writes.

The caller owns target authorization, transport and whole-job deadlines, an
exclusive bootstrap window, and a fresh, complete mirror inventory for this
database. Never supply an empty inventory on inspection failure. Existing mirrors
are NOT created, changed, or qualified here.
Only the selected fixed CDC CREATEs and named additive upgrades can be executed.
The caller selects usage support from installed apps, not from missing DB metadata.

The small declaration reader below reads our packaged CREATE grammar, not arbitrary
migrations. Unknown syntax/physical shapes fail closed. SQL formatting/transport
compatibility and fresh-install readiness still require separate live qualification.
The native gate covers the four writer tables and three dictionaries, not every
native rollup, projection, codec or storage setting. There is no distributed lock
or transactional DDL: retain partial results on error; inspect before a later run.
View headers come from the server's canonical SELECT analysis with LIMIT 0, not
from existing view metadata. The five-second server setting is NOT a transport
deadline; dictionary analysis/loading can still perform read work with LIMIT 0.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tracer.services.clickhouse import oss_cdc_upgrade as upgrade
from tracer.services.clickhouse import schema
from tracer.services.clickhouse.oss_cdc_inventory import PeerTarget, inspect_mappings
from tracer.services.clickhouse.oss_cdc_source import SourceInventory, SourceTable
from tracer.services.clickhouse.v2 import apply_schema
from tracer.services.clickhouse.v2.apply_schema_rewriter import (
    dictionary_credentials_outdated,
    with_dictionary_credentials,
    without_dictionary_credentials,
)

# Supported CDC destinations; never use get_all_schema_ddl or POST_DDL_ALTERS.
LANDING = {
    "tracer_trace": schema.CDC_TRACE,
    "tracer_eval_logger": schema.CDC_EVAL_LOGGER,
    "trace_annotation": schema.CDC_TRACE_ANNOTATION,
    "model_hub_score": schema.CDC_MODEL_HUB_SCORE,
    "trace_session": schema.CDC_TRACE_SESSION,
    "model_hub_dataset": schema.CDC_MODEL_HUB_DATASET,
    "model_hub_column": schema.CDC_MODEL_HUB_COLUMN,
    "model_hub_row": schema.CDC_MODEL_HUB_ROW,
    "model_hub_cell": schema.CDC_MODEL_HUB_CELL,
    "simulate_test_execution": schema.CDC_SIMULATE_TEST_EXECUTION,
    "simulate_call_execution": schema.CDC_SIMULATE_CALL_EXECUTION,
    "usage_apicalllog": schema.CDC_USAGE_APICALLLOG,
    "simulate_scenarios": schema.CDC_SIMULATE_SCENARIOS,
    "simulate_agent_definition": schema.CDC_SIMULATE_AGENT_DEFINITION,
    "simulate_agent_version": schema.CDC_SIMULATE_AGENT_VERSION,
    "simulate_run_test": schema.CDC_SIMULATE_RUN_TEST,
    "model_hub_promptversion": schema.CDC_MODEL_HUB_PROMPTVERSION,
    "model_hub_prompttemplate": schema.CDC_MODEL_HUB_PROMPTTEMPLATE,
    "model_hub_promptlabel": schema.CDC_MODEL_HUB_PROMPTLABEL,
    "tracer_enduser": schema.CDC_TRACER_ENDUSER,
}
# Pre-collector OSS installs may retain this independently validated mirror.
# It is not a bootstrap dependency and must never be recreated or removed here.
RETAINED_LEGACY_LANDING = frozenset({"tracer_observation_span"})
DEPENDENT = {
    "prompt_dict": schema.PROMPT_DICT,
    "prompt_label_dict": schema.PROMPT_LABEL_DICT,
    "column_dict": schema.COLUMN_DICT,
    "dataset_dict": schema.DATASET_DICT,
    "dataset_cells": schema.DATASET_CELLS_VIEW,
    "simulate_scenario_dict": schema.SIMULATE_SCENARIO_DICT,
    "simulate_agent_dict": schema.SIMULATE_AGENT_DICT,
    "simulate_version_dict": schema.SIMULATE_VERSION_DICT,
    "simulate_run_test_dict": schema.SIMULATE_RUN_TEST_DICT,
    "simulate_test_execution_dict": schema.SIMULATE_TEST_EXECUTION_DICT,
    "simulate_calls": schema.SIMULATE_CALLS_VIEW,
}
# Fixed transitive prerequisites, not a dependency discovery/inference framework.
_VIEW_PREREQUISITES = {
    "dataset_cells": (
        "model_hub_cell",
        "model_hub_column",
        "model_hub_dataset",
        "column_dict",
        "dataset_dict",
    ),
    "simulate_calls": (
        "simulate_call_execution",
        "simulate_scenarios",
        "simulate_agent_definition",
        "simulate_agent_version",
        "simulate_scenario_dict",
        "simulate_agent_dict",
        "simulate_version_dict",
    ),
}
_ADDITIONS = frozenset(
    key for columns in upgrade.MIGRATIONS.values() for key in columns
)
# Older CREATEs declared these fields even though PG never supplied them. Only
# validate them when already present; never add, drop or change them on upgrade.
_RETAINED_SESSION_COLUMNS = {
    "external_id": "Nullable(String)",
    "end_user_id": "Nullable(UUID)",
    "status": "LowCardinality(Nullable(String))",
    "attributes": "String DEFAULT '{}'",
    "started_at": "Nullable(DateTime64(3))",
}
_NATIVE_FILES = {
    "spans": "002_spans_v2.sql",
    "traces": "015_traces_and_trace_dict.sql",
    "end_users": "017_end_users.sql",
    "trace_sessions": "018_trace_sessions.sql",
}
# Final native column overrides/additions from 002/005/013/014/015/028/039.
# Inspection data only: deliberately not an ALTER interpreter or a native apply path.
_SPAN_COLUMNS = {
    "attributes_extra": "String DEFAULT '{}'",
    "trace_name": "String MATERIALIZED ifNull(dictGetOrDefault('trace_dict', 'name', toUUID(trace_id), ''), '')",
    "_peerdb_is_deleted": "UInt8 ALIAS is_deleted",
    "llm_request_model": "LowCardinality(String) MATERIALIZED attrs_string['gen_ai.request.model']",
    "llm_response_model": "LowCardinality(String) MATERIALIZED attrs_string['gen_ai.response.model']",
    "llm_finish_reason": "LowCardinality(String) MATERIALIZED attrs_string['gen_ai.response.finish_reason']",
    "embedding_model": "LowCardinality(String) MATERIALIZED attrs_string['llm.embedding.model']",
    "streaming": "Nullable(UInt8) MATERIALIZED if(mapContains(attrs_bool, 'streaming'), attrs_bool['streaming'], NULL)",
    "temperature": "Nullable(Float64) MATERIALIZED if(mapContains(attrs_number, 'gen_ai.request.temperature'), attrs_number['gen_ai.request.temperature'], NULL)",
    "top_p": "Nullable(Float64) MATERIALIZED if(mapContains(attrs_number, 'gen_ai.request.top_p'), attrs_number['gen_ai.request.top_p'], NULL)",
    "max_tokens": "Nullable(Int32) MATERIALIZED if(mapContains(attrs_number, 'gen_ai.request.max_tokens'), toInt32(attrs_number['gen_ai.request.max_tokens']), NULL)",
    "environment": (
        "LowCardinality(String) DEFAULT multiIf("
        "mapContains(attrs_string, 'langfuse.environment') AND (trimBoth(attrs_string['langfuse.environment']) != ''), trimBoth(attrs_string['langfuse.environment']), "
        "mapContains(attrs_string, 'deployment.environment.name') AND (trimBoth(attrs_string['deployment.environment.name']) != ''), trimBoth(attrs_string['deployment.environment.name']), "
        "mapContains(attrs_string, 'deployment.environment') AND (trimBoth(attrs_string['deployment.environment']) != ''), trimBoth(attrs_string['deployment.environment']), "
        "mapContains(attrs_string, 'environment') AND (trimBoth(attrs_string['environment']) != ''), trimBoth(attrs_string['environment']), "
        "trimBoth(ifNull(getSubcolumn(resource_attrs, 'langfuse.environment.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'langfuse.environment.:`String`'), '')), "
        "ifNull(toString(getSubcolumn(resource_attrs, 'langfuse.environment.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'langfuse.environment.:`Date`')), ''), "
        "trimBoth(ifNull(getSubcolumn(resource_attrs, 'deployment.environment.name.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'deployment.environment.name.:`String`'), '')), "
        "ifNull(toString(getSubcolumn(resource_attrs, 'deployment.environment.name.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'deployment.environment.name.:`Date`')), ''), "
        "trimBoth(ifNull(getSubcolumn(resource_attrs, 'deployment.environment.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'deployment.environment.:`String`'), '')), "
        "ifNull(toString(getSubcolumn(resource_attrs, 'deployment.environment.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'deployment.environment.:`Date`')), ''), "
        "trimBoth(ifNull(getSubcolumn(resource_attrs, 'environment.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'environment.:`String`'), '')), "
        "ifNull(toString(getSubcolumn(resource_attrs, 'environment.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'environment.:`Date`')), ''), "
        "'default')"
    ),
    "release": (
        "LowCardinality(String) DEFAULT multiIf("
        "mapContains(attrs_string, 'langfuse.release') AND (trimBoth(attrs_string['langfuse.release']) != ''), trimBoth(attrs_string['langfuse.release']), "
        "mapContains(attrs_string, 'release') AND (trimBoth(attrs_string['release']) != ''), trimBoth(attrs_string['release']), "
        "mapContains(attrs_string, 'service.version') AND (trimBoth(attrs_string['service.version']) != ''), trimBoth(attrs_string['service.version']), "
        "trimBoth(ifNull(getSubcolumn(resource_attrs, 'langfuse.release.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'langfuse.release.:`String`'), '')), "
        "ifNull(toString(getSubcolumn(resource_attrs, 'langfuse.release.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'langfuse.release.:`Date`')), ''), "
        "trimBoth(ifNull(getSubcolumn(resource_attrs, 'release.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'release.:`String`'), '')), "
        "ifNull(toString(getSubcolumn(resource_attrs, 'release.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'release.:`Date`')), ''), "
        "trimBoth(ifNull(getSubcolumn(resource_attrs, 'service.version.:`String`'), '')) != '', trimBoth(ifNull(getSubcolumn(resource_attrs, 'service.version.:`String`'), '')), "
        "ifNull(toString(getSubcolumn(resource_attrs, 'service.version.:`Date`')), '') != '', ifNull(toString(getSubcolumn(resource_attrs, 'service.version.:`Date`')), ''), "
        "'')"
    ),
}
# The 028 constant-default spelling of environment and release. A spans table
# bootstrapped before 039 keeps it: the native bootstrap never ALTERs a
# retained table and 039 runs only through apply_schema. Readers fall back to
# the OTEL attributes for 'default' / '', so inspection accepts either shape.
_SPAN_COLUMNS_028 = {
    "environment": "LowCardinality(String) DEFAULT 'default'",
    "release": "LowCardinality(String) DEFAULT ''",
}
# The six pointer columns 040_trajectory_items.sql adds to spans. The OSS
# bootstrap never creates them, but an operator may apply 040 by hand, so
# inspection accepts spans with none of them or with all six exactly as 040
# declares them. Any partial or different set is still refused.
_TRAJECTORY_SPAN_COLUMNS = {
    "input_item_hashes": "Array(String) DEFAULT []",
    "output_item_hashes": "Array(String) DEFAULT []",
    "tool_def_hashes": "Array(String) DEFAULT []",
    "item_scope_id": "String DEFAULT ''",
    "payload_encoding": "LowCardinality(String) DEFAULT 'inline'",
    "payload_envelope": "String DEFAULT ''",
}
_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS schema_versions (
    filename String, sha256 FixedString(64),
    applied_at DateTime64(3, 'UTC') DEFAULT now64(3, 'UTC'),
    applied_by String DEFAULT '', notes String DEFAULT ''
) ENGINE = MergeTree ORDER BY (filename, applied_at)
"""


class BootstrapError(ValueError):
    """Unknown/incomplete physical contract; no automatic repair or cleanup."""


def landing_tables(*, include_usage_schema: bool = True) -> tuple[str, ...]:
    """Select the packaged apps' contract, never infer optionality from DB errors."""
    if type(include_usage_schema) is not bool:
        raise BootstrapError("usage schema selection must be a boolean")
    return tuple(
        name for name in LANDING if include_usage_schema or name != "usage_apicalllog"
    )


def migration_names(*, include_usage_schema: bool = True) -> tuple[str, ...]:
    tables = set(landing_tables(include_usage_schema=include_usage_schema))
    return tuple(
        name
        for name, columns in upgrade.MIGRATIONS.items()
        if {table for table, _ in columns} <= tables
    )


@dataclass(frozen=True)
class MirrorInventory:
    """Caller-attested complete destination inventory, not a peer health witness."""

    database: str
    # Exact (mirror name, unqualified destination table) pairs in this database.
    mappings: tuple[tuple[str, str], ...]
    source: PeerTarget | None = None

    @classmethod
    def from_peerdb(cls, request, *, source: PeerTarget, destination: PeerTarget):
        """Inspect effective mappings; transport/validation errors propagate."""
        return cls(
            destination.database,
            inspect_mappings(request, source=source, destination=destination),
            source,
        )


@dataclass(frozen=True)
class Inspection:
    missing: tuple[str, ...]
    upgrade_recorded: bool
    ledger_present: bool


@dataclass(frozen=True)
class BootstrapResult:
    # CREATEd objects, including dictionaries re-created with source credentials.
    created: tuple[str, ...]
    upgrade_applied: bool


# Preserve quoted text, token boundaries and case; only whitespace/comments and
# identifier quoting are irrelevant. This deliberately is not SQL equivalence.
_TOKEN = re.compile(
    r"'(?:\\.|''|[^'\\])*'|`(?:``|[^`])*`|--[^\n]*|/\*[\s\S]*?\*/|"
    r"[A-Za-z_][A-Za-z_0-9]*|[0-9]+(?:\.[0-9]+)?|[^\s]"
)


def _tokens(sql: str) -> tuple[str, ...]:
    return tuple(
        token[1:-1] if token.startswith("`") else token
        for token in _TOKEN.findall(sql)
        if not token.startswith(("--", "/*")) and token != ";"
    )


def _groups(tokens: tuple[str, ...]) -> list[tuple[str, ...]]:
    """Comma-separated declarations/arguments, respecting strings and nesting."""
    result, start, stack = [], 0, []
    for i, token in enumerate(tokens):
        if token in ("(", "["):
            stack.append(token)
        elif token in (")", "]"):
            if not stack or stack.pop() != ("(" if token == ")" else "["):
                raise BootstrapError("unbalanced packaged declaration")
        elif token == "," and not stack:
            result.append(tokens[start:i])
            start = i + 1
    if stack:
        raise BootstrapError("unbalanced packaged declaration")
    result.append(tokens[start:])
    return result


def _body(tokens: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    start = tokens.index("(")
    depth = 0
    for i in range(start, len(tokens)):
        depth += (tokens[i] == "(") - (tokens[i] == ")")
        if depth == 0:
            return tokens[start + 1 : i], tokens[i + 1 :]
    raise BootstrapError("unterminated packaged CREATE")


def _column(tokens: tuple[str, ...]) -> tuple[tuple[str, ...], str, tuple[str, ...]]:
    stop = next(
        (
            i
            for i, t in enumerate(tokens)
            if t in {"DEFAULT", "MATERIALIZED", "ALIAS", "CODEC"}
        ),
        len(tokens),
    )
    kind = tokens[stop] if stop < len(tokens) and tokens[stop] != "CODEC" else ""
    expr = tokens[stop + 1 :] if kind else ()
    if "CODEC" in expr:
        expr = expr[: expr.index("CODEC")]
    return tokens[:stop], kind, expr


def _clauses(tokens: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    """Only top-level clauses used in the fixed packaged CREATEs."""
    starts, depth = [], 0
    for i, token in enumerate(tokens):
        if depth == 0 and token in {
            "ENGINE",
            "PARTITION",
            "ORDER",
            "PRIMARY",
            "TTL",
            "SETTINGS",
            "SOURCE",
            "LAYOUT",
            "LIFETIME",
            "AS",
        }:
            starts.append((i, token))
        depth += (token in ("(", "[")) - (token in (")", "]"))
    result = {}
    for n, (i, key) in enumerate(starts):
        if key in result:
            raise BootstrapError(f"duplicate CREATE clause: {key}")
        value = tokens[i + 1 : starts[n + 1][0] if n + 1 < len(starts) else len(tokens)]
        if value and value[0] in ("=", "BY", "KEY"):
            value = value[1:]
        result[key] = value
    return result


def _key(tokens: tuple[str, ...]) -> tuple[str, ...]:
    if tokens[:1] == ("(",) and _body(tokens)[1] == ():
        return tokens[1:-1]
    return tokens


def _table(ddl: str):
    body, tail = _body(_tokens(ddl))
    columns, indexes = {}, {}
    for entry in _groups(body):
        if not entry:
            raise BootstrapError("empty packaged declaration")
        if entry[0] == "PROJECTION":
            continue  # native projections are outside this CDC prerequisite gate
        if entry[0] == "INDEX":
            if entry[1] in indexes:
                raise BootstrapError(f"duplicate packaged index: {entry[1]}")
            indexes[entry[1]] = entry[2:]
        else:
            if entry[0] in columns:
                raise BootstrapError(f"duplicate packaged column: {entry[0]}")
            columns[entry[0]] = _column(entry[1:])
    return columns, indexes, _clauses(tail)


def _definitions(
    database: str, *, include_usage_schema: bool = True
) -> tuple[dict[str, str], dict[str, str]]:
    for name in (database, schema._CH_DATABASE):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", name):
            raise BootstrapError("database must be an explicit safe identifier")
    if database.lower() in {"system", "information_schema"}:
        raise BootstrapError("system database is not an OSS CDC target")
    create = {
        name: schema._to_single_node_engine(LANDING[name])
        for name in landing_tables(include_usage_schema=include_usage_schema)
    }
    create.update(
        {
            name: ddl.replace(f"{schema._CH_DATABASE}.", f"{database}.").replace(
                f"DB '{schema._CH_DATABASE}'", f"DB '{database}'"
            )
            for name, ddl in DEPENDENT.items()
        }
    )
    # ClickHouse persists resolved view references. Bind only our fixed packaged
    # dependencies before CREATE/comparison; never strip a stored foreign scope.
    for name, dependencies in _VIEW_PREREQUISITES.items():
        for dependency in dependencies:
            create[name] = (
                create[name]
                .replace(f"'{dependency}'", f"'{database}.{dependency}'")
                .replace(f"FROM {dependency} AS ", f"FROM {database}.{dependency} AS ")
            )
    for name, ddl in create.items():
        kind = (
            "TABLE"
            if name in LANDING
            else "VIEW"
            if name in _VIEW_PREREQUISITES
            else "DICTIONARY"
        )
        if len(apply_schema.split_statements(ddl)) != 1 or _tokens(ddl)[:6] != (
            "CREATE",
            kind,
            "IF",
            "NOT",
            "EXISTS",
            name,
        ):
            raise BootstrapError(f"{name}: expected one packaged additive CREATE")
        if name in LANDING:
            # Parse absent definitions too: a bad packaged contract is not a reason
            # to start creating earlier tables and discover the error afterward.
            _table(ddl)
        elif name in _VIEW_PREREQUISITES:
            _view_select(name, ddl)
    # Read exact packaged native CREATEs for inspection only. No native statement
    # enters the executable map. Never discover/replay the native migration set.
    native = {}
    root = Path(apply_schema.__file__).with_name("schema")
    for name, filename in _NATIVE_FILES.items():
        statements = apply_schema.split_statements((root / filename).read_text())
        native[name] = statements[0]
        if name != "spans":
            native[
                {
                    "traces": "trace_dict",
                    "end_users": "end_users_dict",
                    "trace_sessions": "trace_sessions_dict",
                }[name]
            ] = statements[1]
    return create, native


def _check_table(
    name,
    row,
    columns,
    indexes,
    ddl,
    *,
    database: str,
    allow_additions=False,
    native=False,
    additions=_ADDITIONS,
    source_owned=False,
):
    expected, expected_indexes, clauses = _table(ddl)
    if name == "spans":
        expected.update(
            {key: _column(_tokens(value)) for key, value in _SPAN_COLUMNS.items()}
        )
        present = set(_TRAJECTORY_SPAN_COLUMNS) & set(columns)
        if present and present != set(_TRAJECTORY_SPAN_COLUMNS):
            raise BootstrapError(
                f"{name}: partial 040 trajectory columns {sorted(present)}"
            )
        if present:
            expected.update(
                {
                    key: _column(_tokens(value))
                    for key, value in _TRAJECTORY_SPAN_COLUMNS.items()
                }
            )
        if native:
            # Retained pre-028 spans tables (e.g. upgrades from v1.67.0) have
            # neither environment nor release yet: the native bootstrap never
            # ALTERs a retained table, and readers fall back to OTEL attributes.
            # Refuse a partial pair (only one of the two columns present).
            env_rel_present = set(_SPAN_COLUMNS_028) & set(columns)
            if env_rel_present and env_rel_present != set(_SPAN_COLUMNS_028):
                raise BootstrapError(
                    f"{name}: partial 028 environment/release columns {sorted(env_rel_present)}"
                )
            if not env_rel_present:
                for key in _SPAN_COLUMNS_028:
                    expected.pop(key, None)
    if name == "trace_session" and not native and not source_owned:
        expected.update(
            {
                key: _column(_tokens(value))
                for key, value in _RETAINED_SESSION_COLUMNS.items()
                if key in columns
            }
        )
    actual = {key: (_tokens(t), k, _tokens(e)) for key, (t, k, e) in columns.items()}
    missing = set(expected) - set(actual)
    eligible = (
        {column for table, column in additions if table == name}
        if allow_additions
        else set()
    )
    if missing - eligible or set(actual) - set(expected):
        raise BootstrapError(
            f"{name}: missing/unexpected columns {sorted(missing - eligible | (set(actual) - set(expected)))}"
        )
    for key in expected.keys() & actual.keys():
        if expected[key] != actual[key]:
            if name == "usage_apicalllog" and key == "eval_score" and not native:
                data_type, kind, expression = upgrade.MIGRATIONS[
                    "cdc_002_usage_eval_fields.sql"
                ][name, key]
                if actual[key] == (_tokens(data_type), kind, _tokens(expression)):
                    continue  # exact server spelling, not arbitrary expression equivalence
            if (
                native
                and name == "spans"
                and key in _SPAN_COLUMNS_028
                and actual[key] == _column(_tokens(_SPAN_COLUMNS_028[key]))
            ):
                continue  # retained pre-039 layout, exact 028 spelling only
            if native and name == "spans" and key == "trace_name":
                # Only this complete native expression has a qualified equivalent.
                # database comes from the explicit target/currentDatabase check,
                # never an environment fallback or a stripped foreign qualifier.
                data_type, kind, expression = expected[key]
                qualified = tuple(
                    f"'{database}.trace_dict'" if token == "'trace_dict'" else token
                    for token in expression
                )
                if actual[key] == (data_type, kind, qualified):
                    continue
            raise BootstrapError(f"{name}.{key}: incompatible type/default expression")
    engine, engine_full, partition, sorting, primary, create_query = row
    wanted_engine = clauses["ENGINE"]
    physical_clauses = _clauses(_body(_tokens(create_query))[1])
    # MergeTree and MergeTree() have the same empty engine argument list.
    # engine_full can include the storage clauses, not just engine arguments.
    actual_engine = _clauses(("ENGINE", "=", *_tokens(engine_full)))["ENGINE"]
    if actual_engine[-2:] == ("(", ")"):
        actual_engine = actual_engine[:-2]
    if wanted_engine[-2:] == ("(", ")"):
        wanted_engine = wanted_engine[:-2]
    if engine != wanted_engine[0] or actual_engine != wanted_engine:
        raise BootstrapError(f"{name}: incompatible engine/version/tombstone")
    for label, value, wanted in (
        ("partition", partition, clauses.get("PARTITION", ())),
        ("sorting", sorting, clauses["ORDER"]),
        ("primary", primary, clauses.get("PRIMARY", clauses["ORDER"])),
    ):
        if _key(_tokens(value)) != _key(wanted):
            raise BootstrapError(f"{name}: incompatible {label} key")
    if "TTL" in physical_clauses:
        raise BootstrapError(f"{name}: unexpected TTL")
    if not native and indexes != expected_indexes:
        raise BootstrapError(f"{name}: incompatible skipping indexes")


def _source_definitions(
    source: SourceInventory, *, include_usage_schema: bool = True
) -> dict[str, str]:
    """Inspection-only profile from independent PG metadata, never executed.

    PeerDB owns all source columns and the ID-keyed transport layout. Only packaged
    additions are optional on the destination before their named migration. Keep
    the application's required column names without copying its old, lossy types.
    """
    required_tables = set(landing_tables(include_usage_schema=include_usage_schema))
    if not isinstance(source, SourceInventory) or set(source.tables) != required_tables:
        raise BootstrapError("complete PostgreSQL source schema required")
    result = {}
    derived = upgrade.MIGRATIONS["cdc_002_usage_eval_fields.sql"]
    for name, table in source.tables.items():
        if not isinstance(table, SourceTable):
            raise BootstrapError("invalid PostgreSQL source table profile")
        columns = dict(table.columns)
        required = {
            column
            for column in _table(LANDING[name])[0]
            if not column.startswith("_peerdb_") and (name, column) not in derived
        }
        if required - columns.keys():
            raise BootstrapError(f"{name}: missing application source columns")
        # Unlike derived fields, source-owned ADDs must reproduce the inspected PG type.
        for migration_name, cols in upgrade.MIGRATIONS.items():
            if migration_name in (
                upgrade.MIGRATION_NAME,
                "cdc_002_usage_eval_fields.sql",
            ):
                continue
            for (target, column), (expected_type, _, _) in cols.items():
                if target == name and columns[column] != expected_type:
                    raise BootstrapError(
                        f"{name}.{column}: expected PostgreSQL mapping {expected_type}"
                    )
        fields = [f"`{column}` {data_type}" for column, data_type in table.columns]
        fields.extend(
            f"`{column}` {data_type} {kind} {expression}"
            for (target, column), (data_type, kind, expression) in derived.items()
            if target == name
        )
        fields.extend(
            (
                "_peerdb_synced_at DateTime64(9) DEFAULT now64()",
                "_peerdb_is_deleted UInt8",
                "_peerdb_version UInt64",
            )
        )
        result[name] = (
            f"CREATE TABLE IF NOT EXISTS {name} ({', '.join(fields)}) "
            "ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) "
            f"ORDER BY ({', '.join(table.primary_key)})"
        )
    return result


def _check_dependent(name, row, ddl, *, client=None):
    actual = _tokens(row[-1])
    expected = _tokens(ddl)
    if "DICTIONARY" in expected[:4]:
        if row[0] != "Dictionary":
            raise BootstrapError(f"{name}: expected Dictionary")
        # Source USER/PASSWORD are deployment credentials injected at CREATE
        # (the server shows PASSWORD '[HIDDEN]'), not the packaged contract.
        actual = _tokens(without_dictionary_credentials(row[-1]))
        expected = _tokens(without_dictionary_credentials(ddl))
        actual_body, actual_tail = _body(actual)
        body, tail = _body(expected)
        if _groups(actual_body) != _groups(body) or _clauses(actual_tail) != _clauses(
            tail
        ):
            raise BootstrapError(f"{name}: incompatible dictionary definition/source")
    else:
        # Token offsets locate the delimiter without changing SQL spelling.
        # In particular, `c.id` is one identifier, unlike qualified c.id.
        start = next((m.end() for m in _TOKEN.finditer(row[-1]) if m[0] == "AS"), None)
        if row[0] != "View" or start is None:
            raise BootstrapError(f"{name}: incompatible view definition")
        actual_select = row[-1][start:].strip().removesuffix(";").rstrip()
        expected_select = _view_select(name, ddl)
        if actual_select == expected_select:
            return
        if client is None:
            raise BootstrapError(f"{name}: incompatible view definition")
        # Parse/format string parameters only; never execute the stored SELECT.
        # The server adds parentheses when persisting expressions. Its formatter
        # recognizes that spelling without relaxing source/predicate identity.
        rows = client.query(
            "SELECT formatQuerySingleLine(%(actual)s), formatQuerySingleLine(%(expected)s)",
            parameters={
                "actual": actual_select,
                "expected": expected_select,
            },
            settings={"readonly": 1, "max_threads": 1, "max_execution_time": 5},
        ).result_rows
        if (
            not isinstance(rows, (tuple, list))
            or len(rows) != 1
            or not isinstance(rows[0], (tuple, list))
            or len(rows[0]) != 2
            or any(not isinstance(value, str) or not value for value in rows[0])
        ):
            raise BootstrapError(f"{name}: invalid view formatter response")
        if rows[0][0] != rows[0][1]:
            raise BootstrapError(f"{name}: incompatible view definition")


def _view_select(name: str, ddl: str) -> str:
    """Extract only the two fixed packaged CREATE VIEW ... AS SELECT bodies."""
    match = (
        re.fullmatch(
            rf"\s*CREATE VIEW IF NOT EXISTS {name} AS\s+(SELECT\b[\s\S]*?);\s*",
            ddl,
        )
        if name in _VIEW_PREREQUISITES
        else None
    )
    if match is None or ";" in _TOKEN.findall(match[1]):
        raise BootstrapError(f"{name}: expected packaged view SELECT")
    return match[1].strip()


_DICTIONARY_PREFIX = "CREATE DICTIONARY IF NOT EXISTS "


def replace_dictionary_ddl(ddl: str) -> str:
    """``CREATE OR REPLACE`` form of one packaged additive dictionary CREATE."""
    statement = ddl.lstrip()
    if not statement.startswith(_DICTIONARY_PREFIX):
        raise BootstrapError("expected one packaged additive dictionary CREATE")
    return "CREATE OR REPLACE DICTIONARY " + statement[len(_DICTIONARY_PREFIX) :]


def stale_dictionary_credentials(
    rows, names, *, ch_user: str, ch_password: str
) -> tuple[str, ...]:
    """Existing dictionaries (in ``names`` order) whose CLICKHOUSE source was
    not created with ``ch_user`` and ``ch_password``. ``rows`` are system.tables
    rows ``(name, engine, ..., create_table_query)``. A dictionary created
    before credentials were injected reads its source as ``default`` with an
    empty password; one created before a password rotation, with the old one."""
    live = {
        row[0]: row[-1]
        for row in rows
        if row[0] in names
        and row[1] == "Dictionary"
        and isinstance(row[-1], str)
        and dictionary_credentials_outdated(row[-1], ch_user, ch_password)
    }
    return tuple(name for name in names if name in live)


def _stale_dependent_dictionaries(client, create, *, ch_user, ch_password):
    names = tuple(
        name for name in DEPENDENT if name not in _VIEW_PREREQUISITES and name in create
    )
    rows = client.query(
        """SELECT name, engine, engine_full, partition_key, sorting_key, primary_key, create_table_query
        FROM system.tables WHERE database = currentDatabase() AND name IN %(names)s""",
        parameters={"names": names},
        settings={"readonly": 1},
    ).result_rows
    return stale_dictionary_credentials(
        rows, names, ch_user=ch_user, ch_password=ch_password
    )


def _update_dictionary_credentials(client, create, *, ch_user, ch_password):
    """Re-create packaged dependent dictionaries lacking the source credentials
    (or holding a rotated-out password).

    Only with a password: without one the packaged, credential-free DDL is the
    correct definition. Dictionaries hold no data (a cache over their source);
    ``CREATE OR REPLACE`` swaps the definition atomically. Returns their names."""
    if not ch_password:
        return ()
    stale = _stale_dependent_dictionaries(
        client, create, ch_user=ch_user, ch_password=ch_password
    )
    for name in stale:
        client.command(
            with_dictionary_credentials(
                replace_dictionary_ddl(create[name]), ch_user, ch_password
            )
        )
    return stale


def _require_view_prerequisites(name, missing):
    absent = sorted(set(_VIEW_PREREQUISITES[name]) & set(missing))
    if absent:
        raise BootstrapError(f"{name}: missing view prerequisites {absent}")


def _infer_view_header(client, name, ddl) -> tuple[tuple[str, str], ...]:
    """Call only after physical prerequisite checks; caller bounds transport."""
    result = client.query(
        f"SELECT * FROM (\n{_view_select(name, ddl)}\n) LIMIT 0",
        settings={"readonly": 1, "max_threads": 1, "max_execution_time": 5},
    )
    names = getattr(result, "column_names", ())
    types = getattr(result, "column_types", ())
    rows = result.result_rows
    if (
        not isinstance(names, (tuple, list))
        or not isinstance(types, (tuple, list))
        or not names
        or len(names) != len(types)
        or any(not isinstance(n, str) or not n for n in names)
        or len(set(names)) != len(names)
        or any(
            not isinstance(getattr(t, "name", None), str) or not t.name for t in types
        )
        or not isinstance(rows, (tuple, list))
        or rows
    ):
        raise BootstrapError(f"{name}: invalid inferred view header")
    return tuple((n, t.name) for n, t in zip(names, types, strict=True))


def _check_view_columns(name, columns, header):
    # system.columns is ordered by physical position; preserve wrappers/precision
    # exactly as the server supplies them. Packaged views declare no defaults.
    if tuple((n, t) for n, (t, _, _) in columns.items()) != header or any(
        (kind, expression) != ("", "") for _, kind, expression in columns.values()
    ):
        raise BootstrapError(
            f"{name}: incompatible view output names/types/order/defaults"
        )


def inspect_bootstrap(
    client,
    *,
    database: str,
    inspect_mirrors: Callable[[], MirrorInventory],
    inspect_source: Callable[[], SourceInventory] | None = None,
    require_complete=False,
    include_usage_schema: bool = True,
) -> Inspection:
    """SELECT-only preflight; all existing objects checked before any CREATE."""
    create, native = _definitions(database, include_usage_schema=include_usage_schema)
    landing = set(landing_tables(include_usage_schema=include_usage_schema))
    if client.query(
        "SELECT currentDatabase()", settings={"readonly": 1}
    ).result_rows != [(database,)]:
        raise BootstrapError("client database does not match explicit target")
    names = tuple(create) + tuple(native) + ("schema_versions",)
    params = {"names": names}
    rows = client.query(
        """SELECT name, engine, engine_full, partition_key, sorting_key, primary_key, create_table_query
        FROM system.tables WHERE database = currentDatabase() AND name IN %(names)s""",
        parameters=params,
        settings={"readonly": 1},
    ).result_rows
    tables = {}
    for name, *row in rows:
        if name not in names or name in tables:
            raise BootstrapError("unexpected/duplicate table metadata")
        tables[name] = tuple(row)
    columns = {name: {} for name in tables}
    for name, column, *shape in client.query(
        """SELECT table, name, type, default_kind, default_expression FROM system.columns
        WHERE database = currentDatabase() AND table IN %(names)s
        ORDER BY table, position""",
        parameters=params,
        settings={"readonly": 1},
    ).result_rows:
        if name not in tables or column in columns[name]:
            raise BootstrapError("unexpected/duplicate column metadata")
        columns[name][column] = tuple(shape)
    indexes = {name: {} for name in tables}
    for name, index, expr, kind, granularity in client.query(
        """SELECT table, name, expr, type_full, granularity FROM system.data_skipping_indices
        WHERE database = currentDatabase() AND table IN %(names)s""",
        parameters=params,
        settings={"readonly": 1},
    ).result_rows:
        if name not in tables or index in indexes[name]:
            raise BootstrapError("unexpected/duplicate index metadata")
        indexes[name][index] = _tokens(f"{expr} TYPE {kind} GRANULARITY {granularity}")
    inventory = inspect_mirrors()
    if (
        not isinstance(inventory, MirrorInventory)
        or inventory.database != database
        or not isinstance(inventory.mappings, tuple)
        or any(
            not isinstance(pair, tuple)
            or len(pair) != 2
            or not all(isinstance(value, str) for value in pair)
            for pair in inventory.mappings
        )
    ):
        raise BootstrapError("complete mirror inventory for exact database required")
    seen = set()
    for mirror, destination in inventory.mappings:
        if (
            destination not in landing | RETAINED_LEGACY_LANDING
            or not mirror.strip()
            or destination in seen
        ):
            raise BootstrapError("unknown/duplicate mirror mapping")
        seen.add(destination)
        if destination in RETAINED_LEGACY_LANDING:
            continue
        # The inventory verifies actual endpoints and public source mappings.
        # A mirror's display name is not identity; one mirror may own many tables.
        if destination not in tables:
            raise BootstrapError(
                f"{destination}: mirror exists but destination is absent"
            )
    if inspect_source is not None:
        source = inspect_source()
        if (
            not isinstance(source, SourceInventory)
            or inventory.source is None
            or source.source != inventory.source
            or seen - RETAINED_LEGACY_LANDING != landing
        ):
            raise BootstrapError("all source-owned mappings and exact PG peer required")
        source_definitions = _source_definitions(
            source, include_usage_schema=include_usage_schema
        )
        # No source migration may compensate for incomplete replication.
        upgrade.inspect_source_fields(client)
    else:
        source_definitions = {}
    for name, ddl in native.items():
        if name not in tables:
            raise BootstrapError(
                f"{name}: missing native prerequisite; no native replay"
            )
        if name in _NATIVE_FILES:
            _check_table(
                name,
                tables[name],
                columns[name],
                indexes[name],
                ddl,
                database=database,
                native=True,
            )
        else:
            _check_dependent(name, tables[name], ddl, client=client)
    ledger = "schema_versions" in tables
    if ledger:
        _check_table(
            "schema_versions",
            tables["schema_versions"],
            columns["schema_versions"],
            indexes["schema_versions"],
            _LEDGER_DDL,
            database=database,
        )
    recorded = apply_schema.fetch_applied(client) if ledger else {}
    eligible = set()
    selected_migrations = migration_names(include_usage_schema=include_usage_schema)
    for migration_name in selected_migrations:
        added_columns = upgrade.MIGRATIONS[migration_name]
        prior = recorded.get(migration_name)
        if prior is not None:
            if prior != upgrade.migration_file(migration_name).sha256:
                raise BootstrapError("named CDC migration hash drift")
            if {table for table, _ in added_columns} - tables.keys():
                raise BootstrapError("recorded upgrade has missing destinations")
        elif not require_complete and (
            inspect_source is None or migration_name != upgrade.MIGRATION_NAME
        ):
            eligible.update(added_columns)
    required_migrations = set(selected_migrations)
    if inspect_source is not None:
        required_migrations.remove(upgrade.MIGRATION_NAME)
    all_recorded = required_migrations <= recorded.keys()
    for name, ddl in create.items():
        if name not in tables:
            continue
        if name in LANDING:
            _check_table(
                name,
                tables[name],
                columns[name],
                indexes[name],
                source_definitions.get(name, ddl),
                database=database,
                allow_additions=not require_complete,
                additions=eligible,
                source_owned=inspect_source is not None,
            )
        else:
            _check_dependent(name, tables[name], ddl, client=client)
    missing = tuple(name for name in create if name not in tables)
    if require_complete and (missing or not all_recorded):
        raise BootstrapError("incomplete CDC objects or named upgrade record")
    # All existing table and dictionary shapes (including native prerequisites)
    # have passed before the first inference. Never create a missing dependency
    # to make an existing view's expected header obtainable.
    for name in _VIEW_PREREQUISITES:
        if name in tables:
            _require_view_prerequisites(name, missing)
    for name in _VIEW_PREREQUISITES:
        if name in tables:
            _check_view_columns(
                name, columns[name], _infer_view_header(client, name, create[name])
            )
    return Inspection(missing, all_recorded, ledger)


def bootstrap_cdc(
    client,
    *,
    database: str,
    inspect_mirrors: Callable[[], MirrorInventory],
    applied_by: str,
    inspect_source: Callable[[], SourceInventory] | None = None,
    include_usage_schema: bool = True,
    ch_user: str = "default",
    ch_password: str = "",
) -> BootstrapResult:
    """One serialized apply, no retries/cleanup. Any failure stops subsequent DDL.

    With inspect_source, PeerDB-created tables are prerequisites, never CREATE or
    ALTER targets except for the packaged agent fields and optional derived eval fields.
    No cdc001 is applied or recorded. Without inspect_source the separately
    qualified canonical path is retained.

    ``ch_user``/``ch_password`` are the credentials the caller's client connects
    with. With a password, dependent dictionaries are created with them in their
    CLICKHOUSE source, and existing ones without them are re-created (only
    after the full contract passed), so dictGet does not authenticate as
    ``default`` with an empty password.
    """
    create, _ = _definitions(database, include_usage_schema=include_usage_schema)
    landing = landing_tables(include_usage_schema=include_usage_schema)
    before = inspect_bootstrap(
        client,
        database=database,
        inspect_mirrors=inspect_mirrors,
        inspect_source=inspect_source,
        include_usage_schema=include_usage_schema,
    )
    created = []
    for name in () if inspect_source is not None else landing:
        if name in before.missing:
            client.command(create[name])
            created.append(name)
    # IF NOT EXISTS may have raced an incompatible CREATE: inspect again before ADD.
    middle = inspect_bootstrap(
        client,
        database=database,
        inspect_mirrors=inspect_mirrors,
        inspect_source=inspect_source,
        include_usage_schema=include_usage_schema,
    )
    if set(middle.missing) & set(landing):
        raise BootstrapError("landing CREATE did not establish its postcondition")
    # Inspect every migration before any ADD, so an incompatible later upgrade cannot
    # leave a newly applied earlier one behind. Do not replay native migrations.
    states = [
        upgrade.inspect_upgrade(client, migration_name=name)
        for name in migration_names(include_usage_schema=include_usage_schema)
        if inspect_source is None or name != upgrade.MIGRATION_NAME
    ]
    if any(not state.recorded for state in states) and not middle.ledger_present:
        apply_schema.ensure_versions_table(client)
    for state in states:
        if not state.recorded:
            apply_schema.apply_file(
                client,
                state.migration,
                applied_by,
                ch_user=ch_user,
                ch_password=ch_password,
            )
        if not upgrade.inspect_upgrade(
            client, migration_name=state.migration.path.name, require_complete=True
        ).recorded:
            raise BootstrapError("named upgrade record missing after apply")
    for name in DEPENDENT:
        if name in middle.missing:
            if name in _VIEW_PREREQUISITES:
                # Earlier additive CREATEs may have been ignored or raced. Read
                # and verify their physical state before asking for this header.
                ready = inspect_bootstrap(
                    client,
                    database=database,
                    inspect_mirrors=inspect_mirrors,
                    inspect_source=inspect_source,
                    include_usage_schema=include_usage_schema,
                )
                _require_view_prerequisites(name, ready.missing)
                _infer_view_header(client, name, create[name])
            client.command(
                with_dictionary_credentials(create[name], ch_user, ch_password)
            )
            created.append(name)
            if name in _VIEW_PREREQUISITES:
                # Fresh inference + actual physical comparison, before proceeding
                # to later CREATEs. No cached fixture/header or repair fallback.
                after = inspect_bootstrap(
                    client,
                    database=database,
                    inspect_mirrors=inspect_mirrors,
                    inspect_source=inspect_source,
                    include_usage_schema=include_usage_schema,
                )
                if name in after.missing:
                    raise BootstrapError(
                        f"{name}: view CREATE did not establish its postcondition"
                    )
    inspect_bootstrap(
        client,
        database=database,
        inspect_mirrors=inspect_mirrors,
        require_complete=True,
        inspect_source=inspect_source,
        include_usage_schema=include_usage_schema,
    )
    repaired = _update_dictionary_credentials(
        client, create, ch_user=ch_user, ch_password=ch_password
    )
    if repaired:
        inspect_bootstrap(
            client,
            database=database,
            inspect_mirrors=inspect_mirrors,
            require_complete=True,
            inspect_source=inspect_source,
            include_usage_schema=include_usage_schema,
        )
        if _stale_dependent_dictionaries(
            client, create, ch_user=ch_user, ch_password=ch_password
        ):
            raise BootstrapError(
                "dictionary source credentials not visible after re-create"
            )
    return BootstrapResult(
        tuple(created) + repaired, any(not state.recorded for state in states)
    )
