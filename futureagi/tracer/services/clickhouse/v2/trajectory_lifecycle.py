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

The project audit (``manage.py trajectory_audit --project``) reads the full
history of one project instead of a sample. It enumerates the days of
``start_time`` that hold a span of the project, reads them newest first with
the same missing and stale checks, and counts the project's span, item and
trace rows on every replica. Every statement filters on the project and runs
through ``open_project_executor`` (``readonly = 2``, ``log_queries = 0``,
statement time, memory and read limits). Counts read every stored row version:
no FINAL, no projection, and masked rows included. A missing item whose every
reference in a day comes from a span created within ``AUDIT_SETTLE`` of the
run's start is counted apart, as ``missing_unsettled``, and is not a
violation: readers treat the items of such recent spans as not yet visible.
It reports counts only, never the project, a scope or an item hash, and holds
the ClickHouse driver's loggers at WARNING while it runs.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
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
    """``(project, scope, hash)`` of each item one span references.

    A ``p:`` ref maps to the project scope and any other ref to the span's
    item scope when that is set. An empty ref, or a bare ``p:`` (an empty
    hash), is skipped, as readers skip an empty hash.
    """
    for value in hashes:
        text = str(value or "")
        if not text:
            continue
        if text.startswith(PROJECT_HASH_PREFIX):
            item_hash = text[len(PROJECT_HASH_PREFIX) :]
            if item_hash:
                yield project_id, PROJECT_SCOPE_ID, item_hash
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


# ---------------------------------------------------------------------------
# Project audit (trajectory_audit --project)
# ---------------------------------------------------------------------------

TRACES_TABLE = "traces"
_GIB = 1024**3
# Limits of one project run: span rows read (--max-spans default), wall-clock
# seconds, distinct reference keys per day window, and seconds per statement.
PROJECT_MAX_SPANS = 20_000_000
PROJECT_RUN_BUDGET_S = 3600
PROJECT_WINDOW_KEY_CAP = 1_000_000
PROJECT_STATEMENT_TIMEOUT_S = 300
# Keys per item lookup, and about how many characters their literals may take
# in one statement, far below ClickHouse's default max_query_size (256 KiB).
PROJECT_KEYS_PER_LOOKUP = 1000
PROJECT_LOOKUP_TEXT_BUDGET = 96 * 1024
# Sent with every project-mode statement by open_project_executor. readonly = 2
# makes ClickHouse refuse anything but a read (2 rather than 1, so a statement
# may still carry its own SETTINGS clause). log_queries = 0 keeps these
# statements, which hold the project id, out of system.query_log. final = 0,
# optimize_use_projections = 0 and apply_deleted_mask = 0 make every count read
# each stored row version, whatever the user profile sets.
PROJECT_QUERY_SETTINGS: dict[str, Any] = {
    "readonly": 2,
    "log_queries": 0,
    "log_comment": "trajectory_audit_project",
    "use_query_cache": 0,
    "max_execution_time": PROJECT_STATEMENT_TIMEOUT_S,
    "max_memory_usage": 4 * _GIB,
    "max_bytes_to_read": 20 * _GIB,
    "skip_unavailable_shards": 0,
    "final": 0,
    "optimize_use_projections": 0,
    "apply_deleted_mask": 0,
}

# ClickHouse errors reported as ``clickhouse_limit``, by their names in
# clickhouse_driver.errors.ErrorCodes.
_LIMIT_ERROR_NAMES = (
    "TOO_MANY_ROWS",
    "TIMEOUT_EXCEEDED",
    "TOO_SLOW",
    "MEMORY_LIMIT_EXCEEDED",
    "TOO_MANY_BYTES",
    "TOO_MANY_ROWS_OR_BYTES",
)
# Errors reported as ``readonly_refused``, with the code used when the driver
# does not name one: READONLY (a write, or a readonly value the user profile
# does not allow) and SETTING_CONSTRAINT_VIOLATION (a profile constraint on
# one of the settings above).
_READONLY_ERRORS = (("READONLY", 164), ("SETTING_CONSTRAINT_VIOLATION", 452))

# Project-mode statements. ``{source}`` is the table, or _ALL_REPLICAS_SOURCE
# on replicated tables, and ``{settings}`` the matching SETTINGS clause. Every
# statement filters on ``project_id`` first.
_ALL_REPLICAS_SOURCE = "clusterAllReplicas(%(cluster)s, %(database)s, %(table)s)"
_LOCAL_READ_SETTINGS = (
    " SETTINGS final = 0, optimize_use_projections = 0, apply_deleted_mask = 0"
)
_ALL_REPLICAS_READ_SETTINGS = (
    " SETTINGS skip_unavailable_shards = 0, final = 0, "
    "optimize_use_projections = 0, apply_deleted_mask = 0"
)
_PROJECT_SPAN_COUNTS = (
    "SELECT hostName(), count(), countIf(payload_encoding = 'items_v1'), "
    "countIf(is_deleted = 1) "
    "FROM {source} WHERE project_id = toUUID(%(project)s) "
    "GROUP BY hostName(){settings}"
)
_PROJECT_ITEM_COUNTS = (
    "SELECT hostName(), count() "
    "FROM {source} WHERE project_id = toUUID(%(project)s) "
    "AND modulo(cityHash64(project_id), 32) = "
    "modulo(cityHash64(toUUID(%(project)s)), 32) "
    "GROUP BY hostName(){settings}"
)
_PROJECT_ITEM_KEYS = (
    "SELECT uniqExact(scope_id, item_hash) "
    "FROM {source} WHERE project_id = toUUID(%(project)s) "
    "AND modulo(cityHash64(project_id), 32) = "
    "modulo(cityHash64(toUUID(%(project)s)), 32){settings}"
)
_PROJECT_TRACE_COUNTS = (
    "SELECT hostName(), count() "
    "FROM {source} WHERE project_id = toUUID(%(project)s) "
    "GROUP BY hostName(){settings}"
)
_PROJECT_WINDOWS = (
    "SELECT toDate(start_time) AS window_day, count(), "
    "countIf(payload_encoding = 'items_v1') "
    "FROM {source} WHERE project_id = toUUID(%(project)s) "
    "GROUP BY window_day ORDER BY window_day DESC{settings}"
)
# One day's references grouped by key, with the newest and the oldest span
# ``created_at`` per key. A ``p:`` ref maps to the project scope and any other
# non-empty ref to the span's item scope when that is set, and a bare ``p:``
# (an empty hash) is skipped, as _span_refs maps them.
_PROJECT_WINDOW_REFS = (
    "SELECT if(startsWith(item_ref, %(prefix)s), %(project_scope)s, "
    "item_scope_id) AS ref_scope, "
    "if(startsWith(item_ref, %(prefix)s), "
    "substring(item_ref, length(%(prefix)s) + 1), item_ref) AS ref_hash, "
    "toUnixTimestamp64Micro(max(created_at)), "
    "toUnixTimestamp64Micro(min(created_at)) "
    "FROM {source} "
    "ARRAY JOIN arrayConcat(input_item_hashes, output_item_hashes, "
    "tool_def_hashes, [JSONExtractString(payload_envelope, 'in', 'sh'), "
    "JSONExtractString(payload_envelope, 'out', 'sh')]) AS item_ref "
    "WHERE project_id = toUUID(%(project)s) AND payload_encoding = 'items_v1' "
    "AND toDate(start_time) = toDate(%(day)s) AND item_ref != '' "
    "AND item_ref != %(prefix)s "
    "AND (startsWith(item_ref, %(prefix)s) OR item_scope_id != '') "
    "GROUP BY ref_scope, ref_hash LIMIT %(limit)s{settings}"
)
# The newest stored copy of each key in one batch of a window's keys.
# ``scope_id IN`` prunes on the primary key, and the key list returns only the
# keys asked for, never every item of a scope. ``item_hash`` is a
# FixedString(32), so it is compared as text.
_PROJECT_ITEM_LOOKUP = (
    "SELECT scope_id, toString(item_hash), "
    "toUnixTimestamp64Micro(max(persisted_at)) "
    "FROM {source} WHERE project_id = toUUID(%(project)s) "
    "AND modulo(cityHash64(project_id), 32) = "
    "modulo(cityHash64(toUUID(%(project)s)), 32) "
    "AND scope_id IN %(scopes)s "
    "AND (scope_id, toString(item_hash)) IN %(keys)s "
    "GROUP BY scope_id, item_hash{settings}"
)

# Loggers the ClickHouse driver writes from. At DEBUG it logs each statement
# with its parameters substituted, here the project id and scope ids, and it
# can log the server's own log lines, which can quote a statement.
_DRIVER_LOGGERS = (
    "clickhouse_driver",
    "clickhouse_driver.client",
    "clickhouse_driver.connection",
    "clickhouse_driver.log",
    "clickhouse_driver.streams.native",
)


@contextmanager
def _quiet_driver_logs() -> Iterator[None]:
    """Hold every ClickHouse driver logger at WARNING or above for one run.

    The level is set on each logger, not only on the package logger, because a
    level set on a child logger overrides its parent. The previous levels are
    restored afterwards.
    """
    names = set(_DRIVER_LOGGERS)
    names.update(
        name
        for name, known in list(logging.Logger.manager.loggerDict.items())
        if name.startswith("clickhouse_driver.") and isinstance(known, logging.Logger)
    )
    loggers = [logging.getLogger(name) for name in sorted(names)]
    previous = [(driver_logger, driver_logger.level) for driver_logger in loggers]
    for driver_logger in loggers:
        if driver_logger.getEffectiveLevel() < logging.WARNING:
            driver_logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        for driver_logger, level in previous:
            driver_logger.setLevel(level)


def open_project_executor() -> tuple[Execute, Callable[[], None]]:
    """``(execute, close)`` for ``trajectory_audit --project``.

    Every statement carries PROJECT_QUERY_SETTINGS, so ClickHouse itself
    refuses anything but a read and leaves the statements out of the query
    log. The default audit keeps ``open_executor``.
    """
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
        send_receive_timeout=PROJECT_STATEMENT_TIMEOUT_S + 30,
    )

    def execute(sql: str, params: dict | None = None) -> list:
        settings = dict(PROJECT_QUERY_SETTINGS)
        return list(client.execute(sql, params or {}, settings=settings))

    return execute, client.disconnect


@contextmanager
def _project_executor(execute: Execute | None) -> Iterator[Execute]:
    if execute is not None:
        yield execute
        return
    run, close = open_project_executor()
    try:
        yield run
    finally:
        close()


def clickhouse_error_reason(exc: BaseException) -> str:
    """Stable reason code for a failed project-mode statement.

    Only the error's numeric code is read. Its text, which can hold the
    statement and so the project id, is never used.
    """
    from clickhouse_driver.errors import ErrorCodes

    code = getattr(exc, "code", None)
    if not isinstance(code, int):
        return "clickhouse_error"
    refused = {getattr(ErrorCodes, n, fallback) for n, fallback in _READONLY_ERRORS}
    limits = {getattr(ErrorCodes, n, None) for n in _LIMIT_ERROR_NAMES}
    if code in refused:
        return "readonly_refused"
    if code in limits:
        return "clickhouse_limit"
    return "clickhouse_error"


@dataclass
class ProjectReport:
    """Counts of one project audit; never the project, a scope or a hash.

    ``missing_unsettled`` counts missing keys whose every reference in a day
    is younger than AUDIT_SETTLE at the run's start. It is not a violation.
    """

    replicas: int = 0
    windows_total: int = 0
    windows_read: int = 0
    span_rows_max_replica: int = 0
    span_rows_min_replica: int = 0
    items_v1_rows_max_replica: int = 0
    deleted_rows_max_replica: int = 0
    reference_keys: int = 0
    missing: int = 0
    missing_unsettled: int = 0
    stale: int = 0
    item_rows_max_replica: int = 0
    item_keys: int = 0
    # None when the traces table does not exist.
    trace_rows_max_replica: int | None = None

    @property
    def violations(self) -> int:
        return self.missing + self.stale

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "violations": self.violations}


def _table_exists(execute: Execute, table: str) -> bool:
    rows = execute(
        "SELECT count() FROM system.tables "
        "WHERE database = currentDatabase() AND name = %(table)s",
        {"table": table},
    )
    return bool(rows and rows[0][0])


def _project_statement(template: str, topology: Topology, table: str) -> str:
    if topology.replicated:
        return template.format(
            source=_ALL_REPLICAS_SOURCE, settings=_ALL_REPLICAS_READ_SETTINGS
        )
    return template.format(source=table, settings=_LOCAL_READ_SETTINGS)


@dataclass(frozen=True)
class _ProjectReads:
    """Project-mode SELECTs for one project on one topology."""

    execute: Execute
    project: str
    topology: Topology

    def read(self, template: str, table: str, **params: Any) -> list:
        statement = _project_statement(template, self.topology, table)
        scope = {"project": self.project, **_replica_params(self.topology, table)}
        return self.execute(statement, {**scope, **params})


def _replica_max(rows: list, column: int) -> int:
    return max((int(row[column] or 0) for row in rows), default=0)


def _replica_min(rows: list, column: int, replicas: int) -> int:
    """Smallest count over replicas.

    A replica that holds no row of the project returns no group, so the
    smallest count is 0 whenever fewer rows than replicas come back.
    """
    if not rows or len(rows) < replicas:
        return 0
    return min(int(row[column] or 0) for row in rows)


def _count_project_rows(reads: _ProjectReads, report: ProjectReport) -> None:
    """Span, item and trace row counts of the project.

    Plain ``count()`` without FINAL, so unmerged versions count, and per
    replica (grouped by ``hostName()``) except ``item_keys``, which counts
    distinct keys over the union of replicas.
    """
    spans = reads.read(_PROJECT_SPAN_COUNTS, SPANS_TABLE)
    report.span_rows_max_replica = _replica_max(spans, 1)
    report.span_rows_min_replica = _replica_min(spans, 1, report.replicas)
    report.items_v1_rows_max_replica = _replica_max(spans, 2)
    report.deleted_rows_max_replica = _replica_max(spans, 3)
    items = reads.read(_PROJECT_ITEM_COUNTS, ITEMS_TABLE)
    report.item_rows_max_replica = _replica_max(items, 1)
    keys = reads.read(_PROJECT_ITEM_KEYS, ITEMS_TABLE)
    report.item_keys = int(keys[0][0] or 0) if keys else 0
    if _table_exists(reads.execute, TRACES_TABLE):
        traces = reads.read(_PROJECT_TRACE_COUNTS, TRACES_TABLE)
        report.trace_rows_max_replica = _replica_max(traces, 1)


def _lookup_params(
    batch: Sequence[tuple[str, str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """``(scopes, keys)`` parameters of one item lookup."""
    keys = tuple(batch)
    scopes = tuple(sorted({scope for scope, _item_hash in keys}))
    if len(keys) == 1:
        # ``(('s', 'h'))`` reads as one tuple, not as a set of one tuple; the
        # repeated key keeps it a set with the same member.
        keys = keys * 2
    return scopes, keys


def _lookup_batches(
    keys: Iterable[tuple[str, str]],
) -> Iterator[tuple[tuple[str, ...], tuple[tuple[str, str], ...]]]:
    """``(scopes, keys)`` of each item lookup for one window's keys.

    A batch holds at most PROJECT_KEYS_PER_LOOKUP keys over at most
    SCOPES_PER_LOOKUP scopes, and their literals stay within about
    PROJECT_LOOKUP_TEXT_BUDGET characters (each key counts its scope twice:
    once in the scope list, once in the key list).
    """
    batch: list[tuple[str, str]] = []
    scopes: set[str] = set()
    size = 0
    for key in sorted(keys):
        cost = 2 * len(key[0]) + len(key[1]) + 12
        if batch and (
            len(batch) >= PROJECT_KEYS_PER_LOOKUP
            or size + cost > PROJECT_LOOKUP_TEXT_BUDGET
            or (key[0] not in scopes and len(scopes) >= SCOPES_PER_LOOKUP)
        ):
            yield _lookup_params(batch)
            batch, scopes, size = [], set(), 0
        batch.append(key)
        scopes.add(key[0])
        size += cost
    if batch:
        yield _lookup_params(batch)


@dataclass(frozen=True)
class _WindowCounts:
    reference_keys: int
    missing: int
    missing_unsettled: int
    stale: int


def _read_project_window(
    reads: _ProjectReads,
    day: Any,
    key_cap: int,
    settled_before_us: int,
    out_of_time: Callable[[], bool],
) -> _WindowCounts | None:
    """The counts of one day's references, or None when stopped.

    One SELECT groups the day's references by key in ClickHouse, with the
    newest and the oldest span ``created_at`` per key. The item lookups then
    ask for those keys only, in batches (``_lookup_batches``), and the
    comparison is done here. A missing key whose oldest reference that day is
    at or after ``settled_before_us`` counts as ``missing_unsettled``: readers
    treat the items of such recent spans as not yet visible, not as gone. A
    missing key with an older reference counts as ``missing``. None when the
    day holds more than ``key_cap`` keys or the run time budget runs out.
    """
    rows = reads.read(
        _PROJECT_WINDOW_REFS,
        SPANS_TABLE,
        day=day,
        prefix=PROJECT_HASH_PREFIX,
        project_scope=PROJECT_SCOPE_ID,
        limit=key_cap + 1,
    )
    if len(rows) > key_cap:
        return None
    newest_ref: dict[tuple[str, str], int] = {}
    oldest_ref: dict[tuple[str, str], int] = {}
    for scope_id, item_hash, newest_us, oldest_us in rows:
        key = (str(scope_id), str(item_hash))
        newest_ref[key] = max(newest_ref.get(key, 0), int(newest_us))
        oldest = int(oldest_us)
        oldest_ref[key] = min(oldest_ref.get(key, oldest), oldest)
    persisted: dict[tuple[str, str], int] = {}
    for scopes, keys in _lookup_batches(newest_ref):
        if out_of_time():
            return None
        found = reads.read(_PROJECT_ITEM_LOOKUP, ITEMS_TABLE, scopes=scopes, keys=keys)
        for scope_id, item_hash, stored_us in found:
            key = (str(scope_id), str(item_hash).rstrip("\x00"))
            if key in newest_ref:
                persisted[key] = max(persisted.get(key, 0), int(stored_us))
    bound = _us(GC_MARGIN)
    missing = unsettled = stale = 0
    for key, created_us in newest_ref.items():
        stored = persisted.get(key)
        if stored is None:
            if oldest_ref[key] >= settled_before_us:
                unsettled += 1
            else:
                missing += 1
        elif stored < created_us - bound:
            stale += 1
    return _WindowCounts(len(newest_ref), missing, unsettled, stale)


def _read_project_windows(
    reads: _ProjectReads,
    report: ProjectReport,
    span_cap: int,
    key_cap: int,
    settled_before_us: int,
    out_of_time: Callable[[], bool],
) -> None:
    """Read the project's day windows, newest first, until done or a limit.

    The windows are the distinct days of ``start_time`` among the project's
    spans, from one grouped read over every replica, never a calendar range:
    a span stored with a zero or far-off start time adds one window, not
    thousands. Each window filters on the same ``toDate(start_time)``, the
    partition key of ``spans``. A day without an ``items_v1`` span holds no
    reference and needs no read. The run stops before a window that would
    take the span rows read past ``span_cap``.
    """
    found = reads.read(_PROJECT_WINDOWS, SPANS_TABLE)
    windows = sorted(found, key=lambda row: row[0], reverse=True)
    report.windows_total = len(windows)
    spans_read = 0
    for day, total, pointers in windows:
        if out_of_time():
            return
        if int(pointers or 0):
            rows = int(total or 0)
            if spans_read + rows > span_cap:
                return
            counts = _read_project_window(
                reads, day, key_cap, settled_before_us, out_of_time
            )
            if counts is None:
                return
            spans_read += rows
            report.reference_keys += counts.reference_keys
            report.missing += counts.missing
            report.missing_unsettled += counts.missing_unsettled
            report.stale += counts.stale
        report.windows_read += 1


def _project_result(
    report: ProjectReport,
    status: str,
    complete: bool,
    elapsed_s: float,
    reason: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "mode": "project",
        "status": status,
        "complete": complete,
        **report.as_dict(),
        "elapsed_s": round(elapsed_s, 1),
    }
    if reason is not None:
        result["reason"] = reason
    return result


def run_project_audit(
    project_id: str,
    *,
    execute: Execute | None = None,
    max_spans: int | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Full-history audit of one project for ``trajectory_audit --project``.

    ``project_id`` must be a UUID. SELECT only, and every statement on a data
    table filters on the project. Statuses: ``ok`` (also with
    ``missing_unsettled`` above 0); ``absent`` (040 not applied); ``refused``
    (topology); ``violations``; ``partial`` (``max_spans``, the per-window key
    cap or the run time budget was reached before every window was read);
    ``error`` (a ClickHouse error or limit, reported by a stable reason code
    only). The ClickHouse driver's loggers stay at WARNING during the run.
    """
    project = str(uuid.UUID(str(project_id)))
    span_cap = PROJECT_MAX_SPANS if max_spans is None else int(max_spans)
    key_cap = PROJECT_WINDOW_KEY_CAP
    budget_s = PROJECT_RUN_BUDGET_S
    started = clock()

    def out_of_time() -> bool:
        return clock() - started >= budget_s

    report = ProjectReport()
    try:
        with _quiet_driver_logs(), _project_executor(execute) as run:
            if not store_present(run):
                return {"mode": "project", "status": "absent"}
            topology = resolve_topology(run)
            if topology.refusal:
                return {
                    "mode": "project",
                    "status": "refused",
                    "reason": topology.refusal,
                }
            report.replicas = topology.hosts if topology.replicated else 1
            # Server time, as the default audit uses. The items of a key
            # referenced only by spans created after this cutoff may still be
            # replicating.
            settled_before_us = server_now_us(run) - _us(AUDIT_SETTLE)
            reads = _ProjectReads(run, project, topology)
            _count_project_rows(reads, report)
            _read_project_windows(
                reads, report, span_cap, key_cap, settled_before_us, out_of_time
            )
    except Exception as exc:  # noqa: BLE001 - boundary; only a reason code leaves
        # Django's command runner handles only CommandError: any other
        # exception would be printed with its text, which can hold the
        # statement and so the project id. Only a stable reason code leaves.
        reason = clickhouse_error_reason(exc)
        return _project_result(report, "error", False, clock() - started, reason)
    complete = report.windows_read == report.windows_total
    if report.violations:
        status = "violations"
    elif not complete:
        status = "partial"
    else:
        status = "ok"
    return _project_result(report, status, complete, clock() - started)


__all__ = [
    "PROJECT_QUERY_SETTINGS",
    "AuditReport",
    "ProjectReport",
    "Topology",
    "audit_references",
    "clickhouse_error_reason",
    "open_executor",
    "open_project_executor",
    "resolve_topology",
    "run_audit",
    "run_project_audit",
    "server_now_us",
    "store_present",
]
