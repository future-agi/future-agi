"""Reading newly finished units into Topics, every 90 seconds (CONTRACT §2.3).

``TopicSweepWorkflow`` (id ``topics-sweep``, queue ``tasks_s``, schedule
``sweep-topic-sessions``) lists the projects whose Topics is live or still
sorting its first 30 days, in organizations licensed with Topics switched
on, and starts one ``TopicDrainWorkflow`` per project (id
``topics-drain-{project_id}``); a project whose drain is still running is
skipped. Each pass also lets a project paused for credits go on once its
caps allow (``billing.resume_if_allowed``).

``TopicDrainWorkflow`` asks for the project's candidates
(``sweep.candidates``), reads them 50 at a time through
``topics_drain_batch`` (``drain.drain_units``), and only after every batch
succeeded moves the project's watermark. A project whose credits run out is
paused and its watermark stays, so those units are read once it resumes.

Every activity checks the Topics licence and switch again. A model the
organization may not use does not stop the drain: units are read in basic
mode (CONTRACT C3). The workflows import only Temporal and this module's
plain values; everything else is imported inside the activity functions.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    import structlog

logger = structlog.get_logger(__name__)

QUEUE = "tasks_s"
SWEEP_ID = "topics-sweep"
DRAIN_WORKFLOW = "TopicDrainWorkflow"
BATCH = 50
PROJECT_PAGE = 100
LIVE_STATES = ("live", "backfilling")
PAUSED = "paused_credits"
CREDITS = "credits"
LICENSE_CODE = "license"

STEP_TIMEOUT = timedelta(minutes=2)
STEP_RETRY = RetryPolicy(maximum_attempts=3)
CANDIDATES_TIMEOUT = timedelta(minutes=5)
BATCH_TIMEOUT = timedelta(minutes=10)
BATCH_HEARTBEAT = timedelta(minutes=2)
BATCH_RETRY = RetryPolicy(maximum_attempts=3)
DRAIN_RUN_TIMEOUT = timedelta(hours=2)


def drain_workflow_id(project_id) -> str:
    return f"topics-drain-{project_id}"


def batches(unit_ids: list[str], size: int = BATCH) -> list[list[str]]:
    return [unit_ids[i : i + size] for i in range(0, len(unit_ids), size)]


# ─── Gates ───────────────────────────────────────────────────────────────────
def _denied() -> ApplicationError:
    return ApplicationError(
        "Topics isn't available to this organization.",
        LICENSE_CODE,
        type="CapabilityDenied",
        non_retryable=True,
    )


def topics_allowed(organization) -> bool:
    """Whether the organization may use Topics now (licence and switch).
    Raises a retryable error when the entitlement service can't answer."""
    from tfc.ee_gating import (
        ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )
    from tracer.services.topics.gate import enabled_for

    if organization is None:
        return False
    try:
        check_ee_feature(EEFeature.TOPICS, org_id=str(organization.pk))
    except FeatureUnavailable as exc:
        if entitlements_unavailable(exc):
            raise ApplicationError(
                ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE, type="CapabilityUnavailable"
            ) from None
        return False
    return bool(enabled_for(organization))


def require_topics(organization) -> None:
    if not topics_allowed(organization):
        raise _denied()


def _project(project_id):
    from tracer.models.project import Project

    return (
        Project.no_workspace_objects.filter(id=project_id, deleted=False)
        .select_related("organization")
        .first()
    )


def _config(project):
    from tracer.models.topics import TopicConfig

    return TopicConfig.no_workspace_objects.filter(project=project).first()


def _now() -> datetime:
    from django.utils import timezone

    return timezone.now()


# ─── Activity bodies (plain functions, so tests call them directly) ──────────
def _resume_paused(config) -> bool:
    try:
        from ee.agenthub.topics import billing

        return bool(billing.resume_if_allowed(config))
    except Exception:  # noqa: BLE001 - one project never stops the sweep
        logger.exception("topics_resume_failed", project_id=str(config.project_id))
        return False


def run_sweep_projects(input: dict | None = None) -> dict:
    """``{"projects": [{project_id, organization_id}]}``: the projects to
    drain this pass."""
    from tracer.models.topics import TopicConfig

    after = (input or {}).get("after")
    configs = (
        TopicConfig._base_manager.filter(
            deleted=False,
            enabled=True,
            status__in=(*LIVE_STATES, PAUSED),
            project__deleted=False,
        )
        .select_related("project__organization")
        .order_by("project_id")
    )
    allowed: dict[str, bool] = {}
    projects = []
    if after:
        configs = configs.filter(project_id__gt=after)
    page = list(configs[: PROJECT_PAGE + 1])
    for config in page[:PROJECT_PAGE]:
        organization = config.project.organization
        key = str(organization.pk) if organization is not None else ""
        if key not in allowed:
            try:
                allowed[key] = topics_allowed(organization)
            except ApplicationError:
                # The entitlement service can't answer: try again next pass.
                allowed[key] = False
        if allowed[key]:
            if config.status == PAUSED and (
                config.paused_reason != CREDITS or not _resume_paused(config)
            ):
                continue
            projects.append(
                {"project_id": str(config.project_id), "organization_id": key}
            )
    result: dict = {"projects": projects}
    if len(page) > PROJECT_PAGE:
        result["after"] = str(page[PROJECT_PAGE - 1].project_id)
    return result


def _scheduled_project(input):
    """A delayed workflow must not cross an organization boundary."""
    project = _project(input["project_id"])
    expected = input.get("organization_id")
    if project and expected and str(project.organization_id) != str(expected):
        return None
    return project


def run_sweep_candidates(input: dict) -> dict:
    """``{"unit_ids", "watermark"}``: the project's units to read now, and
    how far the watermark moves once they are read. A scan cut short gives
    no watermark: the rest of the window is read on a later pass."""
    from tracer.services.topics import sweep

    project = _scheduled_project(input)
    if project is None:
        return {"unit_ids": [], "watermark": None}
    require_topics(project.organization)
    config = _config(project)
    if config is None or not config.enabled or config.status not in LIVE_STATES:
        return {"unit_ids": [], "watermark": None}
    # A paid first sort owns its budget until it has finished.
    if config.status == "backfilling" and not config.basic_only:
        return {"unit_ids": [], "watermark": None}
    now = _now()
    hi = now - timedelta(seconds=int(config.readiness_s or 0))
    unit_ids, complete = sweep.scan(config, now)
    result: dict = {
        "unit_ids": unit_ids,
        "watermark": hi.isoformat() if complete else None,
    }
    if unit_ids:
        from tracer.models.topics import TopicTaxonomyVersion

        # Projects may opt in before their first session. The first
        # eligible batch must create real topics, not orphaned facts.
        if (
            config.status == "live"
            and not TopicTaxonomyVersion.no_workspace_objects.filter(
                project=project
            ).exists()
        ):
            result["bootstrap"] = True
    return result


def run_drain_batch(input: dict) -> dict:
    from ee.agenthub.topics.drain import drain_units

    project = _scheduled_project(input)
    if project is None:
        return {
            "read": 0,
            "summarised": 0,
            "basic": 0,
            "failed": 0,
            "billed_credits": 0.0,
            "paused": False,
        }
    require_topics(project.organization)
    return drain_units(
        str(project.pk),
        list(input.get("unit_ids") or []),
        reason=input.get("reason") or "live",
        lenses=input.get("lenses") or None,
    )


def run_advance_watermark(input: dict) -> dict:
    from tracer.services.topics import sweep

    watermark = input.get("watermark")
    project = _scheduled_project(input)
    if project is None or not watermark:
        return {"advanced": False}
    config = _config(project)
    if config is None or not config.enabled or config.status not in LIVE_STATES:
        return {"advanced": False}
    require_topics(project.organization)
    to = datetime.fromisoformat(str(watermark))
    if config.last_swept_at and config.last_swept_at >= to:
        return {"advanced": False}
    return {"advanced": sweep.advance_watermark(config, to)}


def run_mark_paused(input: dict) -> dict:
    """Pauses a project whose credits ran out (Topics turned off meanwhile
    stays off)."""
    from tracer.models.topics import TopicConfig

    project = _scheduled_project(input)
    config = _config(project) if project is not None else None
    if config is None:
        return {"paused": False}
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        TopicConfig._base_manager.filter(pk=config.pk).exclude(status="off").update(
            status=PAUSED, paused_reason=CREDITS
        )
    else:
        billing.pause_for_credits(config)
    return {"paused": True}


# ─── Activities ──────────────────────────────────────────────────────────────
async def _in_thread(fn, *args) -> dict:
    from tfc.temporal.topics.activities import _in_thread as frozen_in_thread

    # Every run_* function this module hands over returns a dict.
    result: dict = await frozen_in_thread(fn, *args)
    return result


async def _guarded(name: str, fn, *args) -> dict:
    try:
        return await _in_thread(fn, *args)
    except ApplicationError:
        raise
    except Exception as exc:
        logger.exception("topics_drain_activity_failed", activity=name)
        raise ApplicationError(
            "Topics couldn't read sessions.", type="TopicsDrainError"
        ) from exc


@activity.defn
async def topics_sweep_projects(input: dict) -> dict:
    return await _guarded("topics_sweep_projects", run_sweep_projects, input)


@activity.defn
async def topics_sweep_candidates(input: dict) -> dict:
    return await _guarded("topics_sweep_candidates", run_sweep_candidates, input)


@activity.defn
async def topics_drain_batch(input: dict) -> dict:
    return await _guarded("topics_drain_batch", run_drain_batch, input)


@activity.defn
async def topics_advance_watermark(input: dict) -> dict:
    return await _guarded("topics_advance_watermark", run_advance_watermark, input)


@activity.defn
async def topics_mark_paused(input: dict) -> dict:
    return await _guarded("topics_mark_paused", run_mark_paused, input)


# ─── Workflows ───────────────────────────────────────────────────────────────
@workflow.defn(name="TopicSweepWorkflow")
class TopicSweepWorkflow:
    @workflow.run
    async def run(self, input: dict | None = None) -> dict:
        found = await workflow.execute_activity(
            "topics_sweep_projects",
            input or {},
            start_to_close_timeout=STEP_TIMEOUT,
            retry_policy=STEP_RETRY,
        )
        started, running = [], []
        for project in (found or {}).get("projects") or []:
            project_id = project["project_id"]
            try:
                await workflow.start_child_workflow(
                    DRAIN_WORKFLOW,
                    {
                        "project_id": project_id,
                        "organization_id": project.get("organization_id"),
                    },
                    id=drain_workflow_id(project_id),
                    task_queue=QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                    execution_timeout=DRAIN_RUN_TIMEOUT,
                )
            except WorkflowAlreadyStartedError:
                # One drain per project: the running one goes on.
                running.append(project_id)
                continue
            started.append(project_id)
        if (found or {}).get("after"):
            # Bound child fanout, history and payload for every run.
            workflow.continue_as_new({"after": found["after"]})
        return {"started": started, "running": running}


@workflow.defn(name="TopicDrainWorkflow")
class TopicDrainWorkflow:
    @workflow.run
    async def run(self, input: dict) -> dict:
        project_id = input["project_id"]
        scope = {
            "project_id": project_id,
            "organization_id": input.get("organization_id"),
        }
        found = await workflow.execute_activity(
            "topics_sweep_candidates",
            scope,
            start_to_close_timeout=CANDIDATES_TIMEOUT,
            retry_policy=STEP_RETRY,
        )
        unit_ids = list((found or {}).get("unit_ids") or [])
        watermark = (found or {}).get("watermark")
        totals = {
            "read": 0,
            "summarised": 0,
            "basic": 0,
            "failed": 0,
            "billed_credits": 0.0,
        }
        if (found or {}).get("bootstrap"):
            initial = await workflow.execute_activity(
                "topics_enable_discover",
                {**scope, "initial_ids": unit_ids[:500]},
                heartbeat_timeout=BATCH_HEARTBEAT,
                start_to_close_timeout=timedelta(minutes=60),
                retry_policy=BATCH_RETRY,
            )
            if initial.get("paused") or initial.get("stopped"):
                return {
                    **totals,
                    "status": "paused" if initial.get("paused") else "stopped",
                }
            seeded = int(initial.get("sampled") or 0)
            totals["read"] = seeded
            unit_ids = unit_ids[seeded:]
        for chunk in batches(unit_ids):
            result = await workflow.execute_activity(
                "topics_drain_batch",
                {
                    **scope,
                    "unit_ids": chunk,
                    "reason": "live",
                    "lenses": None,
                },
                start_to_close_timeout=BATCH_TIMEOUT,
                heartbeat_timeout=BATCH_HEARTBEAT,
                retry_policy=BATCH_RETRY,
            )
            result = result or {}
            for key in totals:
                totals[key] += result.get(key) or 0
            if result.get("paused"):
                await workflow.execute_activity(
                    "topics_mark_paused",
                    scope,
                    start_to_close_timeout=STEP_TIMEOUT,
                    retry_policy=STEP_RETRY,
                )
                return {**totals, "status": "paused", "units": len(unit_ids)}
        if totals["failed"]:
            # Leave the previous watermark intact. Persisted units are
            # de-duplicated, so a subsequent sweep retries only the gaps.
            return {**totals, "status": "retry", "units": len(found["unit_ids"])}
        if watermark:
            await workflow.execute_activity(
                "topics_advance_watermark",
                {**scope, "watermark": watermark},
                start_to_close_timeout=STEP_TIMEOUT,
                retry_policy=STEP_RETRY,
            )
        return {**totals, "status": "done", "units": len(found["unit_ids"])}
