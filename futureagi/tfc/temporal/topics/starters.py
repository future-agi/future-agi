"""Starting and stopping Topics' workflows (CONTRACT §2.3): the one module
every caller uses. Workflows are started by their registered name, so this
module imports no workflow code; each takes one plain dict as input.

| Starter             | Workflow id                     | Queue    | Already running |
|---------------------|---------------------------------|----------|-----------------|
| start_enable        | topics-enable-{project}         | tasks_s  | use it          |
| start_lens_backfill | topics-lens-{project}-{lens}    | tasks_s  | use it (1)      |
| start_resort      | topics-resort-{project}-{lens}  | tasks_s  | use it          |
| start_refit         | topics-refit-{project}          | tasks_xl | use it          |
| start_layout        | topics-layout-{project}-{lens}  | tasks_xl | use it          |
| start_drain         | topics-drain-{project}          | tasks_s  | use it          |

(1) A grouping switched back on restarts its sort: the running one ends.

Each starter returns the workflow id. ``stop_project`` cancels a project's
running drain, first sort, re-sorts, new-grouping sorts and map layouts
(E06); a workflow that is not running is skipped.
"""

from __future__ import annotations

from datetime import timedelta

import structlog

logger = structlog.get_logger(__name__)

QUEUE_S = "tasks_s"
QUEUE_XL = "tasks_xl"
USE_EXISTING = "USE_EXISTING"
TERMINATE_EXISTING = "TERMINATE_EXISTING"
ENABLE_TIMEOUT = timedelta(hours=24)
MAP_ONLY_LENS = "did"

ENABLE_WORKFLOW = "TopicEnableWorkflow"
LENS_BACKFILL_WORKFLOW = "TopicLensBackfillWorkflow"
RESORT_WORKFLOW = "TopicResortWorkflow"
REFIT_WORKFLOW = "TopicRefitWorkflow"
LAYOUT_WORKFLOW = "TopicLayoutWorkflow"
DRAIN_WORKFLOW = "TopicDrainWorkflow"


def enable_id(project_id) -> str:
    return f"topics-enable-{project_id}"


def lens_backfill_id(project_id, lens) -> str:
    return f"topics-lens-{project_id}-{lens}"


def resort_id(project_id, lens) -> str:
    return f"topics-resort-{project_id}-{lens}"


def refit_id(project_id) -> str:
    return f"topics-refit-{project_id}"


def layout_id(project_id, lens) -> str:
    return f"topics-layout-{project_id}-{lens}"


def drain_id(project_id) -> str:
    return f"topics-drain-{project_id}"


def _run(coroutine_fn):
    """Runs a coroutine from sync code on the Temporal client's own loop."""
    try:
        from tfc.temporal.common.client import _run_async_in_sync_context
    except ImportError:
        from asgiref.sync import async_to_sync

        async def call():
            return await coroutine_fn()

        return async_to_sync(call)()
    return _run_async_in_sync_context(coroutine_fn)


async def _start_async(
    name: str, payload: dict, workflow_id: str, queue: str, conflict: str, timeout
):
    from temporalio.common import WorkflowIDConflictPolicy

    from tfc.temporal.common.client import get_client

    client = await get_client()
    options = {
        "id": workflow_id,
        "task_queue": queue,
        "id_conflict_policy": getattr(WorkflowIDConflictPolicy, conflict),
    }
    if timeout is not None:
        options["execution_timeout"] = timeout
    await client.start_workflow(name, payload, **options)
    return workflow_id


def _start(
    name: str, payload: dict, workflow_id: str, queue: str, conflict: str, timeout=None
) -> str:
    _run(lambda: _start_async(name, payload, workflow_id, queue, conflict, timeout))
    logger.info("topics_workflow_started", workflow=name, workflow_id=workflow_id)
    return workflow_id


def start_enable(project_id: str, organization_id: str, preview_id: str | None) -> str:
    """The first sort of a project (E05)."""
    return _start(
        ENABLE_WORKFLOW,
        {
            "project_id": str(project_id),
            "organization_id": str(organization_id),
            "preview_id": str(preview_id) if preview_id else None,
        },
        enable_id(project_id),
        QUEUE_S,
        USE_EXISTING,
        ENABLE_TIMEOUT,
    )


def start_lens_backfill(
    project_id: str, organization_id: str, lens: str, restart: bool = False
) -> str:
    """A new grouping's first sort on a live project (E30). ``restart``
    (a grouping switched back on) ends a sort still running, which pages a
    window that no longer holds, so the new one starts from the top."""
    return _start(
        LENS_BACKFILL_WORKFLOW,
        {
            "project_id": str(project_id),
            "organization_id": str(organization_id),
            "lens": str(lens),
        },
        lens_backfill_id(project_id, lens),
        QUEUE_S,
        TERMINATE_EXISTING if restart else USE_EXISTING,
        ENABLE_TIMEOUT,
    )


def start_resort(
    project_id: str, organization_id: str, lens: str, topic_ids: list[str], edit_id: str
) -> str:
    """Sorting the last 30 days of a lens again after a split, an added or
    accepted topic, or a tracked one."""
    return _start(
        RESORT_WORKFLOW,
        {
            "project_id": str(project_id),
            "organization_id": str(organization_id),
            "lens": str(lens),
            "topic_ids": [str(t) for t in topic_ids or []],
            "edit_id": str(edit_id) if edit_id else None,
        },
        resort_id(project_id, lens),
        QUEUE_S,
        USE_EXISTING,
    )


def start_refit(project_id: str, organization_id: str) -> str:
    return _start(
        REFIT_WORKFLOW,
        {"project_id": str(project_id), "organization_id": str(organization_id)},
        refit_id(project_id),
        QUEUE_XL,
        USE_EXISTING,
    )


def start_layout(
    project_id: str, organization_id: str, lens: str, place_only: bool = False
) -> str:
    return _start(
        LAYOUT_WORKFLOW,
        {
            "project_id": str(project_id),
            "organization_id": str(organization_id),
            "lens": str(lens),
            "place_only": bool(place_only),
        },
        layout_id(project_id, lens),
        QUEUE_XL,
        USE_EXISTING,
    )


def start_drain(project_id: str, organization_id: str) -> str:
    """One drain of a project's newly finished units (the sweep starts it
    as a child; this is for a start by hand)."""
    return _start(
        DRAIN_WORKFLOW,
        {"project_id": str(project_id), "organization_id": str(organization_id)},
        drain_id(project_id),
        QUEUE_S,
        USE_EXISTING,
    )


def _project_lenses(project_id) -> list[str]:
    try:
        from tracer.models.topics import TopicConfig

        config = TopicConfig._base_manager.filter(
            project_id=project_id, deleted=False
        ).first()
    except Exception:  # noqa: BLE001 - only the project-wide ids are cancelled
        return [MAP_ONLY_LENS]
    stored = (config.lenses if config else None) or ["want", "short", "feel"]
    ids = [str(e.get("id") if isinstance(e, dict) else e) for e in stored]
    return [*dict.fromkeys([*ids, MAP_ONLY_LENS])]


def stop_ids(project_id) -> list[str]:
    """Every workflow id of the project that ``stop_project`` cancels."""
    ids = [drain_id(project_id), enable_id(project_id), refit_id(project_id)]
    for lens in _project_lenses(project_id):
        ids += [
            resort_id(project_id, lens),
            lens_backfill_id(project_id, lens),
            layout_id(project_id, lens),
        ]
    return ids


def stop_project(project_id: str) -> None:
    """Cancels the project's running Topics workflows; errors are ignored."""
    from tfc.temporal.common.client import cancel_workflow_sync

    for workflow_id in stop_ids(project_id):
        try:
            cancel_workflow_sync(workflow_id)
        except Exception:  # noqa: BLE001 - one that is not running is skipped
            logger.info("topics_workflow_not_cancelled", workflow_id=workflow_id)
