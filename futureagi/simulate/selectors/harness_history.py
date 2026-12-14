"""Read-only chronological timeline combining environment/suite versions, runs and evidence imports."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from typing import Any, TypedDict
from uuid import UUID

from django.db.models import Count, Q

from simulate.models import (
    EvidenceImport,
    HarnessEnvironmentVersion,
    HarnessSuiteVersion,
    HostedHarnessJob,
)
from simulate.models.harness_versioning import VersionStatus
from simulate.selectors.runs import user_environment_runs
from simulate.services.harness_environment import run_summaries

DEFAULT_HISTORY_LIMIT = 25
MAX_HISTORY_LIMIT = 100


class HistoryKind(StrEnum):
    RUN = "run"
    SUITE_VERSION = "suite_version"
    ENVIRONMENT_VERSION = "environment_version"
    EVIDENCE_IMPORT = "evidence_import"


ALL_HISTORY_KINDS: tuple[str, ...] = tuple(kind.value for kind in HistoryKind)


class HistoryActor(TypedDict):
    id: str
    name: str


class HistoryEntry(TypedDict):
    id: str
    kind: HistoryKind
    occurred_at: str
    title: str
    summary: str
    actor: HistoryActor | None
    origin: str | None
    version_label: str | None
    status: str | None
    scenario_count: int | None
    run_id: str | None
    test_execution_id: str | None
    run_number: int | None
    pass_rate: int | None
    outcome_status: str | None


class HistoryPage(TypedDict):
    results: list[HistoryEntry]
    next_before: str | None
    next_before_id: str | None
    has_more: bool


def _version_label(version_number: int | None) -> str | None:
    return f"v{version_number}" if version_number is not None else None


def _actor_ref(user: Any) -> HistoryActor | None:
    if user is None:
        return None
    return HistoryActor(id=str(user.id), name=str(getattr(user, "name", "") or ""))


def _cursor_filter(
    before: datetime | None,
    before_id: UUID | None,
    *,
    field: str = "created_at",
) -> Q | None:
    if before is None:
        return None
    if before_id is None:
        return Q(**{f"{field}__lt": before})
    return Q(**{f"{field}__lt": before}) | Q(**{field: before, "id__lt": before_id})


def _suite_entries(
    environment: HostedHarnessJob,
    *,
    fetch_limit: int,
    cursor: Q | None,
) -> list[tuple[datetime, HistoryEntry]]:
    queryset = (
        HarnessSuiteVersion.no_workspace_objects.filter(
            job=environment,
            fix_run__isnull=True,
            deleted=False,
        )
        .exclude(status=VersionStatus.DRAFT)
        .select_related("created_by")
        .defer("documents", "diff", "snapshot_diff")
    )
    if cursor is not None:
        queryset = queryset.filter(cursor)
    rows = list(queryset.order_by("-updated_at", "-id")[:fetch_limit])
    entries: list[tuple[datetime, HistoryEntry]] = []
    for version in rows:
        label = _version_label(version.version_number)
        title = version.name or (f"Suite {label}" if label else "Suite version")
        effective_at = version.updated_at or version.created_at
        entries.append(
            (
                effective_at,
                HistoryEntry(
                    id=str(version.id),
                    kind=HistoryKind.SUITE_VERSION,
                    occurred_at=effective_at.isoformat(),
                    title=title,
                    summary=version.summary or "",
                    actor=_actor_ref(version.created_by),
                    origin=version.origin or None,
                    version_label=label,
                    status=version.status or None,
                    scenario_count=version.scenario_count,
                    run_id=None,
                    test_execution_id=None,
                    run_number=None,
                    pass_rate=None,
                    outcome_status=None,
                ),
            )
        )
    return entries


def _environment_entries(
    environment: HostedHarnessJob,
    *,
    fetch_limit: int,
    cursor: Q | None,
) -> list[tuple[datetime, HistoryEntry]]:
    queryset = (
        HarnessEnvironmentVersion.no_workspace_objects.filter(
            job=environment,
            deleted=False,
        )
        .exclude(status=VersionStatus.DRAFT)
        .select_related("created_by")
        .defer("documents", "diff", "snapshot_diff")
    )
    if cursor is not None:
        queryset = queryset.filter(cursor)
    rows = list(queryset.order_by("-updated_at", "-id")[:fetch_limit])
    entries: list[tuple[datetime, HistoryEntry]] = []
    for version in rows:
        label = _version_label(version.version_number)
        title = version.name or (
            f"Environment {label}" if label else "Environment version"
        )
        effective_at = version.updated_at or version.created_at
        entries.append(
            (
                effective_at,
                HistoryEntry(
                    id=str(version.id),
                    kind=HistoryKind.ENVIRONMENT_VERSION,
                    occurred_at=effective_at.isoformat(),
                    title=title,
                    summary=version.summary or "",
                    actor=_actor_ref(version.created_by),
                    origin=version.origin or None,
                    version_label=label,
                    status=version.status or None,
                    scenario_count=None,
                    run_id=None,
                    test_execution_id=None,
                    run_number=None,
                    pass_rate=None,
                    outcome_status=None,
                ),
            )
        )
    return entries


def _run_entries(
    environment: HostedHarnessJob,
    *,
    fetch_limit: int,
    cursor: Q | None,
) -> list[tuple[datetime, HistoryEntry]]:
    queryset = (
        user_environment_runs(environment)
        .filter(test_execution__isnull=False)
        .select_related(
            "test_execution",
            "test_execution__run_test",
            "test_execution__agent_version",
            "suite_version",
            "environment_version",
        )
    )
    if cursor is not None:
        queryset = queryset.filter(cursor)
    runs = list(queryset.order_by("-created_at", "-id")[:fetch_limit])
    if not runs:
        return []
    executions = [run.test_execution for run in runs if run.test_execution is not None]
    summaries = run_summaries(executions)
    entries: list[tuple[datetime, HistoryEntry]] = []
    for run in runs:
        execution = run.test_execution
        if execution is None:
            continue
        summary = summaries.get(execution.id, {})
        run_number = summary.get("run_number")
        graded_rate = summary.get("graded_pass_rate")
        raw_rate = graded_rate if graded_rate is not None else summary.get("pass_rate")
        pass_rate = int(round(raw_rate)) if raw_rate is not None else None
        suite_label = (
            _version_label(run.suite_version.version_number)
            if run.suite_version is not None
            else None
        )
        raw_status = execution.status or run.state
        entries.append(
            (
                run.created_at,
                HistoryEntry(
                    id=str(run.id),
                    kind=HistoryKind.RUN,
                    occurred_at=run.created_at.isoformat(),
                    title=f"Run #{run_number}" if run_number is not None else "Run",
                    summary="",
                    actor=None,
                    origin=None,
                    version_label=suite_label,
                    status=str(raw_status) if raw_status else None,
                    scenario_count=run.scenario_count,
                    run_id=str(run.id),
                    test_execution_id=str(execution.id),
                    run_number=run_number,
                    pass_rate=pass_rate,
                    outcome_status=summary.get("outcome_status"),
                ),
            )
        )
    return entries


def _import_entries(
    environment: HostedHarnessJob,
    *,
    fetch_limit: int,
    cursor: Q | None,
) -> list[tuple[datetime, HistoryEntry]]:
    queryset = (
        EvidenceImport.no_workspace_objects.filter(
            environment=environment,
            deleted=False,
        )
        .select_related("created_by")
        .annotate(case_count=Count("cases", filter=Q(cases__deleted=False)))
    )
    if cursor is not None:
        queryset = queryset.filter(cursor)
    rows = list(queryset.order_by("-created_at", "-id")[:fetch_limit])
    entries: list[tuple[datetime, HistoryEntry]] = []
    for item in rows:
        count = int(getattr(item, "case_count", 0) or 0)
        kind_label = item.get_source_kind_display()
        title = (
            f"Imported {count} {kind_label.lower()}"
            if count
            else f"{kind_label} import"
        )
        entries.append(
            (
                item.created_at,
                HistoryEntry(
                    id=str(item.id),
                    kind=HistoryKind.EVIDENCE_IMPORT,
                    occurred_at=item.created_at.isoformat(),
                    title=title,
                    summary=item.suite or "",
                    actor=_actor_ref(item.created_by),
                    origin=item.source_kind or None,
                    version_label=None,
                    status=None,
                    scenario_count=count,
                    run_id=None,
                    test_execution_id=None,
                    run_number=None,
                    pass_rate=None,
                    outcome_status=None,
                ),
            )
        )
    return entries


def environment_history(
    environment: HostedHarnessJob,
    *,
    kinds: Iterable[str | HistoryKind] | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
    before: datetime | None = None,
    before_id: UUID | None = None,
    versioning_enabled: bool = True,
) -> HistoryPage:
    """Chronological environment history combining versions, runs, and evidence imports."""
    bounded_limit = max(1, min(limit, MAX_HISTORY_LIMIT))
    fetch_limit = bounded_limit + 1
    wanted = {HistoryKind(kind) for kind in kinds} if kinds else set(HistoryKind)
    if not versioning_enabled:
        wanted.discard(HistoryKind.SUITE_VERSION)
        wanted.discard(HistoryKind.ENVIRONMENT_VERSION)
    cursor = _cursor_filter(before, before_id)
    version_cursor = _cursor_filter(before, before_id, field="updated_at")

    combined: list[tuple[datetime, HistoryEntry]] = []
    if HistoryKind.SUITE_VERSION in wanted:
        combined.extend(
            _suite_entries(environment, fetch_limit=fetch_limit, cursor=version_cursor)
        )
    if HistoryKind.ENVIRONMENT_VERSION in wanted:
        combined.extend(
            _environment_entries(
                environment, fetch_limit=fetch_limit, cursor=version_cursor
            )
        )
    if HistoryKind.RUN in wanted:
        combined.extend(
            _run_entries(environment, fetch_limit=fetch_limit, cursor=cursor)
        )
    if HistoryKind.EVIDENCE_IMPORT in wanted:
        combined.extend(
            _import_entries(environment, fetch_limit=fetch_limit, cursor=cursor)
        )

    combined.sort(key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)
    has_more = len(combined) > bounded_limit
    page = [entry for _, entry in combined[:bounded_limit]]
    next_before = page[-1]["occurred_at"] if has_more and page else None
    next_before_id = page[-1]["id"] if has_more and page else None
    return HistoryPage(
        results=page,
        next_before=next_before,
        next_before_id=next_before_id,
        has_more=has_more,
    )
