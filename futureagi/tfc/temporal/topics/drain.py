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
succeeded moves the project's watermark: no further than the first unit left
for a later pass, so that unit is found again and holds back only what came
after it. A project whose credits run out is paused and its watermark stays,
so those units of the last two days (``sweep.MAX_BACKLOG``) are read once it
resumes. A few candidates wait up to HOLD for more to be sorted together
(``_holds``).

After a pass that finished, the drain starts ``TopicWarmExploreWorkflow``
(id ``topics-warm-explore-{project_id}``) and returns without waiting for
it, so the next pass is never held up. It works out the landing's "Who is
hit hardest" ahead (``topics_warm_explore``, ``hurt_snapshot``). The
candidates step says whether one is due: a live project, Explore on for its
organization, a landing read in the last 7 days and no warm in the last 5
minutes. Anything else starts nothing. A warm still running is left to go
on, and one that fails leaves the read on request.

Every activity checks the Topics licence and switch again. A model the
organization may not use does not stop the drain: units are read in basic
mode (CONTRACT C3). The workflows import only Temporal and this module's
plain values; everything else is imported inside the activity functions.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    WorkflowAlreadyStartedError,
)

with workflow.unsafe.imports_passed_through():
    import structlog

logger = structlog.get_logger(__name__)

QUEUE = "tasks_s"
SWEEP_ID = "topics-sweep"
BATCH = 50
PROJECT_PAGE = 100
LIVE_STATES = ("live", "backfilling")
PAUSED = "paused_credits"
CREDITS = "credits"
LICENSE_CODE = "license"
# As many units as the model sorts in one question (``choose.BATCH``), and how
# long fewer wait for more.
QUESTION = 25
HOLD = timedelta(minutes=5)

STEP_TIMEOUT = timedelta(minutes=2)
STEP_RETRY = RetryPolicy(maximum_attempts=3)
# How long of its step a pass may end nightly runs that died (``_end_dead_nights``).
END_NIGHTS_S = 30
CANDIDATES_TIMEOUT = timedelta(minutes=5)
BATCH_TIMEOUT = timedelta(minutes=10)
BATCH_HEARTBEAT = timedelta(minutes=2)
BATCH_RETRY = RetryPolicy(maximum_attempts=3)
DRAIN_RUN_TIMEOUT = timedelta(hours=2)
# Who is hit hardest worked out ahead after a finished pass. Drains already
# running replay without it; removing it later needs deprecate_patch first.
WARM_PATCH = "topics-drain-warm-explore-v1"
# The warm's one step; hurt_snapshot.WARM_DEADLINE_S stays well inside it.
WARM_TIMEOUT = timedelta(minutes=5)
WARM_RETRY = RetryPolicy(maximum_attempts=1)
WARM_RUN_TIMEOUT = timedelta(minutes=10)
LIVE = "live"


def drain_workflow_id(project_id) -> str:
    return f"topics-drain-{project_id}"


def warm_workflow_id(project_id) -> str:
    return f"topics-warm-explore-{project_id}"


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


def _send_unsent_charges() -> None:
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return
    try:
        billing.send_unsent()
    except Exception:  # noqa: BLE001 - a charge not sent never stops the sweep
        logger.exception("topics_unsent_charges_failed")


def _end_dead_nights(project_ids: list[str]) -> None:
    """Ends the nightly runs that nobody says any more are under way
    (``night.left_behind``), so that the topics they made are seen: the
    workflow was ended from outside, or its next step waits for its turn. That
    step begins the run anew. The sessions they sorted are moved first, for
    END_NIGHTS_S of the pass at most: the next one goes on from there."""
    from time import monotonic

    from tracer.services.topics import night

    until = monotonic() + END_NIGHTS_S
    try:
        dead = night.left_behind(project_ids)
    except Exception:  # noqa: BLE001 - the next pass tries again
        logger.exception("topics_night_unread")
        return
    for project_id in dead:
        if monotonic() >= until:
            break
        try:
            night.end_dead(project_id, until - monotonic())
        except night.UnderWay:
            # Its next step has come meanwhile, and ends it.
            continue
        except Exception:  # noqa: BLE001 - one never keeps the pass from the others
            logger.exception("topics_night_unended", project_id=str(project_id))


def run_sweep_projects(input: dict | None = None) -> dict:
    """``{"projects": [{project_id, organization_id}]}``: the projects to
    drain this pass. Its first page also sends the charges an interrupted
    batch left behind (``billing.send_unsent``). Each page shows the topics
    its projects' nightly runs left out of sight (``_end_dead_nights``)."""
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
    _end_dead_nights([project["project_id"] for project in projects])
    result: dict = {"projects": projects}
    if len(page) > PROJECT_PAGE:
        result["after"] = str(page[PROJECT_PAGE - 1].project_id)
    if not after:
        _send_unsent_charges()
    return result


def _scheduled_project(input):
    """A delayed workflow must not cross an organization boundary."""
    project = _project(input["project_id"])
    expected = input.get("organization_id")
    if project and expected and str(project.organization_id) != str(expected):
        return None
    return project


def _with_unread(config, unit_ids: list[str], now: datetime) -> list[str]:
    """The scan's units with those whose last reading failed and that may be
    tried again now, a batch at most, first; one still waiting for its next
    try is left out."""
    from tracer.services.topics import unread

    again = unread.due(config, now, BATCH)
    later = unread.waiting(config, now).union(again)
    return [*again, *(u for u in unit_ids if u not in later)]


def _holds(config, units: int, hi: datetime) -> bool:
    """Whether a pass leaves its ``units`` for the next one. Each question that
    sorts sessions sends the lens's whole topic list, so one asked for a
    single session costs about as much as one for several of them. Fewer than
    QUESTION wait for more until the watermark is HOLD behind, and never
    longer than the project waits for a unit to end. Without a model nothing
    is asked."""
    if config.basic_only or config.last_swept_at is None or units >= QUESTION:
        return False
    longest = min(HOLD, timedelta(seconds=int(config.readiness_s or 0)))
    return bool(hi - config.last_swept_at < longest)


def run_sweep_candidates(input: dict) -> dict:
    """``{"unit_ids", "watermark"}``: the project's units to read now, and
    how far the watermark moves once they are read. A scan cut short, or one
    whose few units wait for more (``_holds``), gives no watermark: the rest
    of the window is read on a later pass. The units whose last reading failed
    come with them (``_with_unread``). ``"warm": True`` is added when a
    finished pass should start a warm (``_warm_due``).
    """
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
    unit_ids = _with_unread(config, unit_ids, now)
    first = False
    if unit_ids:
        from tracer.models.topics import TopicTaxonomyVersion

        # Projects may opt in before their first session. The first
        # eligible batch must create real topics, not orphaned facts.
        first = (
            config.status == "live"
            and not TopicTaxonomyVersion.no_workspace_objects.filter(
                project=project
            ).exists()
        )
        if not first and _holds(config, len(unit_ids), hi):
            unit_ids, complete = [], False
    result: dict = {
        "unit_ids": unit_ids,
        "watermark": hi.isoformat() if complete else None,
    }
    if first:
        result["bootstrap"] = True
    # Decided here, in a step every pass runs anyway, so a project that will
    # not be warmed starts nothing once its pass is done. The same warm
    # reads the maps and All projects ahead (``warm``).
    if _warm_due(project, config) or _ahead_due(project, config):
        result["warm"] = True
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
    result = drain_units(
        str(project.pk),
        list(input.get("unit_ids") or []),
        reason=input.get("reason") or "live",
        lenses=input.get("lenses") or None,
    )
    if noted := result.get("noted"):
        # They are tried again from the note (``_with_unread``), so only the
        # other failures hold the watermark.
        result = {**result, "failed": result["failed"] - noted}
    return result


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


def _warm_due(project, config) -> bool:
    """Whether the landing's Who is hit hardest should be worked out ahead
    now: a live project whose organization has Explore on, whose landing was
    read in the last 7 days and that was not warmed in the last 5 minutes
    (``hurt_snapshot.warm_due``). Cheapest first: self-hosted, Explore off is
    a setting and nothing else is read; hosted, the flag is asked only for a
    landing read lately, and at most every 5 minutes while it is off. Never
    raises: the drain never stops for it."""
    from tracer.services.topics.explore import hurt_snapshot
    from tracer.services.topics_bridge import gate as explore

    if config is None or not config.enabled or config.status != LIVE:
        return False
    organization = project.organization
    try:
        # Self-hosted, the switch is a setting: read it before the cache.
        if not explore.hosted() and not explore.enabled_for(organization):
            return False
        if not hurt_snapshot.warm_due(project.pk):
            return False
        if explore.enabled_for(organization):
            return True
        # Hosted with the flag off: not asked again for 5 minutes.
        hurt_snapshot.note_warmed(project.pk, _now())
        return False
    except Exception:  # noqa: BLE001 - only the warm is skipped
        logger.warning(
            "topics_warm_check_failed", project_id=str(project.pk), exc_info=True
        )
        return False


def run_warm_explore(input: dict) -> dict:
    """``{"warmed"}``: the copies of the landing's Who is hit hardest worked
    out ahead (``hurt_snapshot``), and the reads ahead of every grouping's
    map build and of All projects for the hour (``warm``). None for a
    project that is not live, whose organization may not use Topics, whose
    landing (and All projects) was not read in the last 7 days, or that was
    warmed in the last 5 minutes; Who is hit hardest needs Explore on too.
    Each is checked again, since the pass may have taken a while."""
    from tracer.services.topics.explore import hurt_snapshot

    project = _scheduled_project(input)
    if project is None:
        return {"warmed": 0}
    config = _config(project)
    explore_due = _warm_due(project, config)
    ahead_due = _ahead_due(project, config)
    if not (explore_due or ahead_due) or not topics_allowed(project.organization):
        return {"warmed": 0}
    import time

    now = _now()
    started = time.monotonic()
    warmed = hurt_snapshot.warm_project(project, config, now) if explore_due else 0
    if explore_due:
        # The landing's other Explore views, in what is left of the same
        # deadline; kept as the views' own answers, not counted here.
        from tracer.services.topics.explore import ahead

        ahead.warm(
            project,
            config,
            now,
            deadline=started + hurt_snapshot.WARM_DEADLINE_S,
        )
    if ahead_due:
        from tracer.services.topics import warm

        warmed += warm.warm_ahead(project, config, now)
    return {"warmed": warmed}


def _ahead_due(project, config) -> bool:
    """Whether the project's map builds or its organization's All projects
    should be read ahead now (``tracer.services.topics.warm``). Never
    raises."""
    from tracer.services.topics import warm

    if config is None or not config.enabled or config.status != LIVE:
        return False
    return warm.due(project, config)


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


@activity.defn
async def topics_warm_explore(input: dict) -> dict:
    return await _guarded("topics_warm_explore", run_warm_explore, input)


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
                    TopicDrainWorkflow.run,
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


@workflow.defn(name="TopicWarmExploreWorkflow")
class TopicWarmExploreWorkflow:
    """Works the landing's Who is hit hardest out ahead for one project,
    apart from its drain, so the drain's id is free for the next pass."""

    @workflow.run
    async def run(self, input: dict) -> dict:
        try:
            result = await workflow.execute_activity(
                "topics_warm_explore",
                input,
                start_to_close_timeout=WARM_TIMEOUT,
                retry_policy=WARM_RETRY,
            )
        except ActivityError:
            # Who is hit hardest is then read on request, as before.
            return {"warmed": 0, "status": "failed"}
        return {"warmed": int((result or {}).get("warmed") or 0), "status": "done"}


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
        waits_from = []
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
            if result.get("failed") or "waits_from" in result:
                waits_from.append(result.get("waits_from"))
        if watermark and waits_from:
            # Units left for a later pass: the next sweep starts at the first
            # of them (stored units are de-duplicated), or where this one did
            # when that is not known.
            watermark = (
                min(watermark, *waits_from, key=datetime.fromisoformat)
                if all(waits_from)
                else None
            )
        if watermark:
            await workflow.execute_activity(
                "topics_advance_watermark",
                {**scope, "watermark": watermark},
                start_to_close_timeout=STEP_TIMEOUT,
                retry_policy=STEP_RETRY,
            )
        if totals["failed"]:
            return {**totals, "status": "retry", "units": len(found["unit_ids"])}
        if (found or {}).get("warm") and workflow.patched(WARM_PATCH):
            try:
                # Only its start is awaited, never its end: the warm goes on
                # by itself and this drain ends now, so the sweep's next pass
                # is not held up while it runs.
                await workflow.start_child_workflow(
                    TopicWarmExploreWorkflow.run,
                    scope,
                    id=warm_workflow_id(project_id),
                    task_queue=QUEUE,
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                    execution_timeout=WARM_RUN_TIMEOUT,
                )
            except WorkflowAlreadyStartedError:
                # The last warm is still running; it goes on.
                pass
        return {**totals, "status": "done", "units": len(found["unit_ids"])}
