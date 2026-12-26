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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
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
PgStager = Callable[[Any, "PartitionAction"], int]
PgDrainer = Callable[..., int]

UNLIMITED = -1
# Org column of a fixed-window action, which applies to every org.
ALL_ORGS = "*"
# Free space a classic mutation may need on every replica (projections included).
DISK_HEADROOM = 3
# Expired project ids are inlined into the SQL; the server default is 256 KiB.
QUERY_SETTINGS = {"max_query_size": 64 * 1024**2}
PARTITION_ID = re.compile(r"^\d{6}(\d{2})?$")
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
_PG_DELETE_BATCH_SIZE = 1000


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


def _parse_uuid(raw: Any) -> uuid.UUID | None:
    if isinstance(raw, uuid.UUID):
        return raw
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        return None


def _spans_mutation_may_be_pending(client: Any, *, cluster: str = "") -> bool:
    database = _scalar(client, "SELECT currentDatabase()", {})
    scope = {"cluster": cluster, "db": database, "table": "spans"}
    if not cluster:
        engine = _scalar(
            client,
            "SELECT engine FROM system.tables "
            "WHERE database = %(db)s AND name = %(table)s",
            scope,
        )
        if engine is None or str(engine).startswith(("Replicated", "Shared")):
            return True
    rows = client.execute(
        f"SELECT count(), countIf(latest_fail_reason != '') "
        f"FROM {_system('mutations', cluster)} "
        "WHERE database = %(db)s AND table = %(table)s AND NOT is_done",
        scope,
    )
    return bool(rows and int(rows[0][0]))


def _iter_span_trace_pairs(
    client: Any,
    action: PartitionAction,
    *,
    chunk_size: int = _PG_DELETE_BATCH_SIZE,
) -> Iterator[list[tuple[str, str]]]:
    if action.table.name != "spans":
        return
    partition_bounds(action.table, action.partition_id)
    if action.kind == "drop":
        query = (
            "SELECT DISTINCT toString(project_id), trace_id "
            "FROM spans WHERE _partition_id = %(pid)s"
        )
        params: dict[str, Any] = {"pid": action.partition_id}
        settings_arg = None
    else:
        query = (
            "SELECT DISTINCT toString(project_id), trace_id "
            f"FROM spans WHERE _partition_id = %(pid)s AND ({action.predicate})"
        )
        params = {**action.params, "pid": action.partition_id}
        settings_arg = QUERY_SETTINGS

    execute_iter = getattr(client, "execute_iter", None)
    if callable(execute_iter):
        kwargs = {"settings": settings_arg} if settings_arg is not None else {}
        rows = iter(execute_iter(query, params, **kwargs))
        exhausted = False
        try:
            chunk: list[tuple[str, str]] = []
            for row in rows:
                if not row or row[0] is None or not row[1]:
                    continue
                chunk.append((str(row[0]), str(row[1])))
                if len(chunk) >= chunk_size:
                    yield chunk
                    chunk = []
            exhausted = True
            if chunk:
                yield chunk
        finally:
            if not exhausted:
                disconnect = getattr(client, "disconnect", None)
                if callable(disconnect):
                    disconnect()
        return

    rows = (
        client.execute(query, params, settings=settings_arg)
        if settings_arg is not None
        else client.execute(query, params)
    )
    pairs = [
        (str(row[0]), str(row[1]))
        for row in rows
        if row and row[0] is not None and row[1]
    ]
    for offset in range(0, len(pairs), chunk_size):
        yield pairs[offset : offset + chunk_size]


def _live_ch_trace_ids(
    client: Any,
    project_id: str,
    trace_ids: Sequence[str],
) -> set[str]:
    if not trace_ids:
        return set()
    rows = client.execute(
        "SELECT DISTINCT trace_id FROM ("
        "SELECT project_id, trace_id, id, start_time "
        "FROM spans "
        "PREWHERE project_id = %(project_id)s "
        "WHERE trace_id IN %(trace_ids)s "
        "GROUP BY project_id, trace_id, id, start_time "
        "HAVING argMax(is_deleted, _version) = 0"
        ")",
        {"project_id": project_id, "trace_ids": tuple(trace_ids)},
        settings=QUERY_SETTINGS,
    )
    return {str(row[0]) for row in rows if row and row[0] is not None}


def stage_pending_pg_traces(
    client: Any,
    action: PartitionAction,
    *,
    batch_size: int = _PG_DELETE_BATCH_SIZE,
) -> int:
    """Persist live Postgres traces whose spans ``action`` will remove.

    Only ``spans`` table actions stage Postgres trace retirements; actions on
    ``traces`` or rollups leave ClickHouse spans intact and return 0.
    """
    if action.table.name != "spans":
        return 0

    from tracer.models.trace import RetentionPendingTrace, Trace

    staged_total = 0
    for pair_chunk in _iter_span_trace_pairs(client, action, chunk_size=batch_size):
        by_project: dict[uuid.UUID, list[uuid.UUID]] = {}
        seen_by_project: dict[uuid.UUID, set[uuid.UUID]] = {}
        for raw_project_id, raw_trace_id in pair_chunk:
            project_uuid = _parse_uuid(raw_project_id)
            trace_uuid = _parse_uuid(raw_trace_id)
            if project_uuid is None or trace_uuid is None:
                continue
            seen = seen_by_project.setdefault(project_uuid, set())
            if trace_uuid not in seen:
                seen.add(trace_uuid)
                by_project.setdefault(project_uuid, []).append(trace_uuid)

        for project_uuid, trace_uuids in by_project.items():
            live_pg_trace_ids = list(
                Trace.no_workspace_objects.using("default")
                .filter(
                    project_id=project_uuid,
                    id__in=trace_uuids,
                    deleted=False,
                )
                .values_list("id", flat=True)
            )
            if not live_pg_trace_ids:
                continue
            RetentionPendingTrace.objects.using("default").bulk_create(
                [
                    RetentionPendingTrace(
                        project_id=project_uuid,
                        trace_id=trace_uuid,
                    )
                    for trace_uuid in live_pg_trace_ids
                ],
                ignore_conflicts=True,
            )
            staged_total += len(live_pg_trace_ids)

    return staged_total


def drain_pending_pg_traces(
    client: Any,
    *,
    cluster: str = "",
    check_mutations: bool = False,
    now: datetime | None = None,
    batch_size: int = _PG_DELETE_BATCH_SIZE,
) -> int:
    """Soft-delete staged Postgres traces that have no live ClickHouse span left.

    Processes ``RetentionPendingTrace`` in bounded keyset batches. Each batch
    checks ClickHouse for remaining live spans, soft-deletes Postgres ``Trace``
    (and legacy ``ObservationSpan`` if present) for traces with no live span
    left, and clears processed pending rows in the same Postgres transaction.
    When ``check_mutations`` is True, rows that still have live ClickHouse spans
    stay pending if a ``spans`` mutation may still be running.
    """
    from django.db import ProgrammingError, transaction
    from django.db.models import Q
    from django.utils import timezone

    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace import RetentionPendingTrace, Trace

    deleted_at = now or timezone.now()
    deleted_total = 0
    spans_table_missing = False
    mutation_may_be_pending: bool | None = None
    after_project: uuid.UUID | None = None
    after_trace: uuid.UUID | None = None

    while True:
        queryset = RetentionPendingTrace.objects.using("default")
        if after_project is not None and after_trace is not None:
            queryset = queryset.filter(
                Q(project_id__gt=after_project)
                | Q(project_id=after_project, trace_id__gt=after_trace)
            )
        pending_rows = list(
            queryset.order_by("project_id", "trace_id").values_list(
                "id", "project_id", "trace_id"
            )[:batch_size]
        )
        if not pending_rows:
            break
        _, after_project, after_trace = pending_rows[-1]

        by_project: dict[uuid.UUID, list[tuple[uuid.UUID, uuid.UUID]]] = {}
        for row_id, project_id, trace_id in pending_rows:
            by_project.setdefault(project_id, []).append((row_id, trace_id))

        for project_id, entries in by_project.items():
            trace_ids = [trace_id for _, trace_id in entries]
            live_trace_ids = _live_ch_trace_ids(
                client,
                str(project_id),
                [str(trace_id) for trace_id in trace_ids],
            )
            expired_entries = [
                (row_id, trace_id)
                for row_id, trace_id in entries
                if str(trace_id) not in live_trace_ids
            ]
            still_live_row_ids = [
                row_id
                for row_id, trace_id in entries
                if str(trace_id) in live_trace_ids
            ]

            expired_trace_ids = [trace_id for _, trace_id in expired_entries]
            clear_row_ids = [row_id for row_id, _ in expired_entries]
            if still_live_row_ids:
                if check_mutations:
                    if mutation_may_be_pending is None:
                        mutation_may_be_pending = _spans_mutation_may_be_pending(
                            client, cluster=cluster
                        )
                    if not mutation_may_be_pending:
                        clear_row_ids.extend(still_live_row_ids)
                else:
                    clear_row_ids.extend(still_live_row_ids)

            if not expired_trace_ids and not clear_row_ids:
                continue

            batch_deleted = 0
            with transaction.atomic(using="default"):
                if expired_trace_ids and not spans_table_missing:
                    try:
                        with transaction.atomic(using="default"):
                            ObservationSpan.no_workspace_objects.using(
                                "default"
                            ).filter(
                                project_id=project_id,
                                trace_id__in=expired_trace_ids,
                                deleted=False,
                            ).update(deleted=True, deleted_at=deleted_at)
                    except ProgrammingError as exc:
                        spans_table_missing = True
                        logger.warning(
                            "ch_trace_retention_pg_spans_skipped",
                            project_id=str(project_id),
                            error_type=type(exc).__name__,
                        )
                if expired_trace_ids:
                    batch_deleted = int(
                        Trace.no_workspace_objects.using("default")
                        .filter(
                            project_id=project_id,
                            id__in=expired_trace_ids,
                            deleted=False,
                        )
                        .update(deleted=True, deleted_at=deleted_at)
                    )
                if clear_row_ids:
                    RetentionPendingTrace.objects.using("default").filter(
                        id__in=clear_row_ids
                    ).delete()
            deleted_total += batch_deleted

    if deleted_total:
        logger.info(
            "ch_trace_retention_pg_traces_deleted",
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
    pg_stager: PgStager | None = None,
    pg_drainer: PgDrainer | None = None,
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
        stage_pg = stage_pending_pg_traces if pg_stager is None else pg_stager
        drain_pg = drain_pending_pg_traces if pg_drainer is None else pg_drainer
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
        if not apply or mode == "off":
            return summary
        try:
            summary["pg_traces_deleted"] += int(
                drain_pg(client, cluster=cluster, check_mutations=True)
            )
        except Exception as exc:
            logger.error(
                "ch_trace_retention_pg_traces_failed",
                table="spans",
                partition="pending",
                error_type=type(exc).__name__,
            )
            raise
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
            staged = 0
            if action.table.name == "spans":
                try:
                    staged = int(stage_pg(client, action))
                except Exception as exc:
                    logger.error(
                        "ch_trace_retention_pg_traces_failed",
                        table=action.table.name,
                        partition=action.partition_id,
                        error_type=type(exc).__name__,
                    )
                    raise
            try:
                executor(client, action, cluster=cluster)
            except RetentionRefused as exc:
                logger.warning("ch_trace_retention_refused", reason=str(exc))
                summary["stopped"] = str(exc)
                break
            removed += action.bytes_on_disk
            summary["applied"] += 1
            if staged:
                try:
                    summary["pg_traces_deleted"] += int(
                        drain_pg(client, cluster=cluster, check_mutations=False)
                    )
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
