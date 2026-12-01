"""Read-only runtime health and shard-skew diagnosis of a sharded ClickHouse cluster.

``python manage.py ch25_cluster_health`` drives this module, and the hosted 3x2
acceptance calls it during and after a replica loss. Every statement is a single
SELECT over ``system`` tables (plus, for the optional schema check, the
cluster's receipt ledger and the logical tables for skew diagnosis), checked
client-side and sent with ``readonly=2`` so the server refuses anything else.
Nothing here writes, optimizes, reloads, repairs or reshards.

Collection fans out with ``clusterAllReplicas`` and ``skip_unavailable_shards=1``
on purpose: a node that cannot answer is *reported* (``node_unreachable``)
instead of aborting the report. The expected inventory is the initiator's
``system.clusters``; each answering node names itself by its own ``is_local``
row, so a node's (shard, replica) label never depends on DNS or hostnames.

``evaluate`` is a pure function of the collected rows, so every threshold is
tested without a server. A section whose query fails is a finding of its own
(the condition is ``critical``, "check failed"), never a silent pass.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from .cluster_runtime import (
    DEFAULT_MAX_REPLICA_DELAY_S,
    ClusterModeError,
    read_consistency_settings,
    validate_cluster_name,
)

OK, WARNING, CRITICAL, NOT_CHECKED = "ok", "warning", "critical", "not_checked"
_RANK = {NOT_CHECKED: -1, OK: 0, WARNING: 1, CRITICAL: 2}

#: Every condition a report carries, in display order. ``ok`` means evaluated
#: with no finding; ``not_checked`` means the caller skipped it.
CONDITIONS = (
    "topology",
    "node_unreachable",
    "version_skew",
    "timezone_skew",
    "keeper_session",
    "replica_inactive",
    "replica_readonly",
    "replication_queue",
    "replication_queue_age",
    "replica_delay",
    "lost_parts",
    "parts_per_partition",
    "inserts_delayed",
    "distribution_queue",
    "ddl_queue",
    "disk_free",
    "shard_skew",
    "schema_drift",
)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z_0-9]{0,127}$")
_SELECT = re.compile(r"\s*(SELECT|WITH)\b", re.IGNORECASE)
# Columns that make a routing key tenant-only: every row of a tenant lands on
# one shard by design, so its shard sizes follow tenant sizes.
TENANT_COLUMNS = frozenset({"project_id", "workspace_id"})
_HEALTH_SETTINGS = {"readonly": 2, "skip_unavailable_shards": 1}
# Diagnosis reads logical tables: a missing shard or unmerged per-shard groups
# would hide exactly the rows being diagnosed, so both are forced off.
DIAGNOSIS_SETTINGS = {
    "skip_unavailable_shards": 0,
    "distributed_group_by_no_merge": 0,
    "optimize_skip_unused_shards": 0,
    "max_execution_time": 300,
}
_LEDGER = "cluster_schema_versions"


class HealthError(ValueError):
    """A health/diagnosis request was refused; nothing was sent."""


class ReadOnlyHealthClient:
    """SELECT only, ``readonly=2`` (server enforced); unreachable nodes are skipped.

    A caller may tighten ``skip_unavailable_shards`` back to 0 (the schema
    verifier needs every node), never relax ``readonly``.
    """

    def __init__(self, client):
        self._client = client
        self.statements: list[str] = []

    def query(self, sql, parameters=None, settings=None):
        if not _SELECT.match(sql) or ";" in sql:
            raise HealthError("health checks send single SELECT statements only")
        self.statements.append(sql)
        merged = {**_HEALTH_SETTINGS, **(settings or {}), "readonly": 2}
        return self._client.query(sql, parameters=parameters or {}, settings=merged)


def _identifier(value, what):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise HealthError(f"{what} must be a plain identifier")
    return value


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Thresholds:
    """Breach thresholds. Defaults are starting points, not tuned SLOs."""

    replication_queue_warn: int = 50
    replication_queue_critical: int = 500
    queue_age_warn_s: int = 300
    queue_age_critical_s: int = 1800
    replica_delay_warn_s: int = 10
    # Distributed reads skip a replica lagging this long (the read profile's
    # max_replica_delay_for_distributed_queries); both replicas past it fail reads.
    replica_delay_critical_s: int = DEFAULT_MAX_REPLICA_DELAY_S
    # Fractions of the node's parts_to_delay_insert for one partition.
    parts_warn_ratio: float = 0.5
    parts_critical_ratio: float = 1.0
    # lost_part_count is cumulative and Keeper-persisted; after an investigated
    # loss raise this to the current count so only a NEW loss breaches.
    lost_parts_allowed: int = 0
    distribution_files_warn: int = 1
    distribution_files_critical: int = 100
    ddl_age_warn_s: int = 60
    ddl_age_critical_s: int = 600
    disk_free_warn_pct: float = 20.0
    disk_free_critical_pct: float = 10.0
    skew_warn_pct: float = 10.0
    skew_critical_pct: float = 25.0
    # Below this many rows (all shards) skew is sampling noise, not a finding.
    skew_min_rows: int = 100_000

    def __post_init__(self):
        for item in fields(self):
            value = getattr(self, item.name)
            if not isinstance(value, int | float) or value < 0 or math.isnan(value):
                raise HealthError(
                    f"threshold {item.name} must be a non-negative number"
                )
        pairs = (
            ("replication_queue_warn", "replication_queue_critical"),
            ("queue_age_warn_s", "queue_age_critical_s"),
            ("replica_delay_warn_s", "replica_delay_critical_s"),
            ("parts_warn_ratio", "parts_critical_ratio"),
            ("distribution_files_warn", "distribution_files_critical"),
            ("ddl_age_warn_s", "ddl_age_critical_s"),
            ("skew_warn_pct", "skew_critical_pct"),
        )
        for warn, critical in pairs:
            if getattr(self, warn) > getattr(self, critical):
                raise HealthError(f"threshold {warn} must not exceed {critical}")
        if self.disk_free_warn_pct < self.disk_free_critical_pct:
            raise HealthError(
                "threshold disk_free_warn_pct must not be below disk_free_critical_pct"
            )

    @classmethod
    def from_env(cls, env=None, overrides: Mapping[str, str] | None = None):
        """Defaults bound to the configured read-staleness ceiling, plus overrides."""
        ceiling = read_consistency_settings(env)[
            "max_replica_delay_for_distributed_queries"
        ]
        values = {
            "replica_delay_critical_s": ceiling,
            "replica_delay_warn_s": min(cls.replica_delay_warn_s, ceiling),
        }
        types = {item.name: item.type for item in fields(cls)}
        for name, raw in (overrides or {}).items():
            if name not in types:
                raise HealthError(f"unknown threshold {name!r}")
            try:
                values[name] = float(raw) if types[name] == "float" else int(raw)
            except (TypeError, ValueError):
                raise HealthError(f"threshold {name} must be a number") from None
        return cls(**values)


def parse_threshold_overrides(items) -> dict[str, str]:
    overrides = {}
    for item in items or ():
        name, sep, value = str(item).partition("=")
        if not sep or not name.strip():
            raise HealthError(f"threshold override {item!r} must be NAME=VALUE")
        overrides[name.strip()] = value.strip()
    return overrides


# ---------------------------------------------------------------------------
# Collection (read-only)
# ---------------------------------------------------------------------------


def _sql(cluster):
    """Every collection statement; ``{c}`` is a validated identifier."""
    every = f"clusterAllReplicas('{cluster}', system.%s)"
    return {
        "expected": (
            "SELECT shard_num, replica_num, host_name, errors_count FROM system.clusters "
            "WHERE cluster = %(c)s ORDER BY shard_num, replica_num"
        ),
        "answered": (
            "SELECT hostName(), shard_num, replica_num, version(), serverTimezone(), uptime() "
            f"FROM {every % 'clusters'} WHERE cluster = %(c)s AND is_local"
        ),
        "parts": (
            "SELECT host, table, toUInt64(sum(n)), toUInt64(max(n)), toUInt64(sum(r)), "
            "toUInt64(sum(b)) FROM (SELECT hostName() AS host, table, partition_id, "
            "count() AS n, sum(rows) AS r, sum(bytes_on_disk) AS b "
            f"FROM {every % 'parts'} WHERE database = %(db)s AND active "
            "GROUP BY host, table, partition_id) GROUP BY host, table ORDER BY host, table"
        ),
        "merge_tree_settings": (
            f"SELECT hostName(), name, value FROM {every % 'merge_tree_settings'} "
            "WHERE name IN ('parts_to_delay_insert', 'parts_to_throw_insert')"
        ),
        "replicas": (
            "SELECT hostName(), table, is_readonly, is_session_expired, queue_size, "
            "if(queue_oldest_time = toDateTime(0), 0, "
            "toUInt64(greatest(0, dateDiff('second', queue_oldest_time, now())))), "
            "absolute_delay, total_replicas, active_replicas, lost_part_count "
            f"FROM {every % 'replicas'} WHERE database = %(db)s ORDER BY 1, 2"
        ),
        "keeper": (
            f"SELECT hostName(), name, is_expired FROM {every % 'zookeeper_connection'}"
        ),
        "keeper_read": "SELECT count() FROM system.zookeeper WHERE path = '/'",
        "events": (
            f"SELECT hostName(), event, value FROM {every % 'events'} "
            "WHERE event IN ('DelayedInserts', 'RejectedInserts')"
        ),
        "metrics": (
            f"SELECT hostName(), value FROM {every % 'metrics'} "
            "WHERE metric = 'DelayedInserts'"
        ),
        "distribution": (
            "SELECT hostName(), table, data_files, broken_data_files, is_blocked, error_count "
            f"FROM {every % 'distribution_queue'} WHERE database = %(db)s"
        ),
        "ddl": (
            "SELECT entry, host, ifNull(toString(status), 'Unknown'), "
            "toUInt64(greatest(0, dateDiff('second', query_create_time, now()))) "
            "FROM system.distributed_ddl_queue WHERE cluster = %(c)s "
            "AND ifNull(toString(status), 'Unknown') NOT IN ('Finished', 'Removing')"
        ),
        "disks": (
            "SELECT hostName(), name, free_space, total_space "
            f"FROM {every % 'disks'} WHERE total_space > 0 AND NOT is_remote"
        ),
        "routing": (
            "SELECT name, engine_full FROM system.tables "
            "WHERE database = %(db)s AND engine = 'Distributed' ORDER BY name"
        ),
    }


def _error(exc):
    from .cluster_commands import TRANSPORT_ERRORS

    if isinstance(exc, TRANSPORT_ERRORS):
        return "ClickHouse transport unavailable; check endpoint reachability and credentials"
    text = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {text[:300]}"


def collect(
    client,
    topology,
    *,
    steps=None,
    sample_seconds: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Rows from every node (and the initiator).

    Initial inventory transport failure raises for the command's unavailable
    initiator report. Other failed sections become sanitized critical findings.

    ``steps``: the packaged schema plan; when given, the live objects are
    verified against it and the receipt ledger is read (``schema_drift``).
    ``sample_seconds`` > 0 samples the insert delay/reject counters twice.
    """
    try:
        cluster = validate_cluster_name(topology.cluster)
    except ClusterModeError as exc:
        raise HealthError(str(exc)) from None
    database = _identifier(topology.database, "database")
    reader = ReadOnlyHealthClient(client)
    statements = _sql(cluster)
    snapshot = {
        "cluster": cluster,
        "database": database,
        "shard_count": int(topology.shards),
        "replica_count": int(topology.replicas),
        "sampled_seconds": float(sample_seconds),
        "errors": {},
    }
    parameters = {"c": cluster, "db": database}

    def rows(section, key=None):
        try:
            result = reader.query(statements[key or section], parameters)
        except Exception as exc:  # reported, never swallowed silently
            from .cluster_commands import TRANSPORT_ERRORS

            if section == "expected" and isinstance(exc, TRANSPORT_ERRORS):
                raise
            snapshot["errors"][section] = _error(exc)
            return None
        return [list(row) for row in result.result_rows]

    for section in (
        "expected",
        "answered",
        "parts",
        "merge_tree_settings",
        "replicas",
        "keeper",
        "keeper_read",
        "metrics",
        "distribution",
        "ddl",
        "disks",
        "routing",
    ):
        snapshot[section] = rows(section)
    if sample_seconds > 0:
        snapshot["events_before"] = rows("events_before", "events")
        sleep(sample_seconds)
    snapshot["events"] = rows("events")
    if steps is not None:
        snapshot["schema"] = _collect_schema(reader, topology, steps)
    return snapshot


def _collect_schema(reader, topology, steps):
    from .cluster_apply import verify

    schema: dict[str, Any] = {"steps": {step.key: step.checksum for step in steps}}
    try:
        verify(reader, topology, steps)
        schema["verify_error"] = None
    except Exception as exc:  # noqa: BLE001 - health reports, never raises
        schema["verify_error"] = _error(exc)
    try:
        schema["ledger"] = [
            [identity, step, digest.decode() if isinstance(digest, bytes) else digest]
            for identity, step, digest in reader.query(
                f"SELECT identity, step, sha256 FROM {topology.database}.{_LEDGER}"
            ).result_rows
        ]
        schema["ledger_error"] = None
    except Exception as exc:  # noqa: BLE001 - health reports, never raises
        schema["ledger"], schema["ledger_error"] = None, _error(exc)
    schema["identity"] = topology.identity
    return schema


# ---------------------------------------------------------------------------
# Evaluation (pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    condition: str
    severity: str
    subject: str
    detail: str


@dataclass
class Report:
    cluster: str
    database: str
    conditions: dict[str, str]
    findings: list[Finding]
    nodes: list[dict] = field(default_factory=list)
    tables: list[dict] = field(default_factory=list)
    skew: list[dict] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    thresholds: dict = field(default_factory=dict)

    @property
    def status(self) -> str:
        worst = max((_RANK[s] for s in self.conditions.values()), default=0)
        return next(name for name, rank in _RANK.items() if rank == max(worst, 0))

    def breaches(self, fail_on=WARNING) -> list[Finding]:
        return [f for f in self.findings if _RANK[f.severity] >= _RANK[fail_on]]

    def as_dict(self) -> dict:
        return {
            "cluster": self.cluster,
            "database": self.database,
            "status": self.status,
            "conditions": dict(self.conditions),
            "findings": [asdict(f) for f in self.findings],
            "nodes": self.nodes,
            "tables": self.tables,
            "skew": self.skew,
            "errors": dict(self.errors),
            "thresholds": dict(self.thresholds),
        }


def unavailable_initiator_report(topology, endpoint, thresholds) -> Report:
    """A failed initiator transport is critical, not an empty successful check."""
    detail = (
        "initiator unavailable; node inventory and all other checks were NOT checked"
    )
    return Report(
        cluster=topology.cluster,
        database=topology.database,
        conditions={
            name: CRITICAL if name == "node_unreachable" else NOT_CHECKED
            for name in CONDITIONS
        },
        findings=[
            Finding("node_unreachable", CRITICAL, f"initiator {endpoint}", detail)
        ],
        errors={"initiator": detail},
        thresholds=asdict(thresholds),
    )


class _Findings:
    def __init__(self):
        self.items: list[Finding] = []
        self.checked: dict[str, str] = {}

    def check(self, condition):
        self.checked.setdefault(condition, OK)

    def add(self, condition, severity, subject, detail):
        self.items.append(Finding(condition, severity, subject, detail))
        current = self.checked.get(condition, OK)
        if _RANK[severity] > _RANK[current]:
            self.checked[condition] = severity

    def failed(self, condition, section, error):
        self.add(condition, CRITICAL, f"check {section}", f"check failed: {error}")


def _level(value, warn, critical, *, above=True):
    """Severity of ``value`` against a warn/critical pair (``above`` = higher is worse)."""
    if above:
        if value >= critical:
            return CRITICAL
        if value >= warn:
            return WARNING
        return None
    if value < critical:
        return CRITICAL
    if value < warn:
        return WARNING
    return None


def routing_key(engine_full):
    """The sharding-key expression of a ``Distributed(...)`` engine, or None."""
    from .cluster_migrate import engine_arguments

    arguments = engine_arguments(engine_full or "")
    return arguments[3] if len(arguments) >= 4 else None


def key_columns(expression, columns=None):
    """Column identifiers of a routing expression, in order (functions excluded)."""
    names = []
    for match in re.finditer(r"[A-Za-z_][A-Za-z_0-9]*(?=\s*(\()?)", expression or ""):
        if match.group(1) or match.group(0) in names:
            continue
        if columns is None or match.group(0) in columns:
            names.append(match.group(0))
    return names


def key_class(expression):
    columns = key_columns(expression)
    if not columns:
        return "constant"
    return "tenant" if set(columns) <= TENANT_COLUMNS else "identity"


class _Context:
    """Node inventory shared by the evaluators: host -> (shard, replica)."""

    def __init__(self, snapshot, out, thresholds):
        self.snapshot, self.out, self.thresholds = snapshot, out, thresholds
        self.errors = snapshot.get("errors", {})
        self.slots: dict[str, tuple[int, int]] = {}
        self.nodes: list[dict] = []

    def label(self, host):
        slot = self.slots.get(host)
        return f"shard {slot[0]} replica {slot[1]} ({host})" if slot else f"host {host}"

    def shard(self, host):
        slot = self.slots.get(host)
        return f"shard {slot[0]}" if slot else f"host {host}"

    def rows(self, section, *conditions):
        """The section's rows, or None after marking every dependent condition failed."""
        rows = self.snapshot.get(section)
        if rows is None:
            for condition in conditions:
                self.out.failed(
                    condition, section, self.errors.get(section, "not collected")
                )
        return rows


def evaluate(snapshot: Mapping, thresholds: Thresholds | None = None) -> Report:
    thresholds = thresholds or Thresholds()
    ctx = _Context(snapshot, _Findings(), thresholds)
    _evaluate_nodes(ctx)
    _evaluate_keeper(ctx)
    _evaluate_replicas(ctx)
    tables = _evaluate_parts(ctx)
    _evaluate_inserts(ctx)
    _evaluate_distribution(ctx)
    _evaluate_ddl(ctx)
    _evaluate_disks(ctx)
    skew = _evaluate_skew(ctx, tables)
    _evaluate_schema(snapshot, ctx.out)
    out = ctx.out
    conditions = {name: out.checked.get(name, NOT_CHECKED) for name in CONDITIONS}
    findings = sorted(
        out.items,
        key=lambda f: (-_RANK[f.severity], CONDITIONS.index(f.condition), f.subject),
    )
    return Report(
        cluster=snapshot.get("cluster", ""),
        database=snapshot.get("database", ""),
        conditions=conditions,
        findings=findings,
        nodes=ctx.nodes,
        tables=tables,
        skew=skew,
        errors=dict(ctx.errors),
        thresholds=asdict(thresholds),
    )


def _evaluate_nodes(ctx):
    out, snapshot = ctx.out, ctx.snapshot
    for condition in ("topology", "node_unreachable", "version_skew", "timezone_skew"):
        out.check(condition)
    expected_rows = ctx.rows("expected", "topology", "node_unreachable")
    answered_rows = ctx.rows(
        "answered", "node_unreachable", "version_skew", "timezone_skew"
    )
    expected = {(int(s), int(r)): host for s, r, host, _ in expected_rows or []}
    declared = {
        (s, r)
        for s in range(1, snapshot["shard_count"] + 1)
        for r in range(1, snapshot["replica_count"] + 1)
    }
    cluster = f"cluster {snapshot['cluster']}"
    if expected_rows is not None and not expected:
        out.add(
            "topology",
            CRITICAL,
            cluster,
            "the cluster is not defined in the initiator's remote_servers",
        )
    elif expected_rows is not None and set(expected) != declared:
        out.add(
            "topology",
            CRITICAL,
            cluster,
            f"remote_servers has {len(expected)} replica slot(s); the declared "
            f"topology is {snapshot['shard_count']} shard(s) x {snapshot['replica_count']} replica(s)",
        )
    answered: dict[tuple[int, int], dict[str, Any]] = {}
    for host, s, r, version, timezone, uptime in answered_rows or []:
        key = (int(s), int(r))
        if key in answered:
            out.add(
                "topology",
                CRITICAL,
                f"shard {s} replica {r}",
                f"two nodes ({answered[key]['host']}, {host}) claim this slot in their "
                "own remote_servers",
            )
            continue
        if host in ctx.slots:
            out.add(
                "topology",
                CRITICAL,
                f"host {host}",
                "two slots report the same hostName(); per-node rows are ambiguous",
            )
        if expected_rows is not None and key not in expected:
            out.add(
                "topology",
                CRITICAL,
                f"host {host}",
                f"its own remote_servers places it at shard {s} replica {r}, which the "
                "initiator does not define",
            )
        answered[key] = {
            "host": host,
            "version": str(version),
            "timezone": str(timezone),
            "uptime_s": int(uptime),
        }
        ctx.slots[host] = key
    errors_by_slot = {(int(s), int(r)): int(e) for s, r, _, e in expected_rows or []}
    for key in sorted(set(expected) | set(answered)):
        node = answered.get(key)
        ctx.nodes.append(
            {
                "shard": key[0],
                "replica": key[1],
                "host": node["host"] if node else expected.get(key),
                "reachable": node is not None,
                "version": node["version"] if node else None,
                "timezone": node["timezone"] if node else None,
                "uptime_s": node["uptime_s"] if node else None,
                "initiator_connection_errors": errors_by_slot.get(key, 0),
            }
        )
        if node is None and answered_rows is not None:
            out.add(
                "node_unreachable",
                CRITICAL,
                f"shard {key[0]} replica {key[1]} ({expected[key]})",
                "did not answer clusterAllReplicas (down, unresolvable or refusing "
                "connections)",
            )
    for condition, attribute in (
        ("version_skew", "version"),
        ("timezone_skew", "timezone"),
    ):
        if len({node[attribute] for node in answered.values()}) > 1:
            per_node = ", ".join(
                f"s{s}r{r}={node[attribute]}"
                for (s, r), node in sorted(answered.items())
            )
            out.add(
                condition,
                CRITICAL,
                cluster,
                f"nodes disagree on {attribute}: {per_node}",
            )


def _evaluate_keeper(ctx):
    out = ctx.out
    out.check("keeper_session")
    # The initiator must complete a real Keeper read (system.zookeeper).
    ctx.rows("keeper_read", "keeper_session")
    rows = ctx.rows("keeper", "keeper_session")
    if rows is None:
        return
    reachable = [node for node in ctx.nodes if node["reachable"]]
    if not reachable:
        out.add(
            "keeper_session",
            CRITICAL,
            f"cluster {ctx.snapshot['cluster']}",
            "no node answered; Keeper sessions cannot be attributed",
        )
    sessions = {host: int(expired) for host, name, expired in rows if name == "default"}
    for node in reachable:
        expired = sessions.get(node["host"])
        if expired is None:
            out.add(
                "keeper_session",
                CRITICAL,
                ctx.label(node["host"]),
                "no Keeper session (replicated tables turn read-only, ON CLUSTER DDL "
                "stalls)",
            )
        elif expired:
            out.add(
                "keeper_session",
                CRITICAL,
                ctx.label(node["host"]),
                "Keeper session expired",
            )


_REPLICA_CONDITIONS = (
    "replica_inactive",
    "replica_readonly",
    "replication_queue",
    "replication_queue_age",
    "replica_delay",
    "lost_parts",
)


def _evaluate_replicas(ctx):
    out, thresholds = ctx.out, ctx.thresholds
    for condition in _REPLICA_CONDITIONS:
        out.check(condition)
    rows = ctx.rows("replicas", *_REPLICA_CONDITIONS)
    per_shard = ctx.snapshot["replica_count"]
    reported = set()
    for row in rows or []:
        host, table, readonly, expired, queue, age, delay, total, active, lost = row
        where = f"{ctx.label(host)} {table}"
        if table == _LEDGER:
            # The receipt ledger is ONE replication group over every node
            # ({shard}-{replica}), not one per shard.
            group = f"cluster {ctx.snapshot['cluster']}"
            declared = per_shard * ctx.snapshot["shard_count"]
            effect = "ON CLUSTER schema steps cannot record receipts everywhere"
        else:
            group, declared = ctx.shard(host), per_shard
            effect = "strict-quorum writes to this shard fail until it returns"
        # Fewer active replicas than the topology declares: a replica is down
        # (or never created the table). A stale extra registration is not.
        if int(active) < declared and (group, table, "inactive") not in reported:
            reported.add((group, table, "inactive"))
            out.add(
                "replica_inactive",
                CRITICAL,
                f"{group} {table}",
                f"{active} of {declared} declared replica(s) active in Keeper ({total} "
                f"registered); {effect}",
            )
        if int(total) > declared and (group, table, "extra") not in reported:
            reported.add((group, table, "extra"))
            out.add(
                "replica_inactive",
                WARNING,
                f"{group} {table}",
                f"Keeper registers {total} replicas, the topology declares {declared}: "
                "a removed replica's metadata keeps the replication log from being "
                "trimmed",
            )
        if int(readonly) or int(expired):
            out.add(
                "replica_readonly",
                CRITICAL,
                where,
                "replica is read-only"
                + (" (Keeper session expired)" if int(expired) else ""),
            )
        for condition, value, warn, critical, unit in (
            (
                "replication_queue",
                int(queue),
                thresholds.replication_queue_warn,
                thresholds.replication_queue_critical,
                "queue entries",
            ),
            (
                "replication_queue_age",
                int(age),
                thresholds.queue_age_warn_s,
                thresholds.queue_age_critical_s,
                "s since the oldest queue entry",
            ),
            (
                "replica_delay",
                int(delay),
                thresholds.replica_delay_warn_s,
                thresholds.replica_delay_critical_s,
                "s absolute_delay",
            ),
        ):
            severity = _level(value, warn, critical) if value > 0 else None
            if severity:
                bound = critical if severity == CRITICAL else warn
                out.add(
                    condition, severity, where, f"{value} {unit} (threshold {bound})"
                )
        if int(lost) > thresholds.lost_parts_allowed:
            out.add(
                "lost_parts",
                CRITICAL,
                where,
                f"lost_part_count={lost} (cumulative since creation; allowed "
                f"{thresholds.lost_parts_allowed}): data parts were lost on every replica",
            )


def _evaluate_parts(ctx):
    out, thresholds = ctx.out, ctx.thresholds
    out.check("parts_per_partition")
    rows = ctx.rows("parts", "parts_per_partition")
    settings = ctx.rows("merge_tree_settings", "parts_per_partition")
    limits: dict[str, dict[str, int]] = {}
    for host, name, value in settings or []:
        limits.setdefault(host, {})[name] = int(value)
    tables = []
    for host, table, parts, max_parts, rows_, bytes_ in rows or []:
        shard, replica = ctx.slots.get(host, (None, None))
        tables.append(
            {
                "host": host,
                "shard": shard,
                "replica": replica,
                "table": table,
                "rows": int(rows_),
                "bytes": int(bytes_),
                "active_parts": int(parts),
                "max_parts_per_partition": int(max_parts),
            }
        )
        delay_at = limits.get(host, {}).get("parts_to_delay_insert")
        if settings is not None and not delay_at:
            out.add(
                "parts_per_partition",
                CRITICAL,
                ctx.label(host),
                "parts_to_delay_insert was not reported; the part limit cannot be checked",
            )
            continue
        if not delay_at:
            continue
        severity = _level(
            int(max_parts) / delay_at,
            thresholds.parts_warn_ratio,
            thresholds.parts_critical_ratio,
        )
        if severity:
            out.add(
                "parts_per_partition",
                severity,
                f"{ctx.label(host)} {table}",
                f"{max_parts} active parts in one partition; parts_to_delay_insert="
                f"{delay_at}, parts_to_throw_insert="
                f"{limits[host].get('parts_to_throw_insert', '?')}",
            )
    return tables


def _evaluate_inserts(ctx):
    out = ctx.out
    out.check("inserts_delayed")
    for host, value in ctx.rows("metrics", "inserts_delayed") or []:
        if int(value) > 0:
            out.add(
                "inserts_delayed",
                WARNING,
                ctx.label(host),
                f"{value} INSERT(s) currently delayed (too many parts)",
            )
    after = ctx.rows("events", "inserts_delayed")
    if after is None or "events_before" not in ctx.snapshot:
        return  # not sampled: cumulative counters are not judged
    before = ctx.rows("events_before", "inserts_delayed")
    if before is None:
        return
    start = {(h, e): int(v) for h, e, v in before}
    seconds = ctx.snapshot.get("sampled_seconds", 0)
    for host, event, value in after:
        delta = int(value) - start.get((host, event), 0)
        if delta <= 0:
            continue  # unchanged, or the counter reset with a restart
        out.add(
            "inserts_delayed",
            CRITICAL if event == "RejectedInserts" else WARNING,
            ctx.label(host),
            f"{delta} {event} in the last {seconds:g} s",
        )


def _evaluate_distribution(ctx):
    out, thresholds = ctx.out, ctx.thresholds
    out.check("distribution_queue")
    for host, table, files, broken, blocked, errors in (
        ctx.rows("distribution", "distribution_queue") or []
    ):
        where = f"{ctx.label(host)} {table}"
        if int(broken):
            out.add(
                "distribution_queue",
                CRITICAL,
                where,
                f"{broken} broken Distributed file(s) were never delivered",
            )
        if int(files) and int(blocked):
            out.add(
                "distribution_queue",
                CRITICAL,
                where,
                f"{files} pending Distributed file(s) and sending is blocked",
            )
            continue
        severity = (
            _level(
                int(files),
                thresholds.distribution_files_warn,
                thresholds.distribution_files_critical,
            )
            if int(files)
            else None
        )
        if severity:
            out.add(
                "distribution_queue",
                severity,
                where,
                f"{files} pending Distributed background file(s), {errors} send "
                "error(s); foreground inserts should leave none",
            )


def _evaluate_ddl(ctx):
    out, thresholds = ctx.out, ctx.thresholds
    out.check("ddl_queue")
    by_entry: dict[str, dict[str, Any]] = {}
    for entry, host, status, age in ctx.rows("ddl", "ddl_queue") or []:
        item = by_entry.setdefault(entry, {"hosts": [], "age": 0})
        item["hosts"].append(f"{host}:{status}")
        item["age"] = max(item["age"], int(age))
    for entry, item in sorted(by_entry.items()):
        severity = _level(
            item["age"], thresholds.ddl_age_warn_s, thresholds.ddl_age_critical_s
        )
        if severity:
            out.add(
                "ddl_queue",
                severity,
                f"ON CLUSTER task {entry}",
                f"unfinished after {item['age']} s on {', '.join(sorted(item['hosts']))}",
            )


def _evaluate_disks(ctx):
    out, thresholds = ctx.out, ctx.thresholds
    out.check("disk_free")
    for host, name, free, total in ctx.rows("disks", "disk_free") or []:
        if not int(total):
            continue
        percent = 100.0 * int(free) / int(total)
        severity = _level(
            percent,
            thresholds.disk_free_warn_pct,
            thresholds.disk_free_critical_pct,
            above=False,
        )
        if severity:
            out.add(
                "disk_free",
                severity,
                f"{ctx.label(host)} disk {name}",
                f"{percent:.1f}% free ({int(free)} of {int(total)} bytes)",
            )


def shard_skew(per_shard: Mapping[int, int], shards: int):
    """(skew %, heaviest shard, mean) where skew = max/mean - 1 over ALL shards."""
    counts = [int(per_shard.get(shard, 0)) for shard in range(1, shards + 1)]
    total = sum(counts)
    if not total:
        return 0.0, None, 0.0
    mean = total / shards
    heaviest = max(range(shards), key=lambda i: (counts[i], -i)) + 1
    return 100.0 * (counts[heaviest - 1] / mean - 1.0), heaviest, mean


def _evaluate_skew(ctx, tables):
    out, thresholds = ctx.out, ctx.thresholds
    out.check("shard_skew")
    routing = ctx.rows("routing", "shard_skew")
    if routing is None or ctx.snapshot.get("parts") is None:
        return []
    shards = ctx.snapshot["shard_count"]
    per_table: dict[str, dict[int, int]] = {}
    for item in tables:
        if item["shard"] is None:
            continue
        per_shard = per_table.setdefault(item["table"], {})
        # Replicas of one shard should match; a lagging one must not hide rows.
        per_shard[item["shard"]] = max(per_shard.get(item["shard"], 0), item["rows"])
    answering = {node["shard"] for node in ctx.nodes if node["reachable"]}
    results = []
    for name, engine_full in routing:
        expression = routing_key(engine_full)
        counts = per_table.get(f"{name}_local", {})
        total = sum(counts.values())
        skew, heaviest, _ = shard_skew(counts, shards)
        kind = key_class(expression)
        result = {
            "table": name,
            "routing_key": expression,
            "key_class": kind,
            "rows_per_shard": {str(s): counts.get(s, 0) for s in range(1, shards + 1)},
            "total_rows": total,
            "skew_pct": round(skew, 2),
            "heaviest_shard": heaviest,
            "evaluated": False,
            "note": "",
        }
        results.append(result)
        if not set(range(1, shards + 1)) <= answering:
            result["note"] = "not evaluated: a shard did not answer"
        elif kind == "tenant":
            result["note"] = "tenant-keyed: shard sizes follow tenant sizes by design"
        elif kind != "identity":
            result["note"] = "the routing key names no column: not judged"
        elif total < thresholds.skew_min_rows:
            result["note"] = f"below skew_min_rows ({thresholds.skew_min_rows})"
        else:
            result["evaluated"] = True
            severity = _level(
                skew, thresholds.skew_warn_pct, thresholds.skew_critical_pct
            )
            if severity:
                out.add(
                    "shard_skew",
                    severity,
                    f"table {name}",
                    f"shard {heaviest} holds {skew:.1f}% more rows than the mean "
                    f"(key {expression}); run --diagnose-skew {name}",
                )
    return results


def _evaluate_schema(snapshot, out):
    schema = snapshot.get("schema")
    if schema is None:
        return  # not requested: stays not_checked
    out.check("schema_drift")
    if schema.get("verify_error"):
        out.add(
            "schema_drift",
            CRITICAL,
            f"database {snapshot['database']}",
            f"live objects differ from the packaged plan: {schema['verify_error']}",
        )
    if schema.get("ledger_error"):
        out.add(
            "schema_drift",
            CRITICAL,
            f"ledger {_LEDGER}",
            f"receipt ledger unreadable: {schema['ledger_error']}",
        )
        return
    receipts: dict[str, set[str]] = {}
    for identity, step, digest in schema.get("ledger") or []:
        if identity != schema["identity"]:
            out.add(
                "schema_drift",
                CRITICAL,
                f"ledger {_LEDGER}",
                "a receipt was written for a different topology identity",
            )
            continue
        receipts.setdefault(step, set()).add(digest)
    pending = []
    for key, checksum in schema["steps"].items():
        digests = receipts.get(key)
        if not digests:
            pending.append(key)
        elif digests != {checksum}:
            out.add(
                "schema_drift",
                CRITICAL,
                f"step {key}",
                "receipt checksum differs from the packaged step",
            )
    if pending:
        out.add(
            "schema_drift",
            WARNING,
            f"database {snapshot['database']}",
            f"{len(pending)} packaged step(s) have no receipt (first: {pending[0]}); "
            "run ch25_cluster_schema --apply in a maintenance window",
        )


def check_health(
    client,
    topology,
    *,
    thresholds=None,
    steps=None,
    sample_seconds=0.0,
    sleep=time.sleep,
) -> Report:
    """Collect and evaluate in one call (the command and the acceptance use this)."""
    snapshot = collect(
        client, topology, steps=steps, sample_seconds=sample_seconds, sleep=sleep
    )
    return evaluate(snapshot, thresholds)


# ---------------------------------------------------------------------------
# Human output
# ---------------------------------------------------------------------------


def render_text(report: Report) -> list[str]:
    counts = {
        s: sum(1 for f in report.findings if f.severity == s)
        for s in (CRITICAL, WARNING)
    }
    lines = [
        f"cluster {report.cluster}, database {report.database}: {report.status.upper()} "
        f"({counts[CRITICAL]} critical, {counts[WARNING]} warning)"
    ]
    reachable = sum(1 for n in report.nodes if n["reachable"])
    lines.append(f"nodes: {reachable}/{len(report.nodes)} answering")
    for node in report.nodes:
        state = (
            f"{node['version']} tz={node['timezone']} up={node['uptime_s']}s"
            if node["reachable"]
            else "UNREACHABLE"
        )
        lines.append(
            f"  shard {node['shard']} replica {node['replica']} {node['host']}: {state}"
        )
    lines.append("conditions:")
    for name, severity in report.conditions.items():
        lines.append(f"  {severity:<11} {name}")
    if report.tables:
        lines.append(
            "tables (per replica): rows bytes active_parts max_parts_per_partition"
        )
        for item in report.tables:
            lines.append(
                f"  s{item['shard']}r{item['replica']} {item['table']}: {item['rows']} "
                f"{item['bytes']} {item['active_parts']} {item['max_parts_per_partition']}"
            )
    if report.skew:
        lines.append("shard skew (max/mean - 1):")
        for item in report.skew:
            shares = " ".join(f"{s}:{n}" for s, n in item["rows_per_shard"].items())
            lines.append(
                f"  {item['table']}: {item['skew_pct']}% [{shares}] {item['key_class']}"
                + (f" ({item['note']})" if item["note"] else "")
            )
    if report.findings:
        lines.append("findings:")
        for finding in report.findings:
            lines.append(
                f"  {finding.severity.upper():<8} {finding.condition}: {finding.subject}: {finding.detail}"
            )
    return lines


# ---------------------------------------------------------------------------
# Skew diagnosis (K2): which routing-key values cause skew; never reshards
# ---------------------------------------------------------------------------


@dataclass
class SkewDiagnosis:
    table: str
    routing_key: str
    key_columns: list[str]
    key_class: str
    window_hours: int | None
    rows_per_shard: dict[int, int]
    skew_pct: float
    heaviest_shard: int | None
    top_keys: list[dict]
    tenant_spread: list[dict]
    split_keys: int
    verdict: str
    explanation: list[str]

    def as_dict(self) -> dict:
        data = asdict(self)
        data["rows_per_shard"] = {str(k): v for k, v in self.rows_per_shard.items()}
        return data


def _spec_time_column(table):
    from .cluster_migrate import TABLE_SPECS

    return TABLE_SPECS.get(table, (None, None))[1]


def diagnose_skew(
    client, topology, table, *, window_hours=24, top=10, thresholds=None
) -> SkewDiagnosis:
    """Per-shard rows, the heaviest routing-key values and the cause of skew.

    Reads the logical (Distributed) table, bounded to the last ``window_hours``
    when the table has a reviewed time column (``0`` = whole table). Grouping by
    the full routing key also counts keys present on more than one shard.
    This is forbidden only for directly routed tables: local-MV aggregate
    targets inherit source placement and intentionally merge split states.
    """
    from .cluster_migrate import mv_layout
    from .cluster_schema import native_plan

    mv_targets, _ = mv_layout(native_plan(topology))
    database = _identifier(topology.database, "database")
    table = _identifier(table, "table")
    if not 1 <= int(top) <= 1000 or int(window_hours) < 0:
        raise HealthError("top must be 1..1000 and window_hours >= 0")
    thresholds = thresholds or Thresholds()
    reader = ReadOnlyHealthClient(client)

    def query(sql, parameters=None):
        return reader.query(sql, parameters, DIAGNOSIS_SETTINGS).result_rows

    found = reader.query(
        "SELECT engine_full FROM system.tables WHERE database = %(db)s AND name = %(t)s "
        "AND engine = 'Distributed'",
        {"db": database, "t": table},
    ).result_rows
    if not found:
        raise HealthError(f"{table}: no Distributed table in {database}")
    expression = routing_key(found[0][0])
    columns = {
        row[0]
        for row in reader.query(
            "SELECT name FROM system.columns WHERE database = %(db)s AND table = %(t)s",
            {"db": database, "t": table},
        ).result_rows
    }
    keys = key_columns(expression, columns)
    if not keys:
        raise HealthError(f"{table}: routing key {expression!r} names no column")
    time_column = _spec_time_column(table)
    where: str
    parameters: dict[str, object]
    where, parameters = "", {}
    hours = None
    if time_column and int(window_hours) > 0 and time_column in columns:
        hours = int(window_hours)
        where = f" WHERE `{time_column}` >= now() - toIntervalHour({hours})"
    source = f"{database}.`{table}`{where}"
    group = ", ".join(f"`{k}`" for k in keys)
    rows_per_shard = {
        int(s): int(n)
        for s, n in query(
            f"SELECT _shard_num, count() FROM {source} GROUP BY _shard_num ORDER BY 1",
            parameters,
        )
    }
    top_rows = query(
        f"SELECT {', '.join(f'toString(`{k}`)' for k in keys)}, count() AS n, "
        f"min(_shard_num), uniqExact(_shard_num) FROM {source} GROUP BY {group} "
        f"ORDER BY n DESC LIMIT {int(top)}",
        parameters,
    )
    top_keys = [
        {
            "key": dict(zip(keys, (str(v) for v in row[: len(keys)]), strict=True)),
            "rows": int(row[len(keys)]),
            "shard": int(row[len(keys) + 1]),
            "shards": int(row[len(keys) + 2]),
        }
        for row in top_rows
    ]
    ((split,),) = query(
        f"SELECT count() FROM (SELECT 1 FROM {source} GROUP BY {group} "
        "HAVING uniqExact(_shard_num) > 1)",
        parameters,
    )
    tenant = next((k for k in keys if k in TENANT_COLUMNS), None)
    tenant_spread = []
    if tenant and len(keys) > 1:
        leaders = [
            row[0]
            for row in query(
                f"SELECT `{tenant}` FROM {source} GROUP BY `{tenant}` "
                f"ORDER BY count() DESC LIMIT {int(top)}",
                parameters,
            )
        ]
        if leaders:
            clause = (" AND " if where else " WHERE ") + f"`{tenant}` IN %(leaders)s"
            spread: dict[str, dict[int, int]] = {}
            for value, shard, n in query(
                f"SELECT toString(`{tenant}`), _shard_num, count() FROM {source}{clause} "
                f"GROUP BY `{tenant}`, _shard_num",
                {**parameters, "leaders": tuple(leaders)},
            ):
                spread.setdefault(str(value), {})[int(shard)] = int(n)
            tenant_spread = [
                {"key": {tenant: value}, "rows_per_shard": dict(sorted(per.items()))}
                for value, per in sorted(
                    spread.items(), key=lambda kv: -sum(kv[1].values())
                )
            ]
    return explain_skew(
        table=table,
        expression=expression,
        keys=keys,
        window_hours=hours,
        shards=int(topology.shards),
        rows_per_shard=rows_per_shard,
        top_keys=top_keys,
        tenant_spread=tenant_spread,
        split_keys=int(split),
        thresholds=thresholds,
        local_mv=table in mv_targets,
    )


def explain_skew(
    *,
    table,
    expression,
    keys,
    window_hours,
    shards,
    rows_per_shard,
    top_keys,
    tenant_spread,
    split_keys,
    thresholds,
    local_mv=False,
) -> SkewDiagnosis:
    """Pure: attribute the heaviest shard's excess over the mean to key values."""
    skew, heaviest, mean = shard_skew(rows_per_shard, shards)
    kind = "local_mv" if local_mv else key_class(expression)
    total = sum(rows_per_shard.values())

    def diagnosis(verdict: str) -> SkewDiagnosis:
        return SkewDiagnosis(
            table=table,
            routing_key=expression,
            key_columns=list(keys),
            key_class=kind,
            window_hours=window_hours,
            rows_per_shard=dict(rows_per_shard),
            skew_pct=round(skew, 2),
            heaviest_shard=heaviest,
            top_keys=list(top_keys),
            tenant_spread=list(tenant_spread),
            split_keys=int(split_keys),
            verdict=verdict,
            explanation=explanation,
        )

    explanation = [
        f"{table}: routing key {expression} ({kind}-keyed); "
        + (f"last {window_hours} h" if window_hours else "whole table")
        + f"; {total} row(s); per shard "
        + ", ".join(f"{s}:{rows_per_shard.get(s, 0)}" for s in range(1, shards + 1))
        + f"; skew {skew:.1f}% (max/mean - 1)"
    ]
    if local_mv:
        explanation.append(
            "Local materialized views write aggregate states on their source shard, not via "
            "the target's Distributed routing key. Split keys are expected; merge aggregate "
            "states across shards when reading. Counts here are stored states, not events."
        )
        if not total:
            return diagnosis("empty")
        if skew < thresholds.skew_warn_pct:
            return diagnosis("balanced")
        explanation.append(
            "State placement is skewed. Inspect the source tables' placement and per-shard "
            "aggregation/merge progress; tenant-key routing does not describe this write path."
        )
        return diagnosis("local_mv_skew")
    if split_keys:
        explanation.append(
            f"ROUTING VIOLATION: {split_keys} routing-key value(s) have rows on more than one "
            "shard. Rows were written to *_local tables directly or under another key; the "
            "immutable routing contract (and FINAL/RMT correctness) is broken for them."
        )
        return diagnosis("routing_violation")
    if not total:
        explanation.append("no rows in the window: nothing to diagnose")
        verdict = "empty"
    elif skew < thresholds.skew_warn_pct:
        explanation.append(
            f"balanced: below skew_warn_pct ({thresholds.skew_warn_pct}%)"
        )
        verdict = "balanced"
    else:
        excess = rows_per_shard.get(heaviest, 0) - mean
        on_heaviest = [k for k in top_keys if k["shard"] == heaviest]
        covered, culprits = 0, []
        for item in on_heaviest:
            if covered >= excess:
                break
            covered += item["rows"]
            culprits.append(item)
        largest = on_heaviest[0]["rows"] if on_heaviest else 0
        explanation.append(
            f"shard {heaviest} holds {excess:.0f} row(s) above the mean of {mean:.0f}"
        )
        for item in culprits:
            share = 100.0 * item["rows"] / total
            label = ", ".join(f"{k}={v}" for k, v in item["key"].items())
            explanation.append(
                f"  {label}: {item['rows']} row(s), {share:.1f}% of the table, all on shard {item['shard']}"
            )
        if kind == "tenant":
            verdict = "tenant_concentration"
            explanation.append(
                "cause: the table is routed by tenant only; every row of one tenant lands on "
                "one shard by design. Adding shards does not split a tenant."
            )
        elif largest >= 0.5 * excess:
            verdict = "hot_key"
            explanation.append(
                "cause: hot routing key(s). One key value always lands on one shard (it keeps "
                "a trace/identity together for FINAL and replacement); adding shards does not "
                "split it. Reduce the key's volume at the source (sampling, span limits) or "
                "accept the skew."
            )
        else:
            verdict = "diffuse"
            explanation.append(
                "cause: diffuse. No single key value explains the excess; with a high-"
                "cardinality hash key this is unexpected. Check for per-shard inserts into "
                "*_local tables and for a topology that changed under an existing database."
            )
        for spread in tenant_spread[:3]:
            label = ", ".join(f"{k}={v}" for k, v in spread["key"].items())
            per = ", ".join(f"{s}:{n}" for s, n in spread["rows_per_shard"].items())
            explanation.append(f"  tenant {label} per shard: {per}")
    return diagnosis(verdict)


def resharding_procedure(table: str | None = None) -> list[str]:
    """Operator steps; nothing here (or in any command) reshards automatically."""
    lines = [
        "Resharding procedure (manual; nothing is resharded automatically):",
        "  Rule: the routing key and shard count of an installed cluster database are",
        "  immutable. Never edit SHARD_KEYS or CH_CLUSTER_SHARDS for an existing database;",
        "  apply_plan refuses a topology identity change and live verify refuses a",
        "  changed routing expression.",
        "  0. A hot routing key lands on one shard under ANY shard count: more shards do",
        "     not split it. A different key is a schema change: a new packaged file with",
        "     its own '-- cluster-shard-key:' declaration, migrated into a NEW database.",
        "  1. Provision the new topology in a NEW database (bundled Kubernetes: a new",
        "     release) with CH_CLUSTER_SHARDS/REPLICAS/... set, then in a maintenance",
        "     window: python manage.py ch25_cluster_schema --apply",
        "  2. From the NEW release (its settings are the target):",
        "     python manage.py ch25_cluster_migrate --source-host OLD --source-database OLD_DB --plan",
        "     (a cluster source is read through its Distributed tables, all shards,",
        "     skip_unavailable_shards=0, readonly=2)",
        "  3. From the OLD release, confirm the source is quiet: ch25_cluster_health",
        "     (replication_queue / replica_delay ok). Pause every writer and record the",
        "     watermark; writers stay paused until step 5 (this is not an online move).",
        "  4. ch25_cluster_migrate ... --backfill --checkpoint FILE, then --reconcile,",
        "     then unfiltered --cutover-check --checkpoint FILE --watermark ISO --client-inventory FILE (and --target-catalog-database for active catalog roles).",
        "  5. Switch every ClickHouse client to the new database in one change; resume",
        "     writers; keep the old database. ch25_cluster_migrate ... --rollback-plan",
        "     prints the exact way back.",
        "  6. Run ch25_cluster_health on the new database"
        + (f" and --diagnose-skew {table}" if table else "")
        + "; confirm shard_skew is ok.",
    ]
    return lines
