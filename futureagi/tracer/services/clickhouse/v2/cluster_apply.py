"""Checkpointed ON CLUSTER execution; never replay destructive historical SQL.

ON CLUSTER is not a transaction. A failed/timed-out step has no receipt and may
already exist on some hosts. Re-running that exact additive step finishes it.
The operator owns an exclusive schema window (stop ingestion during bootstrap).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .cluster_runtime import CLUSTER_DDL_SETTINGS
from .cluster_schema import (
    ClusterSchemaError,
    ClusterTopology,
    SchemaStep,
    dictionary_collection,
    engine_signature,
    read_settings,
    with_dictionary_collection,
)

DDL_SETTINGS = dict(CLUSTER_DDL_SETTINGS)
_LEDGER = "cluster_schema_versions"
# Upper-bounded (not exact) profile values: a stricter staleness bound is safe.
_CEILINGS = frozenset({"max_replica_delay_for_distributed_queries"})


@dataclass(frozen=True)
class Principal:
    """A ClickHouse login an application component actually uses.

    ``writes``: must carry the synchronous quorum write profile and be able to
    write. ``reads``: must carry the global read / bounded-staleness profile.
    ``readonly``: the component declares the login read-only (a server-locked
    reader profile); the session must prove it (``readonly`` != 0), and the
    same login can then not also be declared a writer.
    """

    role: str
    user: str
    password: str = field(default="", repr=False, compare=False)
    writes: bool = False
    reads: bool = True
    readonly: bool = False
    # Fully qualified logical destinations, not physical/MV tables or db.*.
    # Explicit even before bootstrap: CHECK GRANT does not require objects to
    # exist. A writer without a destination inventory is never certified.
    insert_destinations: tuple[tuple[str, str], ...] = ()


def _check_insert_authority(session, principal):
    """Ask the authenticated server session, including its enabled roles.

    ClickHouse 25.3 CHECK GRANT returns one UInt8 (0/1), including for names
    that do not yet exist. This permits narrowly pre-granted bootstrap/upgrade
    destinations without issuing an INSERT or granting database-wide rights.
    """
    if not principal.insert_destinations:
        raise ClusterSchemaError(f"{principal.role}: writer has no INSERT destinations")
    for database, table in principal.insert_destinations:
        # All supported schema identifiers are plain; reject wildcards and SQL
        # rather than letting a declaration turn a scoped check into db.*.
        if any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", name)
            for name in (database, table)
        ):
            raise ClusterSchemaError(f"{principal.role}: invalid INSERT destination")
        try:
            rows = session.query(
                f"CHECK GRANT INSERT ON `{database}`.`{table}`"
            ).result_rows
            allowed = (
                isinstance(rows, list | tuple)
                and len(rows) == 1
                and isinstance(rows[0], list | tuple)
                and len(rows[0]) == 1
                and type(rows[0][0]) is int
                and rows[0][0] == 1
            )
        except Exception:  # noqa: BLE001 - redact any driver failure
            # Driver failures can contain credentials/query text; never echo.
            raise ClusterSchemaError(
                f"{principal.role}: INSERT permission check failed for {database}.{table}"
            ) from None
        if not allowed:
            raise ClusterSchemaError(
                f"{principal.role}: INSERT permission not established for {database}.{table}"
            )


def http_session_factory(host, port, *, timeout=30):
    """Open a session as a principal on the configured endpoint (HTTP)."""

    def connect(principal: Principal):
        import clickhouse_connect

        return clickhouse_connect.get_client(
            host=host,
            port=int(port),
            username=principal.user,
            password=principal.password,
            send_receive_timeout=timeout,
        )

    return connect


def write_profile(topology: ClusterTopology) -> dict[str, str]:
    return {
        "async_insert": "0",
        "distributed_foreground_insert": "1",
        "insert_quorum": str(topology.insert_quorum),
        "insert_deduplicate": "1",
        "deduplicate_blocks_in_dependent_materialized_views": "1",
    }


def read_profile(env=None) -> dict[str, str]:
    return {name: str(value) for name, value in read_settings(env).items()}


def _profile_problems(values: dict, required: dict) -> list[str]:
    problems = []
    for name, expected in required.items():
        actual = values.get(name)
        if name in _CEILINGS:
            ok = (
                actual is not None
                and actual.isdigit()
                and 1 <= int(actual) <= int(expected)
            )
        else:
            ok = actual == expected
        if not ok:
            problems.append(name)
    return problems


def _rows(client, sql, parameters=None):
    return client.query(
        sql, parameters=parameters or {}, settings={"skip_unavailable_shards": 0}
    ).result_rows


def preflight(
    client,
    topology: ClusterTopology,
    *,
    principals: Iterable[Principal] = (),
    connect: Callable[[Principal], object] | None = None,
):
    """Require every declared node, correct shard/replica macros and replication.

    ``principals`` are the logins the application actually uses; each one is
    validated on its own session (see ``validate_principals``).
    """
    rows = _rows(
        client,
        "SELECT shard_num, replica_num, internal_replication FROM system.clusters WHERE cluster = %(cluster)s",
        {"cluster": topology.cluster},
    )
    expected = {
        (s, r)
        for s in range(1, topology.shards + 1)
        for r in range(1, topology.replicas + 1)
    }
    if {(int(s), int(r)) for s, r, _ in rows} != expected or not all(
        row[2] for row in rows
    ):
        raise ClusterSchemaError(
            "remote_servers must match the declared shards/replicas with internal_replication=true"
        )
    macros = _rows(
        client,
        f"SELECT hostName(), macro, substitution FROM clusterAllReplicas('{topology.cluster}', system.macros) WHERE macro IN ('shard', 'replica')",
    )
    hosts: dict[str, dict[str, str]] = {}
    for host, key, value in macros:
        hosts.setdefault(host, {})[key] = value
    identities = {(m.get("shard"), m.get("replica")) for m in hosts.values()}
    if (
        len(hosts) != topology.shards * topology.replicas
        or len(identities) != len(hosts)
        or any(None in pair or "" in pair for pair in identities)
    ):
        raise ClusterSchemaError(
            "all nodes must be reachable with unique (shard, replica) macros"
        )
    by_shard: dict[str, set[str]] = {}
    for shard, replica in identities:
        # None and "" were refused above; macros are text.
        by_shard.setdefault(str(shard), set()).add(str(replica))
    if len(by_shard) != topology.shards or any(
        len(rs) != topology.replicas for rs in by_shard.values()
    ):
        raise ClusterSchemaError(
            "Keeper shard macros do not match the declared topology"
        )
    mapping = _rows(
        client,
        f"SELECT hostName(), shard_num FROM clusterAllReplicas('{topology.cluster}', system.clusters) WHERE cluster = %(cluster)s AND is_local",
        {"cluster": topology.cluster},
    )
    if len(mapping) != len(hosts) or any(
        str(shard) != hosts.get(host, {}).get("shard") for host, shard in mapping
    ):
        raise ClusterSchemaError(
            "remote_servers shard ordinal must match each node's shard macro"
        )
    required = {**write_profile(topology), **read_profile()}
    settings = _rows(
        client,
        f"SELECT hostName(), name, value FROM clusterAllReplicas('{topology.cluster}', system.settings) WHERE name IN %(names)s",
        {"names": tuple(required)},
    )
    by_host: dict[str, dict[str, str]] = {}
    for host, name, value in settings:
        by_host.setdefault(host, {})[name] = str(value)
    if (
        len(settings) != len(hosts) * len(required)
        or set(by_host) != set(hosts)
        or any(_profile_problems(values, required) for values in by_host.values())
    ):
        raise ClusterSchemaError(
            "all cluster users require the documented synchronous write and global-read profile"
        )
    validate_principals(client, topology, principals, connect, hosts=set(hosts))
    return len(hosts)


def validate_principals(client, topology, principals, connect, *, hosts=None):
    """Validate each application login on its own session, fail closed.

    The administrative ``clusterAllReplicas`` check above observes the remote
    ``remote_servers`` user, not the logins that writers/readers authenticate
    as. For each principal: it must exist on every node; the access/profile
    configuration must be identical on every node (so one session's effective
    profile is the profile on every node); and an actual session as that
    principal must report the required write and/or read profile. Writers must
    also report ``readonly=0`` AND prove effective INSERT authority for every
    declared logical destination via CHECK GRANT on that same session. Neither
    identical empty grants nor matching roles establish authority. Credentials
    are never logged. This is a point-in-time check; later revocation still
    causes application writes to fail.
    """
    principals = tuple(principals)
    merged: dict[str, Principal] = {}
    for principal in principals:
        if not principal.user:
            raise ClusterSchemaError(
                f"{principal.role}: ClickHouse user is not configured"
            )
        prior = merged.get(principal.user)
        if prior is not None and prior.password != principal.password:
            raise ClusterSchemaError(
                f"{principal.role}: one ClickHouse user is configured with two credentials"
            )
        candidate = Principal(
            role=principal.role if prior is None else f"{prior.role}+{principal.role}",
            user=principal.user,
            password=principal.password,
            writes=principal.writes or (prior is not None and prior.writes),
            reads=principal.reads or (prior is not None and prior.reads),
            readonly=principal.readonly or (prior is not None and prior.readonly),
            insert_destinations=tuple(
                sorted(
                    set(principal.insert_destinations)
                    | (set(prior.insert_destinations) if prior is not None else set())
                )
            ),
        )
        if candidate.writes and candidate.readonly:
            raise ClusterSchemaError(
                f"{candidate.role}: one ClickHouse user is declared both read-only and a writer"
            )
        merged[principal.user] = candidate
    # Check each declaration, not only the union: another role sharing the
    # login must not hide a writer whose destination inventory was omitted.
    if any(p.writes and not p.insert_destinations for p in principals):
        raise ClusterSchemaError("writer has no INSERT destinations")
    if not merged:
        return []
    if connect is None:
        raise ClusterSchemaError("principal validation requires a session factory")
    expected_hosts = topology.shards * topology.replicas
    users = _rows(
        client,
        f"SELECT hostName(), name FROM clusterAllReplicas('{topology.cluster}', system.users) WHERE name IN %(names)s",
        {"names": tuple(sorted(merged))},
    )
    present: dict[str, set[str]] = {}
    for host, name in users:
        present.setdefault(name, set()).add(host)
    observed = set().union(*present.values()) if present else set()
    for name, principal in merged.items():
        if len(present.get(name, ())) != expected_hosts:
            raise ClusterSchemaError(
                f"{principal.role}: principal is not defined on every cluster node"
            )
    if hosts is not None and observed != set(hosts):
        raise ClusterSchemaError(
            "principal nodes differ from the cluster macro inventory"
        )
    elements = _rows(
        client,
        "SELECT hostName(), profile_name, user_name, role_name, index, setting_name, value, "
        "min, max, writability, inherit_profile FROM "
        f"clusterAllReplicas('{topology.cluster}', system.settings_profile_elements)",
    )
    access: dict[str, list[str]] = {host: [] for host in observed}
    for host, *element in elements:
        access.setdefault(host, []).append(repr(tuple(element)))
    if (
        len({tuple(sorted(rows)) for rows in access.values()}) > 1
        or set(access) != observed
    ):
        raise ClusterSchemaError(
            "settings profiles differ between cluster nodes; one node's profile is not the cluster's"
        )
    # Equal profile definitions alone do not imply equal effective settings.
    # Include assignment selectors, default-role activation, the entire nested
    # role graph and privileges. Compare names, not node-local random UUIDs.
    # Credential material never leaves the server: only its digest is compared,
    # and neither catalog values nor digests are included in errors/logs.
    catalogs = {
        "user defaults": (
            "system.users",
            "name, default_roles_all, arraySort(default_roles_list), arraySort(default_roles_except)",
        ),
        "authentication": (
            "system.users",
            "name, auth_type, hex(SHA256(toString(auth_params))), arraySort(host_ip), arraySort(host_names), arraySort(host_names_regexp), arraySort(host_names_like)",
        ),
        "role grants": (
            "system.role_grants",
            "user_name, role_name, granted_role_name, granted_role_is_default, with_admin_option",
        ),
        "profile assignments": (
            "system.settings_profiles",
            "name, apply_to_all, arraySort(apply_to_list), arraySort(apply_to_except)",
        ),
        "privilege grants": (
            "system.grants",
            "user_name, role_name, access_type, database, table, column, is_partial_revoke, grant_option",
        ),
    }
    for label, (catalog, columns) in catalogs.items():
        rows = _rows(
            client,
            f"SELECT hostName(), {columns} FROM clusterAllReplicas('{topology.cluster}', {catalog})",
        )
        by_host: dict[str, list[str]] = {host: [] for host in observed}
        for host, *values in rows:
            by_host.setdefault(host, []).append(repr(tuple(values)))
        if (
            set(by_host) != observed
            or len({tuple(sorted(values)) for values in by_host.values()}) != 1
        ):
            raise ClusterSchemaError(
                f"{label} differ between cluster nodes; effective principals are not equivalent"
            )
    write, read = write_profile(topology), read_profile()
    required_names = tuple(sorted({*write, *read, "readonly"}))
    checked = []
    for principal in merged.values():
        session = connect(principal)
        try:
            values = {
                name: str(value)
                for name, value in session.query(
                    "SELECT name, value FROM system.settings WHERE name IN %(names)s",
                    parameters={"names": required_names},
                ).result_rows
            }
            problems = []
            if principal.writes:
                problems += _profile_problems(values, write)
                if values.get("readonly") != "0":
                    problems.append("readonly")
            if principal.reads:
                problems += _profile_problems(values, read)
            if principal.readonly and values.get("readonly") in (None, "", "0"):
                problems.append("readonly (declared read-only, session can write)")
            if problems:
                raise ClusterSchemaError(
                    f"{principal.role}: principal profile violates the cluster contract "
                    f"({', '.join(sorted(set(problems)))})"
                )
            if principal.writes:
                _check_insert_authority(session, principal)
        finally:
            close = getattr(session, "close", None)
            if close is not None:
                close()
        checked.append(principal.role)
    return checked


def require_dictionary_collection(client, topology, collection):
    """The dictionary credential source must exist on every node before DDL."""
    rows = _rows(
        client,
        f"SELECT hostName() FROM clusterAllReplicas('{topology.cluster}', system.named_collections) WHERE name = %(name)s",
        {"name": collection},
    )
    if len({row[0] for row in rows}) != topology.shards * topology.replicas:
        raise ClusterSchemaError(
            f"named collection {collection} must be defined in the server config of every node "
            "(and visible to the administrative user) before dictionaries are created"
        )


def live_objects(client, topology):
    return _rows(
        client,
        f"SELECT hostName(), name, engine, engine_full FROM clusterAllReplicas('{topology.cluster}', system.tables) WHERE database = %(database)s",
        {"database": topology.database},
    )


def verify(client, topology, steps, *, complete=True):
    expected = {step.name: step for step in steps if step.engine}
    found: dict[str, set[str]] = {}
    for host, name, engine, engine_full in live_objects(client, topology):
        if name not in expected:
            continue
        step = expected[name]
        if engine != step.engine:
            raise ClusterSchemaError(
                f"{name}: engine mismatch on {host}; use a new database"
            )
        if engine.startswith("Replicated"):
            # The server substitutes macros in system.replicas, but preserves
            # them in engine_full. A foreign table path must never be adopted.
            path = f"'{topology.keeper_prefix}/{topology.database}/{{shard}}/{name}'"
            if path not in engine_full or "'{replica}'" not in engine_full:
                raise ClusterSchemaError(f"{name}: foreign Keeper path on {host}")
        if engine.startswith("Replicated") or engine == "Distributed":
            if engine_signature(engine_full) != engine_signature(step.sql):
                raise ClusterSchemaError(
                    f"{name}: full replication/routing engine differs on {host}"
                )
        found.setdefault(name, set()).add(host)
    if complete:
        missing = [
            name
            for name in expected
            if len(found.get(name, ())) != topology.shards * topology.replicas
        ]
        if missing:
            raise ClusterSchemaError(
                f"schema incomplete across the cluster: {', '.join(missing)}"
            )


def executed_sql(step: SchemaStep, collection: str) -> str:
    """The statement actually sent for ``step`` (checksums cover ``step.sql``)."""
    if step.engine == "Dictionary":
        return str(with_dictionary_collection(step.sql, collection))
    return step.sql


def apply_plan(
    client,
    topology,
    steps: list[SchemaStep],
    *,
    principals: Iterable[Principal] = (),
    connect: Callable[[Principal], object] | None = None,
    collection: str | None = None,
):
    """Apply ``steps`` once each. No credential is accepted or emitted here:
    dictionaries authenticate through the node-local named collection."""
    preflight(client, topology, principals=principals, connect=connect)
    collection = collection or dictionary_collection()
    live = live_objects(client, topology)
    has_ledger = any(name == _LEDGER for _, name, _, _ in live)
    expected = {step.name for step in steps}
    if not has_ledger and any(name in expected for _, name, _, _ in live):
        raise ClusterSchemaError(
            "refusing an unowned existing schema; stage cluster migration in a new database"
        )
    verify(client, topology, steps, complete=False)
    ledger_path = f"'{topology.keeper_prefix}/{topology.database}/schema-ledger'"
    if any(
        name == _LEDGER
        and (
            engine != "ReplicatedMergeTree"
            or ledger_path not in ddl
            or "'{shard}-{replica}'" not in ddl
        )
        for _, name, engine, ddl in live
    ):
        raise ClusterSchemaError(
            "foreign schema ledger; refusing to adopt migration history"
        )
    client.command(
        f"CREATE DATABASE IF NOT EXISTS {topology.database} {topology.on_cluster}",
        settings=DDL_SETTINGS,
    )
    # One global replication group for receipts, unlike data (one per shard).
    # Both macros form the ledger replica identity, even when replica labels are
    # reused across shards. No per-shard ledger can incorrectly skip another.
    client.command(
        f"CREATE TABLE IF NOT EXISTS {topology.database}.{_LEDGER} {topology.on_cluster} "
        "(identity String, step String, sha256 FixedString(64), applied_at DateTime64(6) DEFAULT now64(6)) "
        f"ENGINE = ReplicatedMergeTree('{topology.keeper_prefix}/{topology.database}/schema-ledger', '{{shard}}-{{replica}}') "
        "ORDER BY (identity, step, applied_at)",
        settings=DDL_SETTINGS,
    )
    history = _rows(
        client, f"SELECT identity, step, sha256 FROM {topology.database}.{_LEDGER}"
    )
    applied: dict[str, str] = {}
    for identity, step, digest in history:
        if identity != topology.identity:
            raise ClusterSchemaError(
                "installed topology differs; shard-count/path changes require a new database"
            )
        digest = digest.decode() if isinstance(digest, bytes) else digest
        if step in applied and applied[step] != digest:
            raise ClusterSchemaError("conflicting migration receipts")
        applied[step] = digest
    # Validate ALL hashes before issuing ANY step (not half a migration first).
    for step in steps:
        if step.key in applied and applied[step.key] != step.checksum:
            raise ClusterSchemaError(f"immutable cluster migration changed: {step.key}")
    pending = [step for step in steps if step.key not in applied]
    if any(step.engine == "Dictionary" for step in pending):
        require_dictionary_collection(client, topology, collection)
    count = 0
    for step in pending:
        client.command(executed_sql(step, collection), settings=DDL_SETTINGS)
        verify(client, topology, [step])
        client.insert(
            f"{topology.database}.{_LEDGER}",
            [[topology.identity, step.key, step.checksum]],
            column_names=["identity", "step", "sha256"],
            settings={
                "async_insert": 0,
                "insert_quorum": "auto",
                "insert_quorum_timeout": 120000,
            },
        )
        count += 1
    verify(client, topology, steps)
    return count
