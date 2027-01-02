"""Project soft-delete + collector cache invalidation.

Single owner of the project cascade-delete so every surface (bulk `delete()`,
single `destroy()`, and the `delete_project` AI tool) publishes the same
fi-collector invalidation. See `fi-collector/pkg/auth/auth.go`
(`projectInvalidateChannel`) for the consuming side of the wire contract.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

import redis
import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from simulate.models.agent_definition import AgentDefinition
from tfc.routers import primary_required
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.export_schedule import ExportSchedule
from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.monitor import UserAlertMonitor
from tracer.models.observability_provider import ObservabilityProvider
from tracer.models.observation_span import ObservationSpan
from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.models.trace_investigation import (
    TraceInvestigationJob,
    TraceInvestigationJobState,
)
from tracer.models.trace_scan import TraceScanConfig
from tracer.models.trace_session import TraceSession
from tracer.services import project_retirement, project_rows
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.utils.media_offload import soft_delete_media
from tracer.utils.pii_settings import invalidate_pii_cache_on_commit

logger = structlog.get_logger(__name__)

# Cross-language wire contract. Must match `projectInvalidateChannel` in
# fi-collector/pkg/auth/auth.go.
FI_PROJECT_INVALIDATE_CHANNEL = "fi:project:invalidate"


class ProjectManagedByEnvironmentError(Exception):
    """Raised when a project is linked as the production project of an
    environment-owned agent and cannot be deleted directly."""

    code = "managed_by_environment"
    default_message = (
        "An environment manages an agent linked to this project; change it from there"
    )

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)


def publish_project_invalidation(
    project_ids: list[str],
    *,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> None:
    """Publish one batched invalidation payload so fi-collector advances the
    organization's project generation and evicts all listed project ids.
    Best-effort with short timeouts; never blocks or fails the delete
    (the on_commit callback runs inline in autocommit mode)."""
    ids: list[str] = []
    seen: set[str] = set()
    for pid in project_ids:
        text = str(pid or "").strip()
        if text and text not in seen:
            seen.add(text)
            ids.append(text)
    if not ids:
        return
    payload_obj: dict[str, object] = {"project_ids": ids}
    if organization_id:
        payload_obj["organization_id"] = str(organization_id)
    if workspace_id:
        payload_obj["workspace_id"] = str(workspace_id)
    payload = json.dumps(payload_obj, separators=(",", ":"))
    r = None
    try:
        r = redis.Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        # One pipeline with one batched message so bulk deletes publish once.
        pipe = r.pipeline()
        pipe.publish(FI_PROJECT_INVALIDATE_CHANNEL, payload)
        pipe.execute()
    except Exception:
        logger.warning("fi_project_invalidate_publish_failed", exc_info=True)
    finally:
        if r is not None:
            with contextlib.suppress(Exception):
                r.close()


@primary_required
def soft_delete_projects(projects: QuerySet[Project], project_type: str) -> list[str]:
    """Cascade soft-delete the given projects and their related rows, then
    publish a collector cache-invalidation for each deleted id on commit.

    The projects and their settings are deleted here. Of what they stored
    (traces, spans, sessions, evaluations, scores) only the first rows are:
    the rest, and the copies in ClickHouse, are recorded as work for
    ``project_retirement``. Both mark what was stored by the time of the
    deletion and leave what is stored later.

    Returns the deleted project ids (stringified)."""
    project_ids = [str(pid) for pid in projects.values_list("id", flat=True)]
    if not project_ids:
        return project_ids

    # Enter the optional cooperative gate before ANY child row lock. This is
    # PG response evidence only; source tombstones/privacy remain owner-owned.
    with cooperative_pg_response_writer(), transaction.atomic():
        # Match analysis materialization's project -> config/run lock order.
        locked = list(
            projects.order_by("pk")
            .select_for_update(no_key=True, of=("self",))
            .values_list("id", "organization_id", "name", "workspace_id")
        )
        # These, as they were locked, are what everything below is about.
        deleted_ids = [pid for pid, _org_id, _name, _workspace_id in locked]
        project_ids = [str(pid) for pid in deleted_ids]
        projects = projects.filter(pk__in=deleted_ids)
        if deleted_ids:
            linked_agent_ids = list(
                AgentDefinition.no_workspace_objects.filter(
                    production_project_id__in=deleted_ids,
                    deleted=False,
                ).values_list("id", flat=True)
            )
            if linked_agent_ids:
                from simulate.models import HarnessAgentVersionRuntime

                if HarnessAgentVersionRuntime._base_manager.filter(
                    agent_definition_id__in=linked_agent_ids,
                    agent_payload__definition_owner="environment",
                ).exists():
                    raise ProjectManagedByEnvironmentError()
        list(
            InsightConfig._base_manager.filter(project__in=projects)
            .order_by("pk")
            .select_for_update(of=("self",))
            .values_list("pk", flat=True)
        )
        pii_identities = [
            (str(org_id), name, workspace_id)
            for _pid, org_id, name, workspace_id in locked
        ]
        invalidation_groups: dict[str | None, tuple[list[str], set[str | None]]] = {}
        for pid, org_id, _name, workspace_id in locked:
            org_key = str(org_id) if org_id else None
            ws_val = str(workspace_id) if workspace_id else None
            ids_list, ws_set = invalidation_groups.setdefault(org_key, ([], set()))
            ids_list.append(str(pid))
            ws_set.add(ws_val)
        now = timezone.now()
        if project_type == "experiment":
            ProjectVersion.objects.filter(project__in=projects).update(
                deleted=True, deleted_at=now
            )
        else:
            _first_rows(TraceSession.objects.filter(project__in=projects), now).update(
                deleted=True, deleted_at=now
            )
        stored_traces = Trace.objects.filter(project__in=projects, created_at__lte=now)
        trace_ids = _first_ids(stored_traces)
        stored_traces.filter(pk__in=trace_ids).update(deleted=True, deleted_at=now)
        from tracer.services.attachments.retention import (
            fence_projects,
            run_deletion_hook,
        )

        # Deny attachment reads now; the lifecycle sweep then tombstones the
        # project's occurrences and the erase drain removes the bytes.
        run_deletion_hook(fence_projects, project_ids=project_ids)
        _first_rows(ObservationSpan.objects.filter(project__in=projects), now).update(
            deleted=True, deleted_at=now
        )
        _retire_first_scores(locked, now)
        UserAlertMonitor.objects.filter(project__in=projects).update(
            deleted=True, deleted_at=now
        )
        pause_task_ids = _retire_instant_eval_and_insights(projects, now)
        EvalTask.objects.filter(project__in=projects).update(
            deleted=True, deleted_at=now
        )
        _retire_first_evaluations(deleted_ids, trace_ids, now)
        CustomEvalConfig.objects.filter(project__in=projects).update(
            deleted=True, deleted_at=now
        )
        ExportSchedule.objects.filter(project__in=projects, enabled=True).update(
            enabled=False, updated_at=now
        )
        TraceScanConfig.no_workspace_objects.filter(
            project__in=projects, enabled=True
        ).update(enabled=False, updated_at=now)
        TraceInvestigationJob.no_workspace_objects.filter(
            project__in=projects, state=TraceInvestigationJobState.WAITING
        ).update(state=TraceInvestigationJobState.CANCELLED, updated_at=now)
        soft_delete_media(
            ObserveMedia.no_workspace_objects.filter(project__in=projects), now
        )
        projects.update(deleted=True, deleted_at=now)
        if deleted_ids:
            AgentDefinition.no_workspace_objects.filter(
                production_project_id__in=deleted_ids
            ).update(production_project=None, updated_at=now)
            # A provider left on would import by project name and so create the
            # project again. Lock order Project -> AgentDefinition -> ObservabilityProvider,
            # matching the observability switch and agent-link paths to prevent deadlocks.
            ObservabilityProvider.no_workspace_objects.filter(
                project_id__in=deleted_ids, enabled=True
            ).update(enabled=False, updated_at=now)
        # In this transaction: a deletion that commits has its work recorded.
        project_retirement.schedule(
            [(pid, org_id) for pid, org_id, _name, _workspace_id in locked], cutoff=now
        )

    if invalidation_groups:
        batches = [
            (
                ids_list,
                org_key,
                next(iter(ws_set)) if len(ws_set) == 1 else None,
            )
            for org_key, (ids_list, ws_set) in invalidation_groups.items()
        ]

        def _publish_invalidation_batches() -> None:
            for batch_ids, batch_org_id, batch_ws_id in batches:
                publish_project_invalidation(
                    batch_ids,
                    organization_id=batch_org_id,
                    workspace_id=batch_ws_id,
                )

        transaction.on_commit(_publish_invalidation_batches)
    else:
        transaction.on_commit(lambda: publish_project_invalidation(project_ids))
    # A setting cached for a deleted project's name must not apply to the next
    # project given that name.
    invalidate_pii_cache_on_commit(pii_identities)
    if pause_task_ids:
        transaction.on_commit(lambda: _pause_eval_task_workflows(pause_task_ids))
    return project_ids


def _first_ids(rows: QuerySet[Any], limit: int | None = None) -> list[Any]:
    """The ids of as many of ``rows`` as one delete request marks. Every
    statement of the caller then works on the same ones."""
    if limit is None:
        limit = project_retirement.INLINE_ROWS
    return list(rows.order_by().using("default").values_list("pk", flat=True)[:limit])


def _first_rows(rows: QuerySet[Any], now) -> QuerySet[Any]:
    """The first of ``rows``, of those stored by ``now``. The statement that
    marks them asks for all of it again: a row that was given to another
    project since its id was read is not marked."""
    stored = rows.filter(created_at__lte=now)
    return stored.filter(pk__in=_first_ids(stored))


def _retire_first_scores(locked, now) -> None:
    """Soft-delete the first scores that name the projects."""
    by_organization: dict[Any, list[Any]] = {}
    for project_id, organization_id, _name, _workspace_id in locked:
        by_organization.setdefault(organization_id, []).append(project_id)
    for organization_id, project_ids in by_organization.items():
        # updated_at moves too, as in retire_trace_scores.
        _first_rows(
            project_rows.stamped_scores(project_ids, organization_id, now), now
        ).update(deleted=True, deleted_at=now, updated_at=now)


def _retire_first_evaluations(project_ids, trace_ids, now) -> None:
    """Soft-delete the first results of the projects' configs and tasks, and
    those on ``trace_ids`` that name neither."""
    left = project_retirement.INLINE_ROWS
    for rows in (
        project_rows.evaluations_by_config(project_ids, now),
        project_rows.evaluations_by_task(project_ids, now),
        project_rows.evaluations_on_traces(project_ids, trace_ids, now),
    ):
        ids = _first_ids(rows, left)
        if ids:
            soft_delete_eval_results(rows.filter(pk__in=ids).order_by("pk"))
        left -= len(ids)


def _retire_instant_eval_and_insights(projects: QuerySet[Project], now) -> list[str]:
    """Stop the projects' Instant eval and Insights work and retire what it
    kept, like the traces themselves.

    Instant eval rows and answers, and Insights units, have no soft-delete
    flag of their own. They are kept, and are reachable only through their
    parent, which is soft-deleted: the eval task (in delete_projects) and the
    Insights run here. Every read path resolves a live parent, so a deleted
    project's rows are never served.

    Two explicit erasures stay permanent: a report's result, settings and
    progress, which quote the units' copied trace text, are cleared, and so
    is its config's taxonomy; and each run's stored evidence is forgotten
    (_forget_evidence) once the deletion commits. A run still going is
    cancelled (Instant eval) or failed (Insights) first, so no stage reads or
    bills for a deleted project. Every Instant run is row-locked first, even
    one already cancelled.

    Returns the ids of eval tasks whose workflows should be paused."""
    instant = InstantEvalRun.objects.filter(project__in=projects)
    # Lock every run, cancelled or not, before the task is marked deleted: an
    # answer copy holds this lock, so it finishes first or sees the deletion.
    list(
        instant.order_by("pk")
        .select_for_update(of=("self",))
        .values_list("pk", flat=True)
    )
    active = list(
        instant.filter(
            cancelled_at__isnull=True,
            eval_task__status__in=(EvalTaskStatus.PENDING, EvalTaskStatus.RUNNING),
        ).values_list("eval_task_id", flat=True)
    )
    instant.filter(cancelled_at__isnull=True).update(cancelled_at=now)

    # The base manager has no workspace or soft-delete filter: a report
    # deleted earlier still holds copied text.
    runs = InsightRun._base_manager.filter(project__in=projects)
    runs.filter(status__in=("pending", "running")).update(
        status="failed",
        error="The project was deleted.",
        finished_at=now,
        updated_at=now,
    )
    runs.update(
        result={},
        settings={},
        progress={},
        deleted=True,
        deleted_at=now,
        updated_at=now,
    )
    InsightConfig._base_manager.filter(project__in=projects).update(
        taxonomy={}, deleted=True, deleted_at=now, updated_at=now
    )
    from functools import partial

    from tracer.models.topics import (
        Topic,
        TopicAssignment,
        TopicCentroid,
        TopicConfig,
        TopicHourCount,
        TopicHourCountState,
        TopicHourMark,
        TopicMapLayout,
        TopicMapPoint,
        TopicReadingVerdict,
        TopicReviewItem,
        TopicSessionFact,
    )
    from tracer.services.analysis_retention import _forget_evidence

    TopicConfig._base_manager.filter(project__in=projects).update(
        enabled=False, status="off", deleted=True, deleted_at=now, updated_at=now
    )
    Topic._base_manager.filter(project__in=projects).update(
        deleted=True, deleted_at=now, updated_at=now
    )
    TopicReviewItem._base_manager.filter(project__in=projects).update(
        quotes=[], deleted=True, deleted_at=now, updated_at=now
    )
    # Derived data has no value once its project is retired. Remove the
    # vectors, text extracts and map points, including previously hidden rows.
    # The hour counts go with them: their state row first, which a recount of
    # the project holds, and the hours these deletes mark last.
    for model in (
        TopicHourCountState,
        TopicMapPoint,
        TopicMapLayout,
        TopicAssignment,
        TopicCentroid,
        TopicReadingVerdict,
        TopicSessionFact,
        TopicHourCount,
        TopicHourMark,
    ):
        model._base_manager.filter(project__in=projects).delete()

    for run_id in runs.values_list("pk", flat=True).iterator(chunk_size=200):
        transaction.on_commit(partial(_forget_evidence, str(run_id)))
    return [str(task_id) for task_id in active]


def _pause_eval_task_workflows(task_ids: list[str]) -> None:
    """Best effort: a workflow that misses the signal finds its task deleted
    and its run cancelled at its next claim, and reads nothing more."""
    try:
        from tfc.temporal.eval_tasks.client import signal_pause_eval_task_workflow
    except Exception:
        logger.warning("project_delete_pause_import_failed", exc_info=True)
        return
    for task_id in task_ids:
        try:
            signal_pause_eval_task_workflow(task_id)
        except Exception:
            logger.warning("project_delete_pause_failed", task_id=task_id)
