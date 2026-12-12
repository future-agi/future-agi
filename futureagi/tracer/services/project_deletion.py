"""Project soft-delete + collector cache invalidation.

Single owner of the project cascade-delete so every surface (bulk `delete()`,
single `destroy()`, and the `delete_project` AI tool) publishes the same
fi-collector invalidation. See `fi-collector/pkg/auth/auth.go`
(`projectInvalidateChannel`) for the consuming side of the wire contract.
"""

from __future__ import annotations

import contextlib

import redis
import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from simulate.models.agent_definition import AgentDefinition
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.monitor import UserAlertMonitor
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.utils.pii_settings import invalidate_pii_cache_on_commit

logger = structlog.get_logger(__name__)

# Cross-language wire contract. Must match `projectInvalidateChannel` in
# fi-collector/pkg/auth/auth.go.
FI_PROJECT_INVALIDATE_CHANNEL = "fi:project:invalidate"


def publish_project_invalidation(project_ids: list[str]) -> None:
    """Publish deleted project ids so fi-collector drops them from its auth
    cache. Best-effort with short timeouts; never blocks or fails the delete
    (the on_commit callback runs inline in autocommit mode)."""
    if not project_ids:
        return
    r = None
    try:
        r = redis.Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        # One pipeline so a mid-loop failure doesn't silently drop the tail.
        pipe = r.pipeline()
        for pid in project_ids:
            pipe.publish(FI_PROJECT_INVALIDATE_CHANNEL, pid)
        pipe.execute()
    except Exception:
        logger.warning("fi_project_invalidate_publish_failed", exc_info=True)
    finally:
        if r is not None:
            with contextlib.suppress(Exception):
                r.close()


def soft_delete_projects(projects: QuerySet[Project], project_type: str) -> list[str]:
    """Cascade soft-delete the given projects and their related rows, then
    publish a collector cache-invalidation for each deleted id on commit.

    Returns the deleted project ids (stringified)."""
    project_ids = [str(pid) for pid in projects.values_list("id", flat=True)]
    if not project_ids:
        return project_ids

    # Enter the optional cooperative gate before ANY child row lock. This is
    # PG response evidence only; source tombstones/privacy remain owner-owned.
    with cooperative_pg_response_writer(), transaction.atomic():
        # Match analysis materialization's project -> config/run lock order.
        deleted_ids = list(
            projects.order_by("pk")
            .select_for_update(no_key=True, of=("self",))
            .values_list("pk", flat=True)
        )
        list(
            InsightConfig._base_manager.filter(project__in=projects)
            .order_by("pk")
            .select_for_update(of=("self",))
            .values_list("pk", flat=True)
        )
        # Read now: once marked deleted, the rows can drop out of *projects*.
        pii_identities = [
            (str(org_id), name, workspace_id)
            for org_id, name, workspace_id in projects.values_list(
                "organization_id", "name", "workspace_id"
            )
        ]
        now = timezone.now()
        if project_type == "experiment":
            ProjectVersion.objects.filter(project__in=projects).update(
                deleted=True, deleted_at=now
            )
        else:
            TraceSession.objects.filter(project__in=projects).update(
                deleted=True, deleted_at=now
            )
        Trace.objects.filter(project__in=projects).update(deleted=True, deleted_at=now)
        ObservationSpan.objects.filter(project__in=projects).update(
            deleted=True, deleted_at=now
        )
        UserAlertMonitor.objects.filter(project__in=projects).update(
            deleted=True, deleted_at=now
        )
        pause_task_ids = _retire_instant_eval_and_insights(projects, now)
        EvalTask.objects.filter(project__in=projects).update(
            deleted=True, deleted_at=now
        )
        eval_configs = CustomEvalConfig.objects.filter(project__in=projects)
        soft_delete_eval_results(
            EvalLogger.objects.filter(custom_eval_config__in=eval_configs)
        )
        eval_configs.update(deleted=True, deleted_at=now)
        projects.update(deleted=True, deleted_at=now)
        if deleted_ids:
            AgentDefinition.no_workspace_objects.filter(
                production_project_id__in=deleted_ids
            ).update(production_project=None, updated_at=now)

    transaction.on_commit(lambda: publish_project_invalidation(project_ids))
    # A setting cached for a deleted project's name must not apply to the next
    # project given that name.
    invalidate_pii_cache_on_commit(pii_identities)
    if pause_task_ids:
        transaction.on_commit(lambda: _pause_eval_task_workflows(pause_task_ids))
    return project_ids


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
        TopicMapLayout,
        TopicMapPoint,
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
    for model in (
        TopicMapPoint,
        TopicMapLayout,
        TopicAssignment,
        TopicCentroid,
        TopicSessionFact,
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
