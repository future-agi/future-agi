"""Cluster-mode runtime policy for every Python ClickHouse write and maintenance statement.

Standard library only: the standalone backfill script imports this module by
file path (no Django, no package-relative imports). Single-node installs are
untouched: every helper returns the exact pre-existing statement/call when
``CH_CLUSTER_ENABLED`` is not set.

Writes
    ``durable_insert`` / ``durable_raw_insert`` / ``durable_command`` are the one
    write primitive. In cluster mode each statement carries the durability
    settings explicitly (synchronous, foreground Distributed forwarding, the
    configured insert quorum, block deduplication including dependent MVs), so a
    statement never depends on whichever server profile the principal happens to
    have. A caller asking for a weaker value fails closed.

Maintenance
    Distributed tables do not support OPTIMIZE/mutations. In cluster mode the
    statement builders target ``<db>.<table>_local ON CLUSTER '<cluster>'`` (one
    execution per shard for replicated tables) and dictionaries are reloaded on
    every node. Commands that have no reviewed cluster form call
    ``refuse_in_cluster_mode`` before opening any connection.

Reads
    ``read_consistency_settings`` bounds replica staleness for Distributed reads
    (see docs/CLICKHOUSE_CLUSTER.rst, "Read consistency").
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z_0-9]{0,127}$")

#: Default bound for a synchronous quorum acknowledgement (milliseconds).
DEFAULT_QUORUM_TIMEOUT_MS = 10_000
#: Default replica-lag ceiling for Distributed reads (seconds).
DEFAULT_MAX_REPLICA_DELAY_S = 30

# DDL run ON CLUSTER waits for every host and raises on any host failure.
CLUSTER_DDL_SETTINGS = {
    "distributed_ddl_task_timeout": 120,
    "distributed_ddl_output_mode": "throw",
    "skip_unavailable_shards": 0,
}


class ClusterModeError(ValueError):
    """Cluster-mode configuration or statement refused; nothing was executed."""


class ClusterModeUnsupported(ClusterModeError):
    """The operation has no reviewed cluster-aware form."""


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def cluster_enabled(env=None) -> bool:
    return str(_env(env).get("CH_CLUSTER_ENABLED", "false")).lower() in {
        "1",
        "true",
        "yes",
    }


def _positive_int(env, key, default) -> int:
    raw = _env(env).get(key, str(default))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ClusterModeError(f"{key} must be a positive integer") from None
    if value < 1:
        raise ClusterModeError(f"{key} must be a positive integer")
    return value


def insert_quorum(env=None) -> int:
    quorum = _positive_int(env, "CH_CLUSTER_INSERT_QUORUM", 2)
    replicas = _positive_int(env, "CH_CLUSTER_REPLICAS", 2)
    if replicas < 2 or quorum > replicas:
        raise ClusterModeError(
            "cluster mode requires >=2 replicas and quorum <= replicas"
        )
    return quorum


def validate_cluster_name(name: object) -> str:
    """One contract for cluster planning, health and maintenance identifiers."""
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
        raise ClusterModeError(
            "CH_CLUSTER_NAME / cluster must be a plain identifier: 1..128 ASCII "
            "letters, digits or underscores, starting with a letter or underscore"
        )
    return name


def cluster_name(env=None) -> str:
    return validate_cluster_name(_env(env).get("CH_CLUSTER_NAME", ""))


def _database(database) -> str:
    if not isinstance(database, str) or not _IDENTIFIER.fullmatch(database):
        raise ClusterModeError("an explicit plain database identifier is required")
    if database.lower() in {"default", "system", "information_schema"}:
        raise ClusterModeError(
            "cluster mode requires an explicit new non-default database"
        )
    return database


def _table(table) -> str:
    if (
        not isinstance(table, str)
        or not _IDENTIFIER.fullmatch(table)
        or table.endswith("_local")
    ):
        raise ClusterModeError("a logical (non-_local) table identifier is required")
    return table


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

# Durability keys a caller may not weaken. The quorum timeout is a latency
# bound, not a durability guarantee, so callers may shorten it.
_STRICT = (
    "async_insert",
    "distributed_foreground_insert",
    "insert_quorum",
    "insert_deduplicate",
    "deduplicate_blocks_in_dependent_materialized_views",
)


def durability_settings(env=None) -> dict:
    """The per-statement write profile in cluster mode; ``{}`` on a single node."""
    if not cluster_enabled(env):
        return {}
    return {
        "async_insert": 0,
        "distributed_foreground_insert": 1,
        "insert_quorum": insert_quorum(env),
        "insert_quorum_timeout": _positive_int(
            env, "CH_CLUSTER_INSERT_QUORUM_TIMEOUT_MS", DEFAULT_QUORUM_TIMEOUT_MS
        ),
        "insert_deduplicate": 1,
        "deduplicate_blocks_in_dependent_materialized_views": 1,
    }


def write_settings(settings=None, *, env=None) -> dict:
    """Merge caller settings with the durability policy; weaker values raise."""
    merged = dict(settings or {})
    required = durability_settings(env)
    for key in _STRICT:
        if key not in required:
            continue
        if key == "insert_quorum" and key in merged:
            # A caller can require more copies than the deployment minimum,
            # but cannot lower it or request a quorum larger than the shard.
            quorum = str(merged[key])
            if (
                quorum.isascii()
                and quorum.isdecimal()
                and required[key]
                <= int(quorum)
                <= _positive_int(env, "CH_CLUSTER_REPLICAS", 2)
            ):
                merged[key] = int(quorum)
                continue
        if key in merged and str(merged[key]) != str(required[key]):
            raise ClusterModeError(
                f"write setting {key}={merged[key]!r} conflicts with the cluster durability policy"
            )
        merged[key] = required[key]
    if required:
        timeout = merged.get("insert_quorum_timeout", required["insert_quorum_timeout"])
        try:
            valid = int(timeout) >= 1
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise ClusterModeError("insert_quorum_timeout must be a positive bound")
        merged["insert_quorum_timeout"] = int(timeout)
    return merged


def durable_insert(client, table, data, *, settings=None, env=None, **kwargs):
    """The one Python INSERT primitive. Single node: the unchanged call."""
    if not cluster_enabled(env):
        if settings is None:
            return client.insert(table, data, **kwargs)
        return client.insert(table, data, settings=settings, **kwargs)
    return client.insert(
        table, data, settings=write_settings(settings, env=env), **kwargs
    )


def durable_raw_insert(client, table, *, settings=None, env=None, **kwargs):
    """Byte-exact (e.g. Native format) INSERT with the same durability policy."""
    if not cluster_enabled(env):
        return client.raw_insert(table, settings=settings, **kwargs)
    return client.raw_insert(
        table, settings=write_settings(settings, env=env), **kwargs
    )


def durable_command(client, sql, *, settings=None, env=None, **kwargs):
    """``INSERT ... SELECT`` executed as a command, same durability policy."""
    if not re.match(r"\s*INSERT\s+INTO\s", sql, re.IGNORECASE):
        raise ClusterModeError("durable_command only executes INSERT statements")
    if not cluster_enabled(env):
        if settings is None:
            return client.command(sql, **kwargs)
        return client.command(sql, settings=settings, **kwargs)
    return client.command(sql, settings=write_settings(settings, env=env), **kwargs)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def read_consistency_settings(env=None) -> dict:
    """Bound stale reads from a lagging replica of a quorum=1 (or lagging) shard.

    ``select_sequential_consistency`` is explicitly 0: ClickHouse only honours it
    with ``insert_quorum_parallel=0``, which would serialise every quorum INSERT
    into a table. With quorum == replicas an acknowledged write is already on
    every replica; with quorum < replicas the delay ceiling bounds staleness and
    ``fallback_to_stale_replicas_for_distributed_queries=0`` makes a shard whose
    replicas all exceed it fail the query instead of serving older rows.
    """
    return {
        "max_replica_delay_for_distributed_queries": _positive_int(
            env, "CH_CLUSTER_MAX_REPLICA_DELAY_S", DEFAULT_MAX_REPLICA_DELAY_S
        ),
        "fallback_to_stale_replicas_for_distributed_queries": 0,
        "select_sequential_consistency": 0,
    }


# ---------------------------------------------------------------------------
# Maintenance statements
# ---------------------------------------------------------------------------


def refuse_in_cluster_mode(operation, reason, env=None) -> None:
    """Raise before any connection when an operation has no cluster-aware form."""
    if cluster_enabled(env):
        raise ClusterModeUnsupported(
            f"{operation} is unsupported in cluster mode (CH_CLUSTER_ENABLED=true): {reason}"
        )


def maintenance_target(table: str, *, database, env=None) -> str:
    """``<db>.<table>_local ON CLUSTER '<c>'`` in cluster mode, else ``table``."""
    if not cluster_enabled(env):
        return table
    return (
        f"{_database(database)}.{_table(table)}_local ON CLUSTER '{cluster_name(env)}'"
    )


def optimize_statement(
    table, *, database, final=True, deduplicate=False, env=None
) -> str:
    sql = f"OPTIMIZE TABLE {maintenance_target(table, database=database, env=env)}"
    return sql + (" FINAL" if final else "") + (" DEDUPLICATE" if deduplicate else "")


def mutation_statement(table, action, *, database, env=None) -> str:
    """``ALTER TABLE <target> <action>``; the physical table owns mutations."""
    if not re.match(r"(DELETE WHERE|UPDATE|MATERIALIZE (COLUMN|INDEX)) ", action):
        raise ClusterModeError(
            "only reviewed DELETE/UPDATE/MATERIALIZE mutations are routed"
        )
    return (
        f"ALTER TABLE {maintenance_target(table, database=database, env=env)} {action}"
    )


def reload_dictionary_statement(name, *, database, env=None) -> str:
    """Every node holds its own dictionary copy; reload all of them."""
    if not cluster_enabled(env):
        return f"SYSTEM RELOAD DICTIONARY {name}"
    if not _IDENTIFIER.fullmatch(name):
        raise ClusterModeError("dictionary name must be a plain identifier")
    return (
        f"SYSTEM RELOAD DICTIONARY ON CLUSTER '{cluster_name(env)}' "
        f"{_database(database)}.{name}"
    )


def maintenance_settings(
    settings: dict | None = None, *, mutation: bool = False, env=None
) -> dict | None:
    """DDL-queue settings in cluster mode; the caller's settings otherwise."""
    if not cluster_enabled(env):
        return settings
    merged = {**CLUSTER_DDL_SETTINGS, **(settings or {})}
    if mutation:
        # Wait for every replica, not only the one that executed the mutation.
        merged["mutations_sync"] = 2
    return merged
