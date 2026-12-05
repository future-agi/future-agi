"""Cluster adaptation for the existing PostgreSQL outbox, not a second writer."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace

from tracer.services.clickhouse import oss_cdc_bootstrap as core

from .cluster_apply import (
    DDL_SETTINGS,
    Principal,
    apply_plan,
    http_session_factory,
    preflight,
    validate_principals,
    verify,
)
from .cluster_schema import ClusterTopology, compile_definitions


@dataclass(frozen=True)
class ClusterCDCResult:
    created: tuple[str, ...]


def cdc_plan(source, topology, *, include_usage_schema):
    definitions = core._source_definitions(
        source, include_usage_schema=include_usage_schema
    )
    declarations, _ = core._definitions(
        topology.database, include_usage_schema=include_usage_schema
    )
    definitions.update({name: declarations[name] for name in core.DEPENDENT})
    # Source additions have their own source-profile identity. Existing objects
    # are strictly inspected and only missing PG columns can be added; neither
    # a new profile hash nor IF NOT EXISTS authorizes engine/key/type changes.
    ordered = [definitions[name] for name in sorted(definitions)]
    digest = hashlib.sha256("\n".join(ordered).encode()).hexdigest()[:16]
    if any(table.primary_key != ("id",) for table in source.tables.values()):
        raise core.BootstrapError(
            "cluster CDC requires immutable single-column id keys"
        )
    return compile_definitions(
        ordered,
        topology,
        version=f"cdc-v1-{digest}",
        shard_keys=dict.fromkeys(source.tables, "cityHash64(id)"),
    )


def verify_columns(client, topology, steps, *, allow_missing_additions=False):
    physical = {
        step.name: step for step in steps if step.engine.startswith("Replicated")
    }
    from tracer.services.clickhouse.oss_native_bootstrap import _table_parts

    planned_additions = set()
    for step in steps:
        if step.engine or step.name not in physical:
            continue
        addition = re.search(
            r" ADD COLUMN IF NOT EXISTS ([A-Za-z_][A-Za-z_0-9]* [\s\S]+)$", step.sql
        )
        if addition:
            original = physical[step.name]
            head, entries, tail = _table_parts(original.sql)
            planned_additions.add((step.name, addition[1].split()[0]))
            entries.append(addition[1])
            physical[step.name] = replace(
                original, sql=head + "(" + ",".join(entries) + ")" + tail
            )
    columns: dict[tuple[str, str], dict[str, tuple[str, str, str]]] = {}
    for host, table, name, data_type, kind, expression in client.query(
        f"SELECT hostName(), table, name, type, default_kind, default_expression FROM clusterAllReplicas('{topology.cluster}', system.columns) WHERE database = %(database)s AND table IN %(tables)s",
        parameters={
            "database": topology.database,
            "tables": tuple(physical)
            + tuple(name.removesuffix("_local") for name in physical),
        },
        settings={"skip_unavailable_shards": 0},
    ).result_rows:
        columns.setdefault((host, table), {})[name] = (data_type, kind, expression)
    for (host, table), shape in columns.items():
        if table not in physical:
            continue
        logical = columns.get((host, table.removesuffix("_local")))
        if logical is None:
            continue  # partial bootstrap; apply_plan checks complete object coverage
        missing = set(shape) - set(logical)
        permitted = (
            {field for name, field in planned_additions if name == table}
            if allow_missing_additions
            else set()
        )
        if (
            missing - permitted
            or set(logical) - set(shape)
            or any(
                shape[field] != logical[field] for field in set(shape) & set(logical)
            )
        ):
            raise core.BootstrapError(
                f"{table}: Distributed columns differ from physical storage on {host}"
            )
    for host, table, *row in client.query(
        f"SELECT hostName(), name, engine, engine_full, partition_key, sorting_key, primary_key, create_table_query FROM clusterAllReplicas('{topology.cluster}', system.tables) WHERE database = %(database)s AND name IN %(tables)s",
        parameters={"database": topology.database, "tables": tuple(physical)},
        settings={"skip_unavailable_shards": 0},
    ).result_rows:
        # Constraints are not columns. The shared native compatibility reader
        # predates the catalog CHECK constraints; keep its column/key contract.
        head, entries, tail = _table_parts(physical[table].sql)
        ddl = (
            head
            + "("
            + ",".join(
                entry for entry in entries if not entry.startswith("CONSTRAINT ")
            )
            + ")"
            + tail
        )
        _, live_entries, _ = _table_parts(row[-1])
        expected_constraints = {
            core._tokens(entry) for entry in entries if entry.startswith("CONSTRAINT ")
        }
        live_constraints = {
            core._tokens(entry)
            for entry in live_entries
            if entry.startswith("CONSTRAINT ")
        }
        if expected_constraints != live_constraints:
            raise core.BootstrapError(
                f"{table}: incompatible CHECK constraints on {host}"
            )
        is_cdc = physical[table].key.startswith("cdc-v1-")
        core._check_table(
            table.removesuffix("_local") if is_cdc else table,
            row,
            columns.get((host, table), {}),
            {},
            ddl,
            database=topology.database,
            native=not is_cdc,
            source_owned=True,
            allow_additions=allow_missing_additions,
            additions=planned_additions,
        )


def _cdc_principal(config, source):
    # Outbox drain/snapshot/reconcile write only the discovered landing tables,
    # not dependent MVs/dictionaries or their physical *_local counterparts.
    return Principal(
        "cdc-writer",
        config.ch_user,
        config.ch_password,
        writes=True,
        insert_destinations=tuple(
            (config.destination.database, name) for name in sorted(source.tables)
        ),
    )


def _cdc_sessions(config):
    # Resolved when a session is opened, not when the preflight is planned.
    return lambda principal: http_session_factory(
        config.destination.host, config.http_port
    )(principal)


def apply_cdc(client, source, *, config, pg):
    from tracer.services.clickhouse.oss_outbox_cdc import add_source_columns

    topology = ClusterTopology.from_env(config.destination.database)
    steps = cdc_plan(source, topology, include_usage_schema=config.include_usage_schema)
    preflight(
        client,
        topology,
        principals=[_cdc_principal(config, source)],
        connect=_cdc_sessions(config),
    )
    verify(client, topology, steps, complete=False)
    # The destination database is explicit: the administrative client's current
    # database is unrelated to it (the bootstrap connects to ``default``).
    existing = {
        row[0]
        for row in client.query(
            "SELECT name FROM system.tables WHERE database = %(database)s AND engine = 'Distributed'",
            parameters={"database": topology.database},
        ).result_rows
    }
    added = []
    for name, table in source.tables.items():
        if name in existing:
            present = [
                row[0]
                for row in client.query(
                    f"SELECT name FROM clusterAllReplicas('{topology.cluster}', system.columns) WHERE database = %(database)s AND table IN %(tables)s GROUP BY name HAVING uniqExact(tuple(hostName(), table)) = %(copies)s",
                    parameters={
                        "database": topology.database,
                        "tables": (name, name + "_local"),
                        "copies": 2 * topology.shards * topology.replicas,
                    },
                    settings={"skip_unavailable_shards": 0},
                ).result_rows
            ]
            added += add_source_columns(
                pg, client, name, table, present, database=topology.database
            )
    verify_columns(client, topology, steps)
    # Dictionaries authenticate through the node-local named collection: no
    # credential is passed into (or emitted by) the replicated DDL.
    apply_plan(client, topology, steps)
    verify_columns(client, topology, steps)
    created = tuple(name for name in source.tables if name not in existing)
    return created, added, ClusterCDCResult(tuple(core.DEPENDENT))


def check_cdc(client, source, *, config):
    topology = ClusterTopology.from_env(config.destination.database)
    steps = cdc_plan(source, topology, include_usage_schema=config.include_usage_schema)
    preflight(
        client,
        topology,
        principals=[_cdc_principal(config, source)],
        connect=_cdc_sessions(config),
    )
    verify(client, topology, steps)
    verify_columns(client, topology, steps)


def add_column(client, table, column, data_type, *, database=None):
    """Both ALTERs are additive/retryable; only the outbox owns source columns.

    ``database`` is the destination the caller resolved (``apply_cdc`` passes its
    own); only without one does the process environment decide.
    """
    topology = ClusterTopology.from_env(database)
    for name in (table + "_local", table):
        client.command(
            f"ALTER TABLE {topology.database}.{name} {topology.on_cluster} ADD COLUMN IF NOT EXISTS `{column}` {data_type}",
            settings=DDL_SETTINGS,
        )


def salted_sha256_auth(password, salt=None):
    """``IDENTIFIED`` clause carrying only a salted SHA-256 digest.

    ON CLUSTER DDL (including substituted query parameters) is stored in the
    Keeper DDL queue. Sending ``sha256_hash`` with a random salt means the
    plaintext password never enters replicated DDL; ClickHouse verifies
    ``sha256(password || salt)``.
    """
    import secrets

    salt = salt or secrets.token_hex(16)
    if not salt.isalnum():
        raise ValueError("salt must be alphanumeric")
    digest = hashlib.sha256((password + salt).encode()).hexdigest()
    return f"IDENTIFIED WITH sha256_hash BY '{digest}' SALT '{salt}' HOST ANY"


def apply_observed_catalog(
    client, *, database, writer_password, reader_password, connect=None
):
    """Provision the observed-attribute catalog and its two logins.

    ``connect`` opens a session as a catalog principal; after provisioning each
    one is validated against its required profile on its own session.
    """
    from pathlib import Path

    from .apply_schema_rewriter import split_statements

    topology = ClusterTopology.from_env(database)
    definitions = split_statements(
        (Path(__file__).with_name("observed_catalog") / "schema.sql").read_text()
    )
    steps = compile_definitions(definitions, topology, version="observed-v1")
    verify_columns(client, topology, steps)
    apply_plan(client, topology, steps)
    verify_columns(client, topology, steps)
    for user, password, readonly in (
        ("observed_catalog_writer", writer_password, ""),
        ("observed_catalog_reader", reader_password, " SETTINGS readonly=2"),
    ):
        if not password:
            raise core.BootstrapError(f"{user}: a non-empty password is required")
        auth = salted_sha256_auth(password)
        client.command(
            f"CREATE USER IF NOT EXISTS {user} {topology.on_cluster} {auth}",
            settings=DDL_SETTINGS,
        )
        client.command(
            f"ALTER USER {user} {topology.on_cluster} {auth}{readonly}",
            settings=DDL_SETTINGS,
        )
        privileges = "SELECT" if readonly else "SELECT, INSERT"
        for table in ("observed_attribute_keys", "observed_attribute_values"):
            client.command(
                f"GRANT {topology.on_cluster} {privileges} ON {database}.{table} TO {user}",
                settings=DDL_SETTINGS,
            )
            # Distributed may execute its local replica under the initiating
            # principal. Both roles need the same narrowly scoped source read;
            # this never grants the reader INSERT or access to another dataset.
            client.command(
                f"GRANT {topology.on_cluster} SELECT ON {database}.{table}_local TO {user}",
                settings=DDL_SETTINGS,
            )
        if not readonly:
            for metadata in ("system.tables", "system.replicas"):
                client.command(
                    f"GRANT {topology.on_cluster} SELECT ON {metadata} TO {user}",
                    settings=DDL_SETTINGS,
                )
    validate_principals(
        client,
        topology,
        [
            Principal(
                "catalog-writer",
                "observed_catalog_writer",
                writer_password,
                writes=True,
                insert_destinations=tuple(
                    (database, table)
                    for table in (
                        "observed_attribute_keys",
                        "observed_attribute_values",
                    )
                ),
            ),
            # Created with SETTINGS readonly=2 above: its session must prove it.
            Principal(
                "catalog-reader",
                "observed_catalog_reader",
                reader_password,
                readonly=True,
            ),
        ],
        connect,
    )
