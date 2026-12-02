"""Read-only reference audit of ``trajectory_items``.

Items are content-addressed and shared by every span that points at them. A
span stored with ``payload_encoding = 'items_v1'`` holds pointers into
``trajectory_items`` instead of its own input and output, so a pointer must
always resolve to a stored item.

Retention policy is soft delete only. A deleted span stays in ``spans`` with
``is_deleted = 1`` and can be restored, so every item it points at stays in
``trajectory_items`` as well. Readers reach items only through spans that are
not deleted. Nothing in this module removes, rewrites or mutates ClickHouse
data: it issues SELECT statements only (``test_trajectory_lifecycle_ch25``
pins that), and item storage grows with the content collectors store.

The audit (``manage.py trajectory_audit``) samples recent ``items_v1`` spans
and counts, per referenced item:

- missing: no stored copy at all (a dangling pointer, for example after a
  restore of ``spans`` without the matching ``trajectory_items``), and
- stale: the newest copy was persisted more than ``GC_MARGIN`` (72 h) before
  the newest span that references it, so some collector reused an item past
  the seen store's reuse bound.

It reports counts only. On replicated tables it reads every replica
(``clusterAllReplicas``), so a replica that is still fetching parts can
neither hide a violating span nor report a present item missing. It refuses a
topology it cannot read that way: more than one shard, a Distributed table in
front of ``spans`` or ``trajectory_items``, or a cluster it cannot identify.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

from django.conf import settings

from tracer.services.clickhouse.v2.trajectory_hydration import (
    PROJECT_HASH_PREFIX,
    PROJECT_SCOPE_ID,
    TRAJECTORY_SPAN_COLUMNS,
)
from tracer.services.trajectory_seen_contract import GC_MARGIN

Execute = Callable[..., list]

BUCKETS = 32
ITEMS_TABLE = "trajectory_items"
SPANS_TABLE = "spans"
# Spans sampled per bucket by the reference audit.
AUDIT_SPANS_PER_BUCKET = 2000
# The audit looks at spans created in this window ...
AUDIT_WINDOW = timedelta(days=2)
# ... except the newest ones, whose items may still be replicating.
AUDIT_SETTLE = timedelta(minutes=15)
SCOPES_PER_LOOKUP = 500

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _us(delta: timedelta) -> int:
    return int(delta.total_seconds() * 1_000_000)


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


def open_executor() -> tuple[Execute, Callable[[], None]]:
    """``(execute, close)`` on the v2 ClickHouse for operator runs."""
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
        send_receive_timeout=3600,
    )
    query_settings = {"max_execution_time": 3600, "use_query_cache": 0}

    def execute(sql: str, params: dict | None = None) -> list:
        return list(client.execute(sql, params or {}, settings=query_settings))

    return execute, client.disconnect


@contextmanager
def _executor(execute: Execute | None) -> Iterator[Execute]:
    if execute is not None:
        yield execute
        return
    run, close = open_executor()
    try:
        yield run
    finally:
        close()


# ---------------------------------------------------------------------------
# Schema and topology
# ---------------------------------------------------------------------------


def items_table_exists(execute: Execute) -> bool:
    rows = execute(
        "SELECT count() FROM system.tables "
        "WHERE database = currentDatabase() AND name = %(table)s",
        {"table": ITEMS_TABLE},
    )
    return bool(rows and rows[0][0])


def store_present(execute: Execute) -> bool:
    """040 is fully applied: the items table and all six span pointer columns."""
    if not items_table_exists(execute):
        return False
    rows = execute(
        "SELECT name FROM system.columns WHERE database = currentDatabase() "
        "AND table = %(table)s AND name IN %(names)s",
        {"table": SPANS_TABLE, "names": tuple(TRAJECTORY_SPAN_COLUMNS)},
    )
    return {row[0] for row in rows} == set(TRAJECTORY_SPAN_COLUMNS)


@dataclass(frozen=True)
class Topology:
    replicated: bool
    cluster: str | None = None
    refusal: str | None = None
    # Replicated only: hosts in ``cluster`` and the database the tables are in.
    hosts: int = 0
    database: str = ""


def current_database(execute: Execute) -> str:
    name = str(execute("SELECT currentDatabase()")[0][0])
    if not _IDENTIFIER.match(name):
        raise ValueError("unexpected ClickHouse database name")
    return name


def resolve_topology(execute: Execute) -> Topology:
    """How rows of ``spans`` and ``trajectory_items`` are laid out.

    The audit supports one shard only: local tables, or replicated tables on
    one single-shard cluster. Anything else, or a cluster that cannot be
    identified, is a refusal (the audit then reads nothing further).
    """
    distributed = execute(
        "SELECT name, engine_full FROM system.tables "
        "WHERE database = currentDatabase() AND engine = 'Distributed'"
    )
    for name, engine_full in distributed:
        text = str(engine_full or "")
        if name in (SPANS_TABLE, ITEMS_TABLE) or any(
            f"'{table}'" in text for table in (SPANS_TABLE, ITEMS_TABLE)
        ):
            return Topology(replicated=False, refusal="distributed_table")

    engines = dict(
        execute(
            "SELECT name, engine FROM system.tables "
            "WHERE database = currentDatabase() AND name IN %(tables)s",
            {"tables": (SPANS_TABLE, ITEMS_TABLE)},
        )
    )
    kinds = {str(engine).startswith("Replicated") for engine in engines.values()}
    if len(kinds) > 1:
        return Topology(replicated=False, refusal="mixed_replication")
    if not kinds or kinds == {False}:
        return Topology(replicated=False)

    total = execute(
        "SELECT max(total_replicas) FROM system.replicas "
        "WHERE database = currentDatabase() AND table IN %(tables)s",
        {"tables": (SPANS_TABLE, ITEMS_TABLE)},
    )
    replicas = int(total[0][0] or 0) if total else 0
    clusters: dict[str, tuple[int, int, tuple[str, ...]]] = {
        str(name): (int(shards), int(hosts), tuple(str(m) for m in members))
        for name, shards, hosts, members in execute(
            "SELECT cluster, uniqExact(shard_num), count(), "
            "arraySort(groupArray(concat(host_name, ':', toString(port)))) "
            "FROM system.clusters "
            "GROUP BY cluster HAVING countIf(is_local) > 0"
        )
    }
    database = current_database(execute)
    configured = str(getattr(settings, "FI_TRAJECTORY_CH_CLUSTER", "") or "")
    if configured:
        if configured not in clusters:
            return Topology(replicated=True, refusal="cluster_not_found")
        shards, hosts, _members = clusters[configured]
        if shards != 1:
            return Topology(replicated=True, refusal="multi_shard")
        if hosts != replicas:
            # clusterAllReplicas over it would miss a replica, or count a host
            # that holds none of these tables.
            return Topology(replicated=True, refusal="cluster_replica_mismatch")
        return Topology(
            replicated=True, cluster=configured, hosts=hosts, database=database
        )
    candidates = sorted(
        name
        for name, (shards, hosts, _members) in clusters.items()
        if shards == 1 and hosts == replicas
    )
    if not candidates:
        return Topology(replicated=True, refusal="cluster_unknown")
    if len({clusters[name][2] for name in candidates}) > 1:
        # Clusters over different hosts fit equally well; set
        # FI_TRAJECTORY_CH_CLUSTER instead of guessing.
        return Topology(replicated=True, refusal="cluster_ambiguous")
    return Topology(
        replicated=True,
        cluster=candidates[0],
        hosts=clusters[candidates[0]][1],
        database=database,
    )


def server_now_us(execute: Execute) -> int:
    return int(execute("SELECT toUnixTimestamp64Micro(now64(6, 'UTC'))")[0][0])


# ---------------------------------------------------------------------------
# Reference audit (trajectory_audit)
# ---------------------------------------------------------------------------


@dataclass
class AuditReport:
    spans_sampled: int = 0
    references: int = 0
    missing: int = 0
    stale: int = 0
    buckets: int = 0

    @property
    def violations(self) -> int:
        return self.missing + self.stale

    def as_dict(self) -> dict[str, int]:
        return {**asdict(self), "violations": self.violations}


def _span_refs(
    project_id: str,
    scope_id: str,
    hashes: Sequence[str],
) -> Iterator[tuple[str, str, str]]:
    for value in hashes:
        text = str(value or "")
        if not text:
            continue
        if text.startswith(PROJECT_HASH_PREFIX):
            yield project_id, PROJECT_SCOPE_ID, text[len(PROJECT_HASH_PREFIX) :]
        elif scope_id:
            yield project_id, scope_id, text


def _replica_params(topology: Topology | None, table: str) -> dict[str, Any]:
    if topology is None or not topology.replicated:
        return {}
    return {
        "cluster": topology.cluster or "",
        "database": topology.database,
        "table": table,
    }


def _audit_bucket(
    execute: Execute,
    bucket: int,
    *,
    since_us: int,
    until_us: int,
    limit: int,
    topology: Topology | None = None,
) -> AuditReport:
    replicated = bool(topology and topology.replicated)
    params: dict[str, Any] = {
        "bucket": bucket,
        "since": since_us,
        "until": until_us,
        "limit": limit,
        **_replica_params(topology, SPANS_TABLE),
    }
    if replicated:
        # Every replica: one that is behind must not hide a violating span.
        rows = execute(
            "SELECT toString(project_id), item_scope_id, "
            "toUnixTimestamp64Micro(created_at), "
            "arrayConcat(input_item_hashes, output_item_hashes, tool_def_hashes, "
            "[JSONExtractString(payload_envelope, 'in', 'sh'), "
            "JSONExtractString(payload_envelope, 'out', 'sh')]) "
            "FROM clusterAllReplicas(%(cluster)s, %(database)s, %(table)s) "
            "WHERE payload_encoding = 'items_v1' "
            "AND modulo(cityHash64(project_id), 32) = %(bucket)s "
            "AND created_at >= fromUnixTimestamp64Micro(%(since)s, 'UTC') "
            "AND created_at < fromUnixTimestamp64Micro(%(until)s, 'UTC') "
            "LIMIT %(limit)s SETTINGS skip_unavailable_shards = 0",
            params,
        )
    else:
        rows = execute(
            "SELECT toString(project_id), item_scope_id, "
            "toUnixTimestamp64Micro(created_at), "
            "arrayConcat(input_item_hashes, output_item_hashes, tool_def_hashes, "
            "[JSONExtractString(payload_envelope, 'in', 'sh'), "
            "JSONExtractString(payload_envelope, 'out', 'sh')]) "
            "FROM spans "
            "WHERE payload_encoding = 'items_v1' "
            "AND modulo(cityHash64(project_id), 32) = %(bucket)s "
            "AND created_at >= fromUnixTimestamp64Micro(%(since)s, 'UTC') "
            "AND created_at < fromUnixTimestamp64Micro(%(until)s, 'UTC') "
            "LIMIT %(limit)s",
            params,
        )
    report = AuditReport(spans_sampled=len(rows), buckets=1)
    # Newest span created_at per referenced key: the strictest age bound.
    newest_ref: dict[tuple[str, str, str], int] = {}
    for project_id, scope_id, created_us, hashes in rows:
        for key in _span_refs(str(project_id), str(scope_id or ""), hashes):
            newest_ref[key] = max(newest_ref.get(key, 0), int(created_us))
    if not newest_ref:
        return report

    persisted: dict[tuple[str, str, str], int] = {}
    projects = sorted({key[0] for key in newest_ref})
    scopes = sorted({key[1] for key in newest_ref})
    for start in range(0, len(scopes), SCOPES_PER_LOOKUP):
        lookup: dict[str, Any] = {
            "bucket": bucket,
            "partition": str(bucket),
            "projects": tuple(projects),
            "scopes": tuple(scopes[start : start + SCOPES_PER_LOOKUP]),
            **_replica_params(topology, ITEMS_TABLE),
        }
        if replicated:
            # The newest copy on any replica: a replica that has not fetched
            # it yet must not report the item missing.
            found = execute(
                "SELECT toString(project_id), scope_id, toString(item_hash), "
                "toUnixTimestamp64Micro(max(persisted_at)) "
                "FROM clusterAllReplicas(%(cluster)s, %(database)s, %(table)s) "
                "WHERE modulo(cityHash64(project_id), 32) = %(bucket)s "
                "AND project_id IN %(projects)s AND scope_id IN %(scopes)s "
                "GROUP BY project_id, scope_id, item_hash "
                "SETTINGS skip_unavailable_shards = 0",
                lookup,
            )
        else:
            found = execute(
                "SELECT toString(project_id), scope_id, toString(item_hash), "
                "toUnixTimestamp64Micro(max(persisted_at)) "
                "FROM trajectory_items "
                "WHERE _partition_id = %(partition)s "
                "AND project_id IN %(projects)s AND scope_id IN %(scopes)s "
                "GROUP BY project_id, scope_id, item_hash",
                lookup,
            )
        for project_id, scope_id, item_hash, newest_us in found:
            key = (str(project_id), str(scope_id), str(item_hash).rstrip("\x00"))
            persisted[key] = max(persisted.get(key, 0), int(newest_us))

    bound = _us(GC_MARGIN)
    report.references = len(newest_ref)
    for key, created_us in newest_ref.items():
        stored = persisted.get(key)
        if stored is None:
            report.missing += 1
        elif stored < created_us - bound:
            report.stale += 1
    return report


def audit_references(
    execute: Execute,
    *,
    since_us: int,
    until_us: int,
    limit: int = AUDIT_SPANS_PER_BUCKET,
    topology: Topology | None = None,
) -> AuditReport:
    """Check that recent ``items_v1`` spans point only at present, fresh items.

    Per bucket, up to ``limit`` spans created in ``[since, until)`` are read.
    A violation is a referenced key with no item row (missing), or whose newest
    copy was persisted more than GC_MARGIN before the newest span that
    references it (stale: some collector reused past the bound). Counts only.
    On a replicated ``topology`` both reads cover every replica.
    """
    total = AuditReport()
    for bucket in range(BUCKETS):
        part = _audit_bucket(
            execute,
            bucket,
            since_us=since_us,
            until_us=until_us,
            limit=limit,
            topology=topology,
        )
        total.spans_sampled += part.spans_sampled
        total.references += part.references
        total.missing += part.missing
        total.stale += part.stale
        total.buckets += 1
    return total


def run_audit(
    *, execute: Execute | None = None, since_us: int | None = None
) -> dict[str, Any]:
    """Report-only audit for ``manage.py trajectory_audit``; SELECT only.

    On replicated tables it reads every replica, so a clean report cannot come
    from a replica that lacks the violating spans. ``refused`` when the
    topology is not supported.
    """
    with _executor(execute) as run:
        if not store_present(run):
            return {"status": "absent"}
        topology = resolve_topology(run)
        if topology.refusal:
            return {"status": "refused", "reason": topology.refusal}
        now_us = server_now_us(run)
        since = now_us - _us(AUDIT_WINDOW) if since_us is None else since_us
        report = audit_references(
            run,
            since_us=since,
            until_us=now_us - _us(AUDIT_SETTLE),
            topology=topology,
        )
        return {
            "status": "ok" if not report.violations else "violations",
            **report.as_dict(),
        }


__all__ = [
    "AuditReport",
    "Topology",
    "audit_references",
    "open_executor",
    "resolve_topology",
    "run_audit",
    "server_now_us",
    "store_present",
]
