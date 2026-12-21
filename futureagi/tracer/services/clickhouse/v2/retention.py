"""Delete ClickHouse trace data past each organization's retention window.

Run only by ``manage.py ch_trace_retention`` (a dry run unless ``--apply``).
A partition is dropped when every project in it has expired; otherwise one
delete mutation, scoped to that partition, removes the expired projects' rows.
Anything that cannot be resolved strictly is kept. The grace counts from the
data's age, not from a plan change: after a downgrade, data older than the new
window plus the grace goes on the next ``--apply``.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from django.conf import settings

from tfc.ee_loader import has_ee

logger = structlog.get_logger(__name__)

Mode = Literal["policy", "fixed", "off"]
Resolver = Callable[[str], "int | None"]
ProjectOrgs = Callable[[Iterable[str]], Mapping[str, str]]
PgRetirer = Callable[["PartitionAction"], int]

UNLIMITED = -1
# Org column of a fixed-window action, which applies to every org.
ALL_ORGS = "*"
# Free space a classic mutation may need on every replica (projections included).
DISK_HEADROOM = 3
# Expired project ids are inlined into the SQL; the server default is 256 KiB.
QUERY_SETTINGS = {"max_query_size": 64 * 1024**2}
PARTITION_ID = re.compile(r"^\d{6}(\d{2})?$")
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
_PG_TRACE_TABLES = frozenset({"spans", "traces"})
_PG_DELETE_BATCH_SIZE = 2000
_PG_PROJECT_CHUNK = 1000


@dataclass(frozen=True)
class RetentionTable:
    name: str
    time_column: str
    monthly: bool
    # Operational tables keep their own window, whatever the plan says.
    fixed_days: int | None = None


# Table and column names only ever come from here.
TABLES: tuple[RetentionTable, ...] = (
    RetentionTable("spans", "start_time", monthly=False),
    RetentionTable("traces", "created_at", monthly=True),
    RetentionTable("spans_per_session", "hour_first_seen", monthly=True),
    RetentionTable("spans_hourly_rollup", "hour", monthly=True),
    RetentionTable("trace_count_rollup", "hour", monthly=True),
    RetentionTable("span_user_rollup", "hour_first_seen", monthly=True),
    RetentionTable("dashboard_attr_rollup", "hour", monthly=True),
    RetentionTable("spans_v2_dead_letter", "attempted_at", monthly=True, fixed_days=30),
)
TABLES_BY_NAME: dict[str, RetentionTable] = {table.name: table for table in TABLES}


class RetentionRefused(RuntimeError):
    """A guard refused to start or finish a partition action."""


class RetentionUnresolved(LookupError):
    """The org's window cannot be read strictly; its data is kept."""


@dataclass(frozen=True)
class PartitionAction:
    table: RetentionTable
    partition_id: str
    kind: Literal["drop", "delete"]
    bytes_on_disk: int
    org_count: int
    # Projects seen in the partition at plan time; a drop re-checks them.
    projects: frozenset[str] = frozenset()
    predicate: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)
    # (org, window days, UTC cutoff) of every org whose data the action removes.
    windows: tuple[tuple[str, int, str], ...] = ()

    def describe(self) -> dict[str, Any]:
        return {
            "table": self.table.name,
            "partition": self.partition_id,
            "action": self.kind,
            "orgs": self.org_count,
            "bytes": self.bytes_on_disk,
            "rewrite_bytes": self.bytes_on_disk if self.kind == "delete" else 0,
        }


@dataclass
class PlanStats:
    unconfigured_orgs: set[str] = field(default_factory=set)
    unresolved_orgs: set[str] = field(default_factory=set)
    unknown_projects: set[str] = field(default_factory=set)

    def counts(self) -> dict[str, int]:
        return {
            "unconfigured_orgs": len(self.unconfigured_orgs),
            "unresolved_orgs": len(self.unresolved_orgs),
            "unknown_projects": len(self.unknown_projects),
        }


def enforcement_mode() -> Mode:
    """``policy`` only on Cloud, where the plan read below is the real window."""
    from django.apps import apps

    if has_ee("ee.cloud.tasks.retention") and apps.is_installed(
        "ee.cloud.control_plane"
    ):
        return "policy"
    return "fixed" if settings.TRACE_RETENTION_DAYS > 0 else "off"


def subscription_plan(org_id: str) -> str | None:
    """The org's subscription plan from the primary, or None without one."""
    from ee.usage.models.usage import OrganizationSubscription

    return (
        OrganizationSubscription.objects.using("default")
        .filter(organization_id=org_id, deleted=False)
        .values_list("plan", flat=True)
        .first()
    )


def policy_window(org_id: str) -> int | None:
    """The longest of the org's entitlement, plan and active-contract windows.

    Uncached. None when the entitlement is not strictly configured; raises
    ``RetentionUnresolved`` without a subscription or a known plan, and lets
    lookup errors through, so the org is kept.
    """
    from ee.usage.models.retention_policy import RetentionDataTypeChoices
    from ee.usage.services.entitlements import Entitlements
    from ee.usage.services.retention_policy import (
        PLAN_TO_RETENTION_TIER,
        _resolve_active_contract_retention_days,
        _resolve_plan_config_for_org_id,
    )

    plan = subscription_plan(org_id)
    if not plan:
        raise RetentionUnresolved("no subscription")
    if PLAN_TO_RETENTION_TIER.get(plan) is None:
        raise RetentionUnresolved("unknown plan")
    days = Entitlements.get_limit(org_id, "retention_traces_days", use_cache=False)
    if type(days) is not int or days == 0 or days < UNLIMITED:
        return None
    if days == UNLIMITED:
        return days
    plan_config = _resolve_plan_config_for_org_id(org_id, strict=True)
    if plan_config is None:
        raise RetentionUnresolved("unknown plan")
    windows = [days, plan_config.included_days]
    contract = _resolve_active_contract_retention_days(
        org_id, RetentionDataTypeChoices.TRACES, strict=True
    )
    if type(contract) is int:
        windows.append(contract)
    return max(windows)


def project_organizations(project_ids: Iterable[str]) -> dict[str, str]:
    """Project id -> org id, including soft-deleted and simulation projects."""
    from tracer.models.project import Project

    rows = Project.with_simulation.filter(id__in=list(project_ids)).values_list(
        "id", "organization_id"
    )
    return {str(project): str(org) for project, org in rows if org is not None}


def partition_bounds(
    table: RetentionTable, partition_id: str
) -> tuple[datetime, datetime]:
    """[start, end) of a day or month partition, from its validated id."""
    if not isinstance(partition_id, str) or not PARTITION_ID.fullmatch(partition_id):
        raise ValueError(f"invalid partition id {partition_id!r}")
    if table.monthly != (len(partition_id) == 6):
        raise ValueError(f"partition id {partition_id!r} does not fit {table.name}")
    year, month = int(partition_id[:4]), int(partition_id[4:6])
    if table.monthly:
        start = datetime(year, month, 1, tzinfo=UTC)
        end = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=UTC)
    else:
        start = datetime(year, month, int(partition_id[6:]), tzinfo=UTC)
        end = start + timedelta(days=1)
    return start, end


def _ch_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime(_TIME_FORMAT)


def _system(table: str, cluster: str) -> str:
    # The cluster name is always bound as a parameter, never formatted in.
    if cluster:
        return f"clusterAllReplicas(%(cluster)s, system.{table})"
    return f"system.{table}"


class Planner:
    def __init__(
        self,
        client: Any,
        *,
        mode: Mode,
        now: datetime,
        grace_days: int,
        fixed_days: int,
        resolver: Resolver,
        project_orgs: ProjectOrgs,
        org: str | None = None,
    ) -> None:
        self.client = client
        self.mode = mode
        self.now = now
        self.grace_days = grace_days
        self.fixed_days = fixed_days
        self.resolver = resolver
        self.project_orgs = project_orgs
        self.org = org
        self.stats = PlanStats()
        self._windows: dict[str, int | None] = {}

    def partitions(self, table: RetentionTable) -> list[tuple[str, int]]:
        rows = self.client.execute(
            "SELECT partition_id, sum(bytes_on_disk) FROM system.parts "
            "WHERE database = currentDatabase() AND table = %(table)s AND active "
            "GROUP BY partition_id ORDER BY partition_id",
            {"table": table.name},
        )
        return [(str(pid), int(size)) for pid, size in rows]

    def plan(
        self, table: RetentionTable, *, partition: str | None = None
    ) -> list[PartitionAction]:
        if self.mode == "off":
            return []
        actions = []
        for partition_id, size in self.partitions(table):
            if partition is not None and partition_id != partition:
                continue
            try:
                start, end = partition_bounds(table, partition_id)
            except ValueError:
                logger.warning(
                    "ch_trace_retention_partition_skipped",
                    table=table.name,
                    partition=partition_id,
                )
                continue
            action = self._plan_partition(table, partition_id, size, start, end)
            if action is not None:
                actions.append(action)
        return actions

    def _plan_partition(
        self,
        table: RetentionTable,
        partition_id: str,
        size: int,
        start: datetime,
        end: datetime,
    ) -> PartitionAction | None:
        if table.fixed_days is not None or self.mode == "fixed":
            # A fixed window drops whole partitions, so it cannot keep to one org.
            days = table.fixed_days or self.fixed_days
            if days < 1 or self.org is not None:
                return None
            fixed_window = days
            if table.fixed_days is None:
                days += self.grace_days
            cutoff = self.now - timedelta(days=days)
            if end > cutoff:
                return None
            return PartitionAction(
                table,
                partition_id,
                "drop",
                size,
                org_count=0,
                windows=((ALL_ORGS, fixed_window, _ch_time(cutoff)),),
            )
        # Policy mode: nothing can have expired before the shortest window.
        if start >= self.now - timedelta(days=1 + self.grace_days):
            return None
        projects = self._projects(table, partition_id)
        if not projects:
            return None
        orgs = self.project_orgs([p for p in projects if p is not None])
        keep = False
        expired: dict[int, list[str]] = {}
        expired_orgs: dict[str, int] = {}
        for project in projects:
            org = orgs.get(project) if project is not None else None
            if project is None or org is None:
                self.stats.unknown_projects.add(str(project))
                keep = True
                continue
            if self.org is not None and org != self.org:
                keep = True
                continue
            window = self._window(org)
            if window is None or window == UNLIMITED:
                keep = True
                continue
            cutoff = self.now - timedelta(days=window + self.grace_days)
            if cutoff <= start:
                keep = True
                continue
            if cutoff < end:
                keep = True
            expired.setdefault(window, []).append(project)
            expired_orgs[org] = window
        if not expired:
            return None
        windows = tuple(
            (
                org,
                window,
                _ch_time(self.now - timedelta(days=window + self.grace_days)),
            )
            for org, window in sorted(expired_orgs.items())
        )
        if not keep:
            return PartitionAction(
                table,
                partition_id,
                "drop",
                size,
                org_count=len(expired_orgs),
                projects=frozenset(p for p in projects if p is not None),
                windows=windows,
            )
        clauses = []
        params: dict[str, Any] = {}
        for index, window in enumerate(sorted(expired)):
            cutoff = self.now - timedelta(days=window + self.grace_days)
            clauses.append(
                f"(project_id IN %(p{index})s AND "
                f"{table.time_column} < toDateTime64(%(c{index})s, 6, 'UTC'))"
            )
            params[f"p{index}"] = tuple(sorted(expired[window]))
            params[f"c{index}"] = _ch_time(cutoff)
        predicate = " OR ".join(clauses)
        matched = self.client.execute(
            f"SELECT count() FROM {table.name} "
            f"WHERE _partition_id = %(pid)s AND ({predicate})",
            {**params, "pid": partition_id},
            settings=QUERY_SETTINGS,
        )
        if not matched or not int(matched[0][0]):
            return None
        return PartitionAction(
            table,
            partition_id,
            "delete",
            size,
            org_count=len(expired_orgs),
            predicate=predicate,
            params=params,
            windows=windows,
        )

    def _projects(self, table: RetentionTable, partition_id: str) -> list[str | None]:
        rows = self.client.execute(
            f"SELECT DISTINCT project_id FROM {table.name} "
            "WHERE _partition_id = %(pid)s",
            {"pid": partition_id},
        )
        return sorted(
            (None if row[0] is None else str(row[0]) for row in rows),
            key=lambda value: value or "",
        )

    def still_due(self, action: PartitionAction) -> bool:
        """Re-read each org's window, uncached; False if any changed or fails."""
        for org, window, _ in action.windows:
            if org == ALL_ORGS:
                continue
            try:
                current = self.resolver(org)
            except Exception:  # noqa: BLE001 - an unresolved org is kept
                return False
            if current != window:
                return False
        return True

    def _window(self, org_id: str) -> int | None:
        if org_id in self._windows:
            return self._windows[org_id]
        window: int | None
        try:
            window = self.resolver(org_id)
        except Exception as exc:  # noqa: BLE001 - an unresolved org is kept
            logger.warning(
                "ch_trace_retention_resolve_failed", error=type(exc).__name__
            )
            self.stats.unresolved_orgs.add(org_id)
            window = None
        else:
            if window is None:
                self.stats.unconfigured_orgs.add(org_id)
        self._windows[org_id] = window
        return window


def _scalar(client: Any, query: str, params: Mapping[str, Any]) -> Any:
    rows = client.execute(query, dict(params))
    return rows[0][0] if rows else None


def execute(
    client: Any,
    action: PartitionAction,
    *,
    cluster: str = "",
    poll_seconds: float = 10.0,
    timeout_seconds: float = 6 * 3600,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Run one action after the cluster-wide mutation and disk guards."""
    table = action.table
    if TABLES_BY_NAME.get(table.name) != table:
        raise RetentionRefused(f"{table.name} is not a retention table")
    partition_bounds(table, action.partition_id)
    database = _scalar(client, "SELECT currentDatabase()", {})
    scope = {"cluster": cluster, "db": database, "table": table.name}
    pending_sql = (
        f"SELECT count(), countIf(latest_fail_reason != '') "
        f"FROM {_system('mutations', cluster)} "
        "WHERE database = %(db)s AND table = %(table)s AND NOT is_done"
    )
    if not cluster:
        engine = _scalar(
            client,
            "SELECT engine FROM system.tables "
            "WHERE database = %(db)s AND name = %(table)s",
            scope,
        )
        # Local system tables would only guard this replica.
        if engine is None or str(engine).startswith(("Replicated", "Shared")):
            raise RetentionRefused(f"{table.name} is replicated; set a cluster")
    pending = client.execute(pending_sql, scope)
    if pending and int(pending[0][0]):
        raise RetentionRefused(f"{table.name} has a pending mutation")
    pid = {"pid": action.partition_id}

    if action.kind == "drop":
        if action.projects:
            now_projects = {
                None if row[0] is None else str(row[0])
                for row in client.execute(
                    f"SELECT DISTINCT project_id FROM {table.name} "
                    "WHERE _partition_id = %(pid)s",
                    pid,
                )
            }
            if not now_projects <= action.projects:
                raise RetentionRefused(
                    f"{table.name} {action.partition_id} gained projects since planning"
                )
        client.execute(
            f"ALTER TABLE {table.name} DROP PARTITION ID %(pid)s",
            pid,
            settings={"max_partition_size_to_drop": 0},
        )
        _log("ch_trace_retention_dropped", action)
        return

    disks = tuple(
        str(row[0])
        for row in client.execute(
            "SELECT DISTINCT disk_name FROM system.parts WHERE database = %(db)s "
            "AND table = %(table)s AND partition_id = %(pid)s AND active",
            {**scope, **pid},
        )
    )
    if not disks:
        raise RetentionRefused(f"{table.name} {action.partition_id} has no parts")
    free = _scalar(
        client,
        f"SELECT min(free_space) FROM {_system('disks', cluster)} "
        "WHERE name IN %(disks)s",
        {**scope, "disks": disks},
    )
    if free is None or int(free) < action.bytes_on_disk * DISK_HEADROOM:
        raise RetentionRefused(f"not enough free disk for {table.name}")
    client.execute(
        f"ALTER TABLE {table.name} DELETE IN PARTITION ID %(pid)s "
        f"WHERE {action.predicate}",
        {**action.params, **pid},
        settings=QUERY_SETTINGS,
    )
    deadline = time.monotonic() + timeout_seconds
    while True:
        sleep(poll_seconds)
        rows = client.execute(pending_sql, scope)
        left, failing = (int(rows[0][0]), int(rows[0][1])) if rows else (0, 0)
        if failing:
            raise RetentionRefused(f"{table.name} mutation is failing")
        if not left:
            break
        if time.monotonic() > deadline:
            raise RetentionRefused(f"{table.name} mutation did not finish in time")
    _log("ch_trace_retention_deleted", action)


def _log(event: str, action: PartitionAction) -> None:
    logger.info(event, **action.describe())


def _valid_uuids(values: Iterable[str]) -> list[uuid.UUID]:
    parsed: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw in values:
        try:
            parsed_id = uuid.UUID(str(raw))
        except (ValueError, TypeError):
            continue
        if parsed_id not in seen:
            seen.add(parsed_id)
            parsed.append(parsed_id)
    return parsed


def _expired_pg_slices(
    action: PartitionAction,
) -> list[tuple[tuple[str, ...] | None, datetime, datetime]]:
    """Return ``(project_ids_or_none, start, upper)`` slices removed by ``action``.

    ``None`` for ``project_ids_or_none`` occurs only for fixed-mode partition
    drops (``ALL_ORGS``). Non-primary tables (rollups, dead-letter) return empty.
    """
    if action.table.name not in _PG_TRACE_TABLES:
        return []
    start, end = partition_bounds(action.table, action.partition_id)
    if action.kind == "drop":
        if action.projects:
            return [(tuple(sorted(action.projects)), start, end)]
        if any(org == ALL_ORGS for org, _, _ in action.windows):
            return [(None, start, end)]
        return []
    slices: list[tuple[tuple[str, ...] | None, datetime, datetime]] = []
    index = 0
    while f"p{index}" in action.params and f"c{index}" in action.params:
        projects = tuple(str(project_id) for project_id in action.params[f"p{index}"])
        cutoff = datetime.strptime(action.params[f"c{index}"], _TIME_FORMAT).replace(
            tzinfo=UTC
        )
        upper = min(end, cutoff)
        if projects and upper > start:
            slices.append((projects, start, upper))
        index += 1
    return slices


def soft_delete_expired_pg_traces(
    action: PartitionAction,
    *,
    now: datetime | None = None,
    batch_size: int = _PG_DELETE_BATCH_SIZE,
) -> int:
    """Soft-delete Postgres ``Trace`` rows (and their PG spans) matching the
    expired ClickHouse partition slice just removed by ``action``.

    Scoped strictly to the partition's ``[start, min(end, cutoff))`` window and
    expired project ids so ``--partition`` and ``--max-gb`` runs never retire
    Postgres rows whose ClickHouse partition has not been removed yet.
    """
    slices = _expired_pg_slices(action)
    if not slices:
        return 0

    from django.db import ProgrammingError, transaction
    from django.utils import timezone

    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace import Trace

    deleted_at = now or timezone.now()
    deleted_total = 0
    spans_table_missing = False

    for projects, start, upper in slices:
        project_batches: list[list[uuid.UUID] | None]
        if projects is None:
            project_batches = [None]
        else:
            valid_projects = _valid_uuids(projects)
            if not valid_projects:
                continue
            project_batches = [
                valid_projects[offset : offset + _PG_PROJECT_CHUNK]
                for offset in range(0, len(valid_projects), _PG_PROJECT_CHUNK)
            ]

        for project_batch in project_batches:
            base_qs = Trace.no_workspace_objects.using("default").filter(
                deleted=False,
                created_at__gte=start,
                created_at__lt=upper,
            )
            if project_batch is not None:
                base_qs = base_qs.filter(project_id__in=project_batch)

            while True:
                batch_ids = list(
                    base_qs.order_by("id").values_list("id", flat=True)[:batch_size]
                )
                if not batch_ids:
                    break
                if not spans_table_missing:
                    try:
                        with transaction.atomic(using="default"):
                            ObservationSpan.no_workspace_objects.using(
                                "default"
                            ).filter(
                                trace_id__in=batch_ids,
                                deleted=False,
                            ).update(deleted=True, deleted_at=deleted_at)
                    except ProgrammingError as exc:
                        spans_table_missing = True
                        logger.warning(
                            "ch_trace_retention_pg_spans_skipped",
                            table=action.table.name,
                            partition=action.partition_id,
                            error_type=type(exc).__name__,
                        )
                updated = (
                    Trace.no_workspace_objects.using("default")
                    .filter(
                        id__in=batch_ids,
                        deleted=False,
                    )
                    .update(deleted=True, deleted_at=deleted_at)
                )
                deleted_total += int(updated)
                if len(batch_ids) < batch_size:
                    break

    if deleted_total:
        logger.info(
            "ch_trace_retention_pg_traces_deleted",
            table=action.table.name,
            partition=action.partition_id,
            deleted_traces=deleted_total,
        )
    return deleted_total


def v2_client() -> Any:
    """A native client on the v2 trace schema (``CH25_*``), not ``CH_*``."""
    from clickhouse_driver import Client

    from tracer.services.clickhouse.v2 import get_v2_config

    config = get_v2_config()
    return Client(
        host=config["host"],
        port=config["tcp_port"],
        user=config["user"],
        password=config["password"],
        database=config["database"],
        connect_timeout=10,
        send_receive_timeout=300,
    )


def run(
    *,
    apply: bool,
    max_bytes: int,
    tables: Iterable[RetentionTable] = TABLES,
    partition: str | None = None,
    org: str | None = None,
    oldest_first: bool = False,
    cluster: str | None = None,
    client: Any = None,
    now: datetime | None = None,
    mode: Mode | None = None,
    resolver: Resolver | None = None,
    project_orgs: ProjectOrgs | None = None,
    executor: Callable[..., None] = execute,
    pg_retirer: PgRetirer | None = None,
) -> dict[str, Any]:
    """Plan every table; with ``apply`` run the actions one at a time.

    ``max_bytes`` bounds the bytes removed by drops and deletes together.
    """
    owned = client is None
    if client is None:
        client = v2_client()
    try:
        mode = mode or enforcement_mode()
        cluster = settings.TRACE_RETENTION_CH_CLUSTER if cluster is None else cluster
        retire_pg = (
            soft_delete_expired_pg_traces if pg_retirer is None else pg_retirer
        )
        planner = Planner(
            client,
            mode=mode,
            now=now or datetime.now(UTC),
            grace_days=settings.TRACE_RETENTION_GRACE_DAYS,
            fixed_days=settings.TRACE_RETENTION_DAYS,
            resolver=resolver or policy_window,
            project_orgs=project_orgs or project_organizations,
            org=org,
        )
        actions = [
            action
            for table in tables
            for action in planner.plan(table, partition=partition)
        ]
        if oldest_first:
            actions.sort(key=lambda a: partition_bounds(a.table, a.partition_id)[0])
        summary: dict[str, Any] = {
            "mode": mode,
            "actions": [
                {**action.describe(), "windows": action.windows} for action in actions
            ],
            "applied": 0,
            "skipped": 0,
            "pg_traces_deleted": 0,
            "stopped": None,
            **planner.stats.counts(),
        }
        logger.info(
            "ch_trace_retention_planned",
            mode=mode,
            actions=len(actions),
            apply=apply,
            **planner.stats.counts(),
        )
        if not apply:
            return summary
        removed = 0
        for action in actions:
            if removed + action.bytes_on_disk > max_bytes:
                summary["stopped"] = "budget"
                break
            # A delete can run for hours, so each window is re-read just before.
            if not planner.still_due(action):
                logger.warning("ch_trace_retention_window_changed", **action.describe())
                summary["skipped"] += 1
                continue
            try:
                executor(client, action, cluster=cluster)
            except RetentionRefused as exc:
                logger.warning("ch_trace_retention_refused", reason=str(exc))
                summary["stopped"] = str(exc)
                break
            removed += action.bytes_on_disk
            summary["applied"] += 1
            try:
                summary["pg_traces_deleted"] += int(retire_pg(action))
            except Exception as exc:
                logger.error(
                    "ch_trace_retention_pg_traces_failed",
                    table=action.table.name,
                    partition=action.partition_id,
                    error_type=type(exc).__name__,
                )
                raise
        return summary
    finally:
        if owned:
            client.disconnect()
