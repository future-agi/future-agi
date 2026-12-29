"""Read-only checks around applying 040_trajectory_items.sql (rollout S3).

``run_preflight`` runs before the operator applies 040 and writes a snapshot of
the ``spans`` parts and mutations; ``run_postflight`` runs after and compares.
Every statement is a SELECT on system tables (and ``schema_versions``), sent
with ``readonly=2`` by ``open_readonly_executor``. With a cluster, each check
reads every replica through ``clusterAllReplicas``.

Preflight:

- every replica runs ClickHouse 25.3;
- ``spans`` engine on every replica; with a cluster it must be Replicated, and
  its Keeper path gives the table-path prefix to apply 040 with;
- under that schema topology, 040 is the only schema file not yet applied
  and no applied file has drifted;
- no unfinished mutation on ``spans``;
- (cluster) no unfinished entry in ``system.distributed_ddl_queue``;
- every disk has at least 20% free;
- records ``input_format_skip_unknown_fields`` for this user (the collector
  sends pointer batches with it set to 0 itself);
- a snapshot of the active ``spans`` parts and its mutation count.

Postflight (with the snapshot):

- the six ``spans`` pointer columns and the seven ``trajectory_items`` columns
  with the exact 040 types, on every replica;
- ``trajectory_items`` engine ``ReplacingMergeTree(persisted_at)``, or
  ``ReplicatedReplacingMergeTree('<prefix>/{shard}/trajectory_items',
  '{replica}', persisted_at)`` with a cluster;
- ``schema_versions`` records 040 with the sha256 of the packaged file;
- no ``spans`` part from the snapshot was rewritten (same block range and
  level, different rows or bytes);
- no ``spans`` mutation was created since the snapshot.

A check that cannot run is ``ok: false`` with its error type: the report is
clean only when every check passed.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from tracer.services.clickhouse.v2.schema_topology import (
    SchemaTopology,
    SchemaTopologyError,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TRAJECTORY_SPAN_COLUMNS,
    _exact_040_columns,
)

logger = structlog.get_logger(__name__)

Execute = Callable[[str, dict], list]

SCHEMA_DIR = Path(__file__).parent / "schema"
FILE_040 = "040_trajectory_items.sql"
EXPECTED_VERSION_PREFIX = "25.3."
MIN_FREE_DISK_FRACTION = 0.20
SNAPSHOT_VERSION = 1

# Go: trajectory.ItemsColumns (fi-collector/pkg/trajectory/schema.go), the
# types system.columns reports for 040's trajectory_items.
TRAJECTORY_ITEMS_COLUMNS: dict[str, str] = {
    "project_id": "UUID",
    "scope_id": "String",
    "item_hash": "FixedString(32)",
    "item_type": "LowCardinality(String)",
    "role": "LowCardinality(String)",
    "content": "String",
    "persisted_at": "DateTime64(6, 'UTC')",
}
_KEEPER_SPANS_PATH = re.compile(r"^'(?P<prefix>.*)/\{shard\}/spans'$")


@dataclass
class Check:
    name: str
    ok: bool | None  # None: informational / not applicable
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Report:
    kind: str
    database: str
    cluster: str
    topology_identity: str
    checks: list[Check]
    snapshot_path: str = ""

    @property
    def clean(self) -> bool:
        return all(c.ok is not False for c in self.checks)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "clean": self.clean,
            "database": self.database,
            "cluster": self.cluster,
            "topology_identity": self.topology_identity,
            "snapshot_path": self.snapshot_path,
            "checks": [asdict(c) for c in self.checks],
        }


def open_readonly_executor(
    *, log_comment: str = "trajectory_store_preflight"
) -> tuple[Execute, Callable[[], None]]:
    """``(execute, close)`` on the v2 ClickHouse; every query runs with
    ``readonly=2``, so ClickHouse itself refuses anything but a read."""
    from clickhouse_driver import Client

    from tracer.services.clickhouse.v2 import get_v2_config

    config = get_v2_config()
    client = Client(
        host=config["host"],
        port=config["tcp_port"],
        user=config["user"],
        password=config["password"],
        database=config["database"],
        connect_timeout=10,
        send_receive_timeout=600,
    )
    settings = {
        "readonly": 2,
        "max_execution_time": 300,
        "use_query_cache": 0,
        "log_comment": log_comment,
    }

    def execute(sql: str, params: dict | None = None) -> list:
        return list(client.execute(sql, params or {}, settings=settings))

    return execute, client.disconnect


# --------------------------------------------------------------------------- #
# Per-replica reads
# --------------------------------------------------------------------------- #


def _source(table: str, cluster: str) -> str:
    """``system.<table>`` here, or on every replica of ``cluster``."""
    if cluster:
        return f"clusterAllReplicas(%(cluster)s, system.{table})"
    return f"system.{table}"


def _params(database: str, cluster: str, **extra: Any) -> dict[str, Any]:
    return {"db": database, "cluster": cluster, **extra}


def _guard(name: str, fn: Callable[[], Check]) -> Check:
    try:
        return fn()
    except Exception as exc:
        # Boundary into ClickHouse: any executor failure is logged and
        # reported as a failed check, never skipped.
        logger.exception("trajectory_preflight_check_failed", check=name)
        return Check(
            name, False, {"error": type(exc).__name__, "message": str(exc)[:300]}
        )


def check_version(execute: Execute, database: str, cluster: str) -> Check:
    rows = execute(
        f"SELECT hostName(), version() FROM {_source('one', cluster)}",
        _params(database, cluster),
    )
    versions = {str(h): str(v) for h, v in rows}
    ok = bool(versions) and all(
        v.startswith(EXPECTED_VERSION_PREFIX) for v in versions.values()
    )
    return Check("clickhouse_version", ok, {"replicas": versions})


def spans_keeper_prefix(engine_full: str) -> str | None:
    """The table-path prefix of a Replicated ``spans`` engine, or None."""
    match = re.match(r"^Replicated\w*MergeTree\((?P<args>[^)]*)\)", engine_full or "")
    if not match:
        return None
    first = match.group("args").split(",", 1)[0].strip()
    path = _KEEPER_SPANS_PATH.match(first)
    return path.group("prefix") if path else None


def check_spans_engine(
    execute: Execute, database: str, cluster: str, zk_prefix: str | None
) -> tuple[Check, str | None]:
    rows = execute(
        "SELECT hostName(), engine, engine_full "
        f"FROM {_source('tables', cluster)} WHERE database = %(db)s AND name = 'spans'",
        _params(database, cluster),
    )
    engines = {str(h): (str(e), str(full)) for h, e, full in rows}
    detail: dict[str, Any] = {"replicas": {h: e for h, (e, _) in engines.items()}}
    if not engines:
        return Check(
            "spans_engine", False, {**detail, "problem": "spans_missing"}
        ), None
    replicated = {h: e.startswith("Replicated") for h, (e, _) in engines.items()}
    if not cluster:
        ok = not any(replicated.values())
        if not ok:
            detail["problem"] = "replicated_spans_needs_cluster"
        return Check("spans_engine", ok, detail), None
    if not all(replicated.values()):
        return Check(
            "spans_engine", False, {**detail, "problem": "spans_not_replicated"}
        ), None
    prefixes = {h: spans_keeper_prefix(full) for h, (_, full) in engines.items()}
    detail["keeper_prefix"] = sorted({p for p in prefixes.values() if p})
    derived = (
        next(iter(prefixes.values())) if len(set(prefixes.values())) == 1 else None
    )
    if derived is None:
        return Check(
            "spans_engine", False, {**detail, "problem": "keeper_prefix_unknown"}
        ), None
    if zk_prefix and zk_prefix != derived:
        detail["problem"] = "keeper_prefix_mismatch"
        detail["given_prefix"] = zk_prefix
        return Check("spans_engine", False, detail), None
    return Check("spans_engine", True, detail), derived


def topology_for(cluster: str, zk_prefix: str | None) -> SchemaTopology:
    if not cluster:
        return SchemaTopology.from_options(replicated=False)
    return SchemaTopology.from_options(
        replicated=True, cluster=cluster, zk_table_path_prefix=zk_prefix or ""
    )


def applied_versions(
    execute: Execute, database: str, topology: SchemaTopology
) -> dict[str, str] | None:
    """filename -> newest sha256 for one topology (apply_schema.fetch_applied),
    or None when ``schema_versions`` does not exist."""
    exists = execute(
        "SELECT count() FROM system.tables WHERE database = %(db)s AND name = 'schema_versions'",
        {"db": database},
    )
    if not exists or not int(exists[0][0]):
        return None
    rows = execute(
        "SELECT filename, argMax(sha256, applied_at) FROM schema_versions "
        "WHERE notes = %(identity)s OR (%(legacy)s = 1 AND notes = '') "
        "GROUP BY filename",
        {
            "identity": topology.version_identity,
            "legacy": int(topology.includes_legacy_local_versions),
        },
    )
    out: dict[str, str] = {}
    for filename, sha in rows:
        if isinstance(sha, bytes):
            sha = sha.decode("ascii")
        out[str(filename)] = str(sha).rstrip("\x00")
    return out


def schema_files(schema_dir: Path = SCHEMA_DIR) -> dict[str, str]:
    """filename -> sha256 of every packaged schema file (apply order)."""
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(schema_dir.glob("*.sql"))
        if not p.name.startswith("_")
    }


def check_pending(
    execute: Execute, database: str, topology: SchemaTopology, schema_dir: Path
) -> Check:
    applied = applied_versions(execute, database, topology) or {}
    files = schema_files(schema_dir)
    pending = [name for name in files if name not in applied]
    drift = sorted(
        name for name, sha in files.items() if name in applied and applied[name] != sha
    )
    ok = pending == [FILE_040] and not drift
    return Check(
        "only_040_pending",
        ok,
        {
            "pending": pending,
            "drift": drift,
            "topology_identity": topology.version_identity,
        },
    )


def check_no_spans_mutations(execute: Execute, database: str, cluster: str) -> Check:
    rows = execute(
        f"SELECT hostName(), count() FROM {_source('mutations', cluster)} "
        "WHERE database = %(db)s AND table = 'spans' AND NOT is_done GROUP BY hostName()",
        _params(database, cluster),
    )
    unfinished = {str(h): int(n) for h, n in rows if int(n)}
    return Check(
        "no_unfinished_spans_mutations", not unfinished, {"unfinished": unfinished}
    )


def check_ddl_queue(execute: Execute, database: str, cluster: str) -> Check:
    if not cluster:
        return Check("distributed_ddl_queue_empty", None, {"skipped": "no cluster"})
    rows = execute(
        "SELECT count() FROM system.distributed_ddl_queue "
        "WHERE cluster = %(cluster)s AND status != 'Finished'",
        _params(database, cluster),
    )
    pending = int(rows[0][0]) if rows else 0
    return Check("distributed_ddl_queue_empty", pending == 0, {"unfinished": pending})


def check_free_disk(execute: Execute, database: str, cluster: str) -> Check:
    rows = execute(
        f"SELECT hostName(), name, free_space, total_space FROM {_source('disks', cluster)}",
        _params(database, cluster),
    )
    disks = {}
    for host, name, free, total in rows:
        fraction = (int(free) / int(total)) if int(total) else 0.0
        disks[f"{host}:{name}"] = round(fraction, 4)
    ok = bool(disks) and min(disks.values()) >= MIN_FREE_DISK_FRACTION
    return Check("free_disk_at_least_20pct", ok, {"free_fraction": disks})


def check_skip_unknown_fields(execute: Execute, database: str, cluster: str) -> Check:
    rows = execute(
        "SELECT value, changed FROM system.settings WHERE name = 'input_format_skip_unknown_fields'",
        {},
    )
    value = str(rows[0][0]) if rows else ""
    return Check(
        "input_format_skip_unknown_fields",
        None,
        {"value": value, "changed": bool(rows[0][1]) if rows else False},
    )


def spans_parts(execute: Execute, database: str, cluster: str) -> list[dict[str, Any]]:
    rows = execute(
        "SELECT hostName(), partition_id, min_block_number, max_block_number, level, "
        "name, rows, bytes_on_disk "
        f"FROM {_source('parts', cluster)} "
        "WHERE database = %(db)s AND table = 'spans' AND active",
        _params(database, cluster),
    )
    return [
        {
            "host": str(host),
            "partition_id": str(partition),
            "min_block": int(min_block),
            "max_block": int(max_block),
            "level": int(level),
            "name": str(name),
            "rows": int(n_rows),
            "bytes": int(n_bytes),
        }
        for host, partition, min_block, max_block, level, name, n_rows, n_bytes in rows
    ]


def spans_mutation_ids(execute: Execute, database: str, cluster: str) -> list[str]:
    rows = execute(
        f"SELECT DISTINCT mutation_id FROM {_source('mutations', cluster)} "
        "WHERE database = %(db)s AND table = 'spans'",
        _params(database, cluster),
    )
    return sorted(str(r[0]) for r in rows)


# --------------------------------------------------------------------------- #
# Preflight and postflight
# --------------------------------------------------------------------------- #


def run_preflight(
    execute: Execute,
    *,
    database: str,
    cluster: str = "",
    zk_prefix: str | None = None,
    snapshot_path: Path | None = None,
    schema_dir: Path = SCHEMA_DIR,
) -> Report:
    checks: list[Check] = [
        _guard("clickhouse_version", lambda: check_version(execute, database, cluster))
    ]
    derived: list[str | None] = [None]

    def engine() -> Check:
        check, prefix = check_spans_engine(execute, database, cluster, zk_prefix)
        derived[0] = prefix
        return check

    checks.append(_guard("spans_engine", engine))
    prefix = zk_prefix or derived[0]
    try:
        topology: SchemaTopology | None = topology_for(cluster, prefix)
    except SchemaTopologyError as exc:
        topology = None
        checks.append(
            Check(
                "only_040_pending",
                False,
                {"problem": "schema_topology", "message": str(exc)},
            )
        )
    if topology is not None:
        applied_topology: SchemaTopology = topology
        checks.append(
            _guard(
                "only_040_pending",
                lambda: check_pending(execute, database, applied_topology, schema_dir),
            )
        )
    checks.append(
        _guard(
            "no_unfinished_spans_mutations",
            lambda: check_no_spans_mutations(execute, database, cluster),
        )
    )
    checks.append(
        _guard(
            "distributed_ddl_queue_empty",
            lambda: check_ddl_queue(execute, database, cluster),
        )
    )
    checks.append(
        _guard(
            "free_disk_at_least_20pct",
            lambda: check_free_disk(execute, database, cluster),
        )
    )
    checks.append(
        _guard(
            "input_format_skip_unknown_fields",
            lambda: check_skip_unknown_fields(execute, database, cluster),
        )
    )
    written = ""

    def snapshot() -> Check:
        nonlocal written
        body: dict[str, Any] = {
            "version": SNAPSHOT_VERSION,
            "database": database,
            "cluster": cluster,
            "keeper_prefix": prefix or "",
            "taken_at": datetime.now(UTC).isoformat(),
            "parts": spans_parts(execute, database, cluster),
            "mutation_ids": spans_mutation_ids(execute, database, cluster),
        }
        if snapshot_path is not None:
            snapshot_path.write_text(json.dumps(body, sort_keys=True, indent=1))
            written = str(snapshot_path)
        return Check(
            "spans_parts_snapshot",
            snapshot_path is not None,
            {"parts": len(body["parts"]), "mutations": len(body["mutation_ids"])},
        )

    checks.append(_guard("spans_parts_snapshot", snapshot))
    identity = topology.version_identity if topology is not None else ""
    return Report("preflight", database, cluster, identity, checks, written)


def _columns_by_host(
    execute: Execute, database: str, cluster: str, table: str
) -> dict[str, list[tuple]]:
    rows = execute(
        "SELECT hostName(), name, type, default_kind, default_expression "
        f"FROM {_source('columns', cluster)} WHERE database = %(db)s AND table = %(table)s",
        _params(database, cluster, table=table),
    )
    by_host: dict[str, list[tuple]] = {}
    for host, *rest in rows:
        by_host.setdefault(str(host), []).append(tuple(rest))
    return by_host


def _normalize_type(value: str) -> str:
    return re.sub(r"\s+", "", value).replace('"', "'")


def check_columns(execute: Execute, database: str, cluster: str) -> Check:
    spans = _columns_by_host(execute, database, cluster, "spans")
    items = _columns_by_host(execute, database, cluster, "trajectory_items")
    problems: dict[str, list[str]] = {}
    for host in sorted(set(spans) | set(items)):
        exact, different = _exact_040_columns(spans.get(host, []))
        host_problems = [
            f"spans.{c}: missing"
            for c in TRAJECTORY_SPAN_COLUMNS
            if c not in exact | different
        ]
        host_problems += [f"spans.{c}: declared differently" for c in sorted(different)]
        actual = {str(r[0]): str(r[1]) for r in items.get(host, [])}
        for name, typ in TRAJECTORY_ITEMS_COLUMNS.items():
            if name not in actual:
                host_problems.append(f"trajectory_items.{name}: missing")
            elif _normalize_type(actual[name]) != _normalize_type(typ):
                host_problems.append(f"trajectory_items.{name}: {actual[name]}")
        extra = sorted(set(actual) - set(TRAJECTORY_ITEMS_COLUMNS))
        host_problems += [f"trajectory_items.{c}: unexpected" for c in extra]
        if host_problems:
            problems[host] = host_problems
    ok = bool(spans) and not problems
    return Check(
        "exact_040_columns", ok, {"problems": problems, "replicas": sorted(spans)}
    )


def check_items_engine(
    execute: Execute, database: str, cluster: str, keeper_prefix: str
) -> Check:
    rows = execute(
        "SELECT hostName(), engine, engine_full "
        f"FROM {_source('tables', cluster)} WHERE database = %(db)s AND name = 'trajectory_items'",
        _params(database, cluster),
    )
    if not rows:
        return Check(
            "trajectory_items_engine", False, {"problem": "trajectory_items_missing"}
        )
    if cluster:
        expected = (
            f"ReplicatedReplacingMergeTree('{keeper_prefix}/{{shard}}/trajectory_items', "
            "'{replica}', persisted_at)"
        )
    else:
        expected = "ReplacingMergeTree(persisted_at)"
    found = {}
    ok = True
    for host, _engine, full in rows:
        head = str(full).split(" PARTITION BY", 1)[0].split(" ORDER BY", 1)[0].strip()
        found[str(host)] = head
        ok = ok and _normalize_type(head) == _normalize_type(expected)
    return Check(
        "trajectory_items_engine", ok, {"expected": expected, "replicas": found}
    )


def check_040_recorded(
    execute: Execute, database: str, topology: SchemaTopology, schema_dir: Path
) -> Check:
    applied = applied_versions(execute, database, topology) or {}
    want = schema_files(schema_dir).get(FILE_040, "")
    got = applied.get(FILE_040, "")
    return Check(
        "schema_versions_040_sha",
        bool(want) and got == want,
        {"recorded": got, "file": want, "topology_identity": topology.version_identity},
    )


def compare_parts(before: list[dict], after: list[dict]) -> dict[str, Any]:
    """Parts of ``before`` whose block range and level are still active but
    with other rows or bytes: rewritten data, not a merge (a merge raises the
    level or widens the range)."""

    def key(p: dict) -> tuple:
        return (
            p["host"],
            p["partition_id"],
            p["min_block"],
            p["max_block"],
            p["level"],
        )

    now = {key(p): p for p in after}
    rewritten = []
    kept = 0
    for part in before:
        current = now.get(key(part))
        if current is None:
            continue  # merged into a bigger part since the snapshot
        kept += 1
        if current["rows"] != part["rows"] or current["bytes"] != part["bytes"]:
            rewritten.append(
                {
                    "host": part["host"],
                    "before": part["name"],
                    "after": current["name"],
                    "rows": [part["rows"], current["rows"]],
                    "bytes": [part["bytes"], current["bytes"]],
                }
            )
    return {"compared": kept, "snapshot_parts": len(before), "rewritten": rewritten}


def run_postflight(
    execute: Execute,
    *,
    snapshot: dict[str, Any],
    schema_dir: Path = SCHEMA_DIR,
) -> Report:
    if snapshot.get("version") != SNAPSHOT_VERSION:
        raise ValueError("unsupported preflight snapshot")
    database = str(snapshot["database"])
    cluster = str(snapshot.get("cluster") or "")
    prefix = str(snapshot.get("keeper_prefix") or "")
    topology = topology_for(cluster, prefix)  # the preflight already validated it
    checks = [
        _guard("exact_040_columns", lambda: check_columns(execute, database, cluster)),
        _guard(
            "trajectory_items_engine",
            lambda: check_items_engine(execute, database, cluster, prefix),
        ),
        _guard(
            "schema_versions_040_sha",
            lambda: check_040_recorded(execute, database, topology, schema_dir),
        ),
    ]

    def parts() -> Check:
        result = compare_parts(
            snapshot.get("parts") or [], spans_parts(execute, database, cluster)
        )
        return Check("spans_parts_unchanged", not result["rewritten"], result)

    def mutations() -> Check:
        before = set(snapshot.get("mutation_ids") or [])
        new = sorted(set(spans_mutation_ids(execute, database, cluster)) - before)
        return Check("spans_mutation_delta_zero", not new, {"new_mutations": new})

    checks.append(_guard("spans_parts_unchanged", parts))
    checks.append(_guard("spans_mutation_delta_zero", mutations))
    return Report("postflight", database, cluster, topology.version_identity, checks)


__all__ = [
    "Check",
    "FILE_040",
    "Report",
    "TRAJECTORY_ITEMS_COLUMNS",
    "compare_parts",
    "open_readonly_executor",
    "run_postflight",
    "run_preflight",
    "spans_keeper_prefix",
]
