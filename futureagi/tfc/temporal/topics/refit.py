"""The nightly Topics refit, per project (C5).

``TopicRefitWorkflow`` (id ``topics-refit-{project_id}``, queue ``tasks_xl``)
plans the night's work, refits each lens and looks for possible new topics
in it, then records the refit and starts the map layout when the map is on:

1. ``topics_refit_plan``: the gates (licence, the Topics switch, a live
   status) and the lenses. A model-gate denial does not stop the night: new
   topics are then named from their words instead of by the model.
2. per lens, ``topics_refit_lens`` then, except for the map-only lens,
   ``topics_emerging_lens``. From the first of them that runs, not while it
   waits for its turn, the project's pages stay as they are
   (``tracer.services.topics.night``); a night that goes on for longer than 45
   minutes has them built anew once every time that has passed.
3. ``topics_refit_end``, however the lenses went: the topics the night made
   appear, the sessions it sorted go to their topics, and then the pages follow,
   all together. Hand-overs are marked then.
4. ``topics_refit_finish``: ``last_refit_at``, then one layout per lens when
   the map is on.

The schedule ``refit-topics-nightly`` fires ``topics_refit_nightly``, which
starts one workflow per project whose Topics is on.
"""

from __future__ import annotations

import inspect
from datetime import timedelta
from types import ModuleType

import structlog
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)

QUEUE = "tasks_xl"
MAP_ONLY_LENS = "did"
RUNNING_STATUSES = ("live", "backfilling", "paused_credits")
BUILTIN_LENS_IDS = ("want", "short", "feel")
LICENSE_SKIP = "license"
OFF_SKIP = "off"
NOT_LIVE_SKIP = "not_live"
MISSING_SKIP = "missing"
# The step that ends the night (``topics_refit_end``), which moves what the
# night sorted first, and how long of its END_TIMEOUT it may count hours then.
NIGHT_PATCH = "topics-refit-ends-the-night-v1"
END_TIMEOUT = timedelta(minutes=20)
COUNT_HOURS_S = 300
PLAN_TIMEOUT = timedelta(minutes=2)
LENS_TIMEOUT = timedelta(minutes=30)
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
# Finish stamps the refit and starts the layouts: quick, yet under load it
# waits for a database connection, and two minutes cancelled every attempt.
# It heartbeats while it runs, so a lost worker is still noticed in two.
FINISH_TIMEOUT = timedelta(minutes=10)
FINISH_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=5,
    backoff_coefficient=2.0,
)
# How often one step plans a lens whose topics change while it plans. Another
# lens refitted tonight can move the project to a new embedding model, and
# until this one has centroids in it too, no new unit is placed in it.
REFIT_TRIES = 3
PLAN_RETRY = RetryPolicy(maximum_attempts=3)
LENS_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=2,
)
_EE_MODULES = frozenset(
    {
        "ee",
        "ee.agenthub",
        "ee.agenthub.topics",
        "ee.agenthub.topics.refit",
        "ee.agenthub.topics.grow",
        "ee.agenthub.topics.emerging",
    }
)


# ─── Plan helpers (plain functions, so tests call them directly) ─────────────
def gates(organization_id) -> str | None:
    """None when the organization may run the night; the skip reason when
    its licence refuses Topics. An entitlement service that can't answer is
    retried, not taken for a refusal."""
    from tfc.ee_gating import (
        ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE,
        EEFeature,
        FeatureUnavailable,
        check_ee_feature,
        entitlements_unavailable,
    )

    try:
        check_ee_feature(EEFeature.TOPICS, org_id=str(organization_id))
    except FeatureUnavailable as exc:
        if entitlements_unavailable(exc):
            raise ApplicationError(
                ENTITLEMENT_CHECK_UNAVAILABLE_MESSAGE, type="CapabilityUnavailable"
            ) from None
        return LICENSE_SKIP
    return None


def _organization(organization_id):
    from accounts.models.organization import Organization

    return Organization.objects.filter(id=organization_id).first()


def _switched_on(organization) -> bool:
    from tracer.services.topics.gate import enabled_for

    return enabled_for(organization)


def _map_on(organization) -> bool:
    try:
        from tracer.services.topics.map_gate import map_enabled
    except ImportError:
        return False
    try:
        return bool(map_enabled(organization))
    except Exception:  # noqa: BLE001 - a flag call that fails reads as off
        logger.exception("topics_refit_map_flag_unavailable")
        return False


def _model_allowed(organization_id) -> bool:
    from tfc.ee_gates import insights_turing_denied

    return not insights_turing_denied(organization_id)


def enabled_lens_ids(lenses) -> list[str]:
    """The ids of a config's lenses that are on: a bare id, or an entry
    whose ``enabled`` is not false. The built-in three when none are saved."""
    entries = lenses or list(BUILTIN_LENS_IDS)
    ids = []
    for entry in entries:
        if isinstance(entry, dict):
            if entry.get("enabled") is False or not entry.get("id"):
                continue
            ids.append(str(entry["id"]))
        elif entry:
            ids.append(str(entry))
    return [i for i in dict.fromkeys(ids) if i != MAP_ONLY_LENS]


def plan(project_id, organization_id) -> dict:
    """What tonight's refit of one project does, or ``{"skip": reason}``."""
    from tracer.models.topics import TopicConfig

    refused = gates(organization_id)
    if refused:
        return {"skip": refused}
    organization = _organization(organization_id)
    if organization is None:
        return {"skip": MISSING_SKIP}
    if not _switched_on(organization):
        return {"skip": OFF_SKIP}
    config = TopicConfig.no_workspace_objects.filter(
        project_id=project_id,
        project__organization_id=organization_id,
        project__deleted=False,
    ).first()
    if config is None or not config.enabled or config.status not in RUNNING_STATUSES:
        return {"skip": NOT_LIVE_SKIP}
    lenses = enabled_lens_ids(config.lenses)
    map_on = _map_on(organization)
    every = lenses + ([MAP_ONLY_LENS] if map_on else [])
    return {
        "lenses": every,
        "emerging_lenses": list(lenses),
        "layout_lenses": list(every) if map_on else [],
        "model_allowed": not config.basic_only and _model_allowed(organization_id),
    }


def _ee(module: str):
    """``ee.agenthub.topics.<module>`` (refit, grow or emerging). A missing
    optional package on an OSS build is a refusal; any other import failure is
    a fault."""
    loaded: ModuleType
    try:
        if module == "refit":
            from ee.agenthub.topics import refit as loaded
        elif module == "grow":
            from ee.agenthub.topics import grow as loaded
        else:
            from ee.agenthub.topics import emerging as loaded
    except ModuleNotFoundError as exc:
        if exc.name in _EE_MODULES:
            raise ApplicationError(
                "Topics isn't available in this build.",
                LICENSE_SKIP,
                type="CapabilityDenied",
                non_retryable=True,
            ) from None
        raise
    return loaded


def recheck(project_id) -> tuple[str | None, str | None]:
    """(organization id, skip reason) for a step of a running night: every
    step checks the licence, the Topics switch and the project's status
    again, since the night is long and either may change during it."""
    from tracer.models.project import Project
    from tracer.models.topics import TopicConfig

    found = (
        Project.no_workspace_objects.filter(id=project_id)
        .values_list("organization_id", flat=True)
        .first()
    )
    if found is None:
        return None, MISSING_SKIP
    organization_id = str(found)
    refused = gates(organization_id)
    if refused:
        return organization_id, refused
    organization = _organization(organization_id)
    if organization is None:
        return organization_id, MISSING_SKIP
    if not _switched_on(organization):
        return organization_id, OFF_SKIP
    config = TopicConfig.no_workspace_objects.filter(
        project_id=project_id,
        project__organization_id=organization_id,
        project__deleted=False,
    ).first()
    if config is None or not config.enabled or config.status not in RUNNING_STATUSES:
        return organization_id, NOT_LIVE_SKIP
    return organization_id, None


def _step_of_the_night(project_id):
    """The context a step that writes runs in (``night.running``): the
    project's pages stay as they are for it. What a night left behind that was
    not ended is ended first: one that died, or this one, when the step waited
    so long for its turn that nobody said any more that it is under way."""
    from tracer.services.topics import night

    if night.left_behind([project_id]):
        end_night(project_id)
    return night.running(project_id, LENS_TIMEOUT.total_seconds())


def run_refit_lens(project_id, lens: str) -> dict:
    """The refit, then the topics the lens lacks (``grow``), so what is left
    unsorted is all the suggestions that follow look at. Both share the
    LENS_TIMEOUT that began with this step. The lens is refitted again from
    its topics as they are now when a person's change to them left the refit
    out, at most ``REFIT_TRIES`` times in all. After the last, the next night
    refits it."""
    from time import monotonic

    began = monotonic()
    organization_id, skip = recheck(project_id)
    if skip:
        return {"skipped": skip}
    refitted: dict = {}
    with _step_of_the_night(project_id):
        for tried in range(REFIT_TRIES):
            if tried:
                organization_id, skip = recheck(project_id)
                if skip:
                    return {"skipped": skip}
            refitted = _ee("refit").refit(project_id, lens)
            if not refitted.get("skipped"):
                break
        allowed = _model_allowed(organization_id)
        grown = _ee("grow").grow(project_id, lens, model_allowed=allowed, began=began)
    return {**refitted, "grown": grown}


def run_emerging_lens(project_id, lens: str) -> dict:
    organization_id, skip = recheck(project_id)
    if skip:
        return {"items": 0, "skipped": skip}
    # A model-gate denial names new topics from their words; it never stops
    # the night (CONTRACT §2.3).
    allowed = _model_allowed(organization_id)
    with _step_of_the_night(project_id):
        items = _ee("emerging").find_emerging(project_id, lens, model_allowed=allowed)
    return {"items": len(items)}


def end_night(project_id) -> dict:
    """The topics the night made come in sight, the sessions it sorted go to
    their topics (``night.settle``) and the hours they are in are counted
    (``_count_hours``), while the pages still are as they were; then those
    follow (``night.end``). A step that is tried again goes on where the last
    one stopped."""
    from tracer.services.topics import night

    with night.ending(project_id, END_TIMEOUT.total_seconds()):
        night.settle(project_id)
        handoffs = _handoffs(project_id)
        _count_hours(project_id)
        return {"topics": night.end(project_id, handoffs)}


def _handoffs(project_id) -> list[str]:
    """The topics the night finds to be hand-overs (``refit.handoffs_of``), in
    every grouping it refits. Worked out now, not kept from the steps before:
    it is right however long the night took, and whatever became of them. A
    fault leaves them to the next night: this one is to end."""
    from tracer.models.topics import TopicConfig

    try:
        _, skip = recheck(project_id)
        if skip:
            return []
        saved = TopicConfig.no_workspace_objects.filter(project_id=project_id)
        lenses = enabled_lens_ids(saved.values_list("lenses", flat=True).first())
        found: list[str] = _ee("refit").handoffs_of(
            project_id, [*lenses, MAP_ONLY_LENS]
        )
        return found
    except Exception:  # noqa: BLE001
        logger.exception("topics_refit_handoffs_unread", project_id=str(project_id))
        return []


def _count_hours(project_id) -> None:
    """Recounts the hours the night changed (``hour_counts.roll_up``), for
    COUNT_HOURS_S at most. All pages are built again once it is over: read from
    the sessions of two weeks instead of their counts, together, they kept a
    large project's database busy for minutes. Nothing without a night that is
    still to be ended."""
    from time import monotonic, sleep

    from tracer.services.topics import hour_counts, night

    if night.mark_of(project_id) is None:
        return
    until = monotonic() + COUNT_HOURS_S
    try:
        while (left := until - monotonic()) > 0:
            done = hour_counts.roll_up(project_id, seconds=left)
            if done["left"] not in ("busy", "writers"):
                break
            # The scheduled pass has them, or a transaction is not over.
            sleep(min(5.0, left))
    except Exception:  # noqa: BLE001 - the pages read them from the sessions
        logger.exception("topics_refit_hours_uncounted", project_id=str(project_id))


def _awaited_sync(started):
    if not inspect.isawaitable(started):
        return started
    from asgiref.sync import async_to_sync

    async def wait():
        return await started

    return async_to_sync(wait)()


def finish(project_id, organization_id, layout_lenses) -> dict:
    """Records the refit and starts a full layout per lens; a layout that
    can't start is logged and the rest go on."""
    from django.utils import timezone

    from tracer.models.topics import TopicConfig

    started: list[str] = []
    checked_org, skip = recheck(project_id)
    if skip or str(checked_org) != str(organization_id):
        return {"layouts": started, "skipped": skip or MISSING_SKIP}
    TopicConfig.no_workspace_objects.filter(project_id=project_id).update(
        last_refit_at=timezone.now()
    )
    if not layout_lenses:
        return {"layouts": started}
    try:
        from tfc.temporal.topics.starters import start_layout
    except ImportError:
        logger.info("topics_refit_layout_unavailable", project_id=str(project_id))
        return {"layouts": started}
    for lens in layout_lenses:
        try:
            _awaited_sync(
                start_layout(
                    str(project_id), str(organization_id), lens, place_only=False
                )
            )
            started.append(lens)
        except Exception:  # noqa: BLE001 - one lens's layout never stops the rest
            logger.exception(
                "topics_refit_layout_failed", project_id=str(project_id), lens=lens
            )
    return {"layouts": started}


# ─── Activities ──────────────────────────────────────────────────────────────
async def _in_thread(fn, *args) -> dict:
    from tfc.temporal.topics.activities import _in_thread as frozen_in_thread

    # Every step run here (plan, the lens steps, finish) returns a dict.
    done: dict = await frozen_in_thread(fn, *args)
    return done


@activity.defn
async def topics_refit_plan(input: dict) -> dict:
    return await _in_thread(plan, input["project_id"], input["organization_id"])


@activity.defn
async def topics_refit_lens(input: dict) -> dict:
    return await _in_thread(run_refit_lens, input["project_id"], input["lens"])


@activity.defn
async def topics_emerging_lens(input: dict) -> dict:
    return await _in_thread(run_emerging_lens, input["project_id"], input["lens"])


@activity.defn
async def topics_refit_end(input: dict) -> dict:
    return await _in_thread(end_night, input["project_id"])


@activity.defn
async def topics_refit_finish(input: dict) -> dict:
    return await _in_thread(
        finish,
        input["project_id"],
        input["organization_id"],
        list(input.get("layout_lenses") or []),
    )


# ─── Workflow ────────────────────────────────────────────────────────────────
def _ends_the_night() -> bool:
    """Whether this run ends its night with a step of its own: one that began
    before there was one replays without it."""
    return not workflow.in_workflow() or workflow.patched(NIGHT_PATCH)


@workflow.defn
class TopicRefitWorkflow:
    @workflow.run
    async def run(self, input: dict) -> dict:
        planned = await workflow.execute_activity(
            "topics_refit_plan",
            input,
            start_to_close_timeout=PLAN_TIMEOUT,
            retry_policy=PLAN_RETRY,
        )
        if planned.get("skip"):
            return {}
        try:
            results = await self._lenses(input, planned)
        finally:
            # Also when a lens failed: what the others found appears now, and
            # the pages are not held until the mark lapses.
            if _ends_the_night():
                await workflow.execute_activity(
                    "topics_refit_end",
                    {"project_id": input["project_id"]},
                    start_to_close_timeout=END_TIMEOUT,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=FINISH_RETRY,
                )
        await workflow.execute_activity(
            "topics_refit_finish",
            {
                "project_id": input["project_id"],
                "organization_id": input["organization_id"],
                "layout_lenses": list(planned.get("layout_lenses") or []),
            },
            start_to_close_timeout=FINISH_TIMEOUT,
            heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=FINISH_RETRY,
        )
        return results

    async def _lenses(self, input: dict, planned: dict) -> dict:
        """Refits each lens and looks for possible new topics in it."""
        results: dict = {}
        emerging = set(planned.get("emerging_lenses") or [])
        for lens in planned.get("lenses") or []:
            step = {"project_id": input["project_id"], "lens": lens}
            refitted = await workflow.execute_activity(
                "topics_refit_lens",
                step,
                start_to_close_timeout=LENS_TIMEOUT,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=LENS_RETRY,
            )
            outcome = dict(refitted or {})
            outcome["items"] = 0
            if lens in emerging:
                found = await workflow.execute_activity(
                    "topics_emerging_lens",
                    step,
                    start_to_close_timeout=LENS_TIMEOUT,
                    heartbeat_timeout=HEARTBEAT_TIMEOUT,
                    retry_policy=LENS_RETRY,
                )
                outcome["items"] = int((found or {}).get("items") or 0)
            results[lens] = outcome
        return results


# ─── The schedule's entry point ──────────────────────────────────────────────
def nightly() -> int:
    """Starts one refit per project whose Topics is running and whose
    organization may run it; returns how many started. One project's
    failure is logged and the rest go on."""
    from tracer.models.topics import TopicConfig

    try:
        from tfc.temporal.topics.starters import start_refit
    except ImportError:
        logger.info("topics_refit_nightly_unavailable")
        return 0
    configs = (
        TopicConfig.no_workspace_objects.filter(
            enabled=True, status__in=RUNNING_STATUSES, project__deleted=False
        )
        .select_related("project")
        .order_by("created_at")
    )
    allowed: dict[str, bool] = {}
    started = 0
    for config in configs.iterator(chunk_size=200):
        project = config.project
        organization_id = str(project.organization_id)
        try:
            if organization_id not in allowed:
                organization = _organization(organization_id)
                allowed[organization_id] = (
                    organization is not None
                    and gates(organization_id) is None
                    and _switched_on(organization)
                )
            if not allowed[organization_id]:
                continue
            _awaited_sync(start_refit(str(project.id), organization_id))
            started += 1
        except Exception:  # noqa: BLE001 - one project never stops the night
            logger.exception("topics_refit_start_failed", project_id=str(project.id))
    logger.info("topics_refit_nightly", started=started)
    return started


@temporal_activity(time_limit=600, queue=QUEUE, max_retries=0)
def topics_refit_nightly() -> None:
    nightly()
