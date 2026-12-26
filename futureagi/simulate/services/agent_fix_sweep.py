"""End "Fix my agent" runs that nothing drives any more.

A fix's workflow ends it in every ordinary case: at its ending, at its deadline, when its
engine keeps dying, or when the user stops it. This sweep catches the rest, a workflow
that never started or one that died without closing its fix, so no fix stays active and
holds its environment's one fix slot. It also finishes a closed fix's cleanup: the
dataset rows its variations run added, which the close drops but fails open on.
"""

from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta

import structlog
from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from simulate.models import AgentFixRun, HostedHarnessScenario
from simulate.models.harness_versioning import VersionOrigin
from simulate.selectors.agent_fix import (
    ENGINE_SLOT_Q,
    fix_deadline,
    parse_note_datetime,
    queue_deadline,
    resume_segment,
)
from simulate.services.agent_fix_runs import close_fix_run, drop_variation_rows
from simulate.services.agent_fix_sandbox import promote_queued_fix_runs, release
from simulate.services.agent_fix_variations import sweep_pending_workspace_outdates
from simulate.temporal.client import (
    agent_fix_workflow_running,
    signal_agent_fix_admitted,
)

logger = structlog.get_logger(__name__)

# A new fix's workflow starts once its row commits; give that time to happen.
START_GRACE = timedelta(minutes=5)
_BATCH_LIMIT = 100
# How long a closed fix's variation rows are retried; its close drops them as a rule.
CLEANUP_WINDOW = timedelta(days=7)

_NOT_SCHEDULED = {
    "code": "fix_dispatch_failed",
    "message": "the epoch could not be scheduled; try again",
}
_LOST = {
    "code": "fix_workflow_lost",
    "message": "the platform stopped tracking this epoch; start it again",
}
_LATE = {
    "code": "fix_deadline",
    "message": "the epoch ran out of the time it was given",
}
_QUEUE_TIMEOUT = {
    "code": "fix_queue_timeout",
    "message": "too many epochs are running; try again later",
}
_ADMIT_SIGNAL_RETRY_AGE = timedelta(minutes=2)

Closing = tuple[AgentFixRun.State, dict[str, str] | None]


def sweep_lost_fix_runs() -> dict[str, int]:
    """Close every active fix whose workflow is gone, or that outlived its deadline."""
    now = timezone.now()
    counts = {"checked": 0, "closed": 0}
    for fix_run in _active_fix_runs(now - START_GRACE):
        counts["checked"] += 1
        # One fix the sweep cannot settle (Temporal or the sandbox API refusing) must
        # not keep it from the others; the next pass tries that one again.
        try:
            ending = _ending(fix_run, now)
            if ending is None:
                continue
            state, failure = ending
            segment = resume_segment(fix_run)
            close_fix_run(fix_run.id, state, failure=failure, expected_segment=segment)
            counts["closed"] += 1
            logger.warning(
                "agent_fix_run_swept",
                fix_run=str(fix_run.id),
                state=state,
                code=(failure or {}).get("code"),
            )
            release(str(fix_run.id), segment=segment)
        except Exception:
            logger.exception("agent_fix_sweep_failed", fix_run=str(fix_run.id))
    try:
        counts["variation_rows_left"] = sweep_variation_rows(now)
    except Exception:
        logger.exception("agent_fix_variation_rows_sweep_failed")
    try:
        retried = sweep_pending_workspace_outdates()
        if retried:
            logger.info("agent_fix_workspace_outdates_retried", retried=retried)
    except Exception:  # noqa: BLE001 - outdate recovery must not fail the sweep
        logger.exception("agent_fix_workspace_outdates_sweep_failed")
    try:
        promote_queued_fix_runs()
    except Exception:  # noqa: BLE001 - promotion recovery must not fail the sweep
        logger.exception("agent_fix_sweep_promote_failed")
    try:
        stale_before = now - _ADMIT_SIGNAL_RETRY_AGE
        unstarted = list(
            AgentFixRun.no_workspace_objects.filter(
                ENGINE_SLOT_Q,
                deleted=False,
                state=AgentFixRun.State.RUNNING,
                stage="",
                step="",
                started_at__lte=stale_before,
            ).values_list("id", "sandbox_attempt", "engine_notes")[:_BATCH_LIMIT]
        )
        for fix_run_id, sandbox_attempt, engine_notes in unstarted:
            notes = engine_notes if isinstance(engine_notes, Mapping) else {}
            attempt_base = int(notes.get("sandbox_attempt_base") or 0)
            if int(sandbox_attempt or 0) > attempt_base:
                continue
            segment = resume_segment(notes)
            if segment > 0:
                seg_started = parse_note_datetime(notes, "segment_started_at")
                if seg_started is None or seg_started > stale_before:
                    continue
            try:
                if segment > 0:
                    signal_agent_fix_admitted(str(fix_run_id), segment=segment)
                else:
                    signal_agent_fix_admitted(str(fix_run_id))
            except Exception:  # noqa: BLE001 - fail-open retry; next sweep tries again
                logger.warning(
                    "agent_fix_admit_signal_failed",
                    fix_run=str(fix_run_id),
                    exc_info=True,
                )
    except Exception:  # noqa: BLE001 - signal recovery must not fail the sweep
        logger.exception("agent_fix_sweep_admit_recovery_failed")
    return counts


def _active_fix_runs(created_by: datetime) -> Iterator[AgentFixRun]:
    """Every active fix created by ``created_by``, oldest first, a batch at a time.

    Pages by (created_at, id), not by offset: a fix the sweep closes leaves the active
    set, and an offset would then skip the fix after it."""
    active = (
        AgentFixRun.no_workspace_objects.filter(
            state__in=AgentFixRun.ACTIVE_STATES, created_at__lte=created_by
        )
        .only(
            "id",
            "created_at",
            "started_at",
            "state",
            "request",
            "engine_notes",
            "environment_id",
        )
        .order_by("created_at", "id")
    )
    after = Q()
    while True:
        batch = list(active.filter(after)[:_BATCH_LIMIT])
        if not batch:
            return
        yield from batch
        if len(batch) < _BATCH_LIMIT:
            return
        last = batch[-1]
        after = Q(created_at__gt=last.created_at) | Q(
            created_at=last.created_at, id__gt=last.id
        )


def sweep_variation_rows(now: datetime) -> int:
    """Drop the dataset rows a closed fix's variations run left bound, for each recent fix
    that is the newest on its private suite (a retry runs the same variations and owns
    them). The number of fixes whose rows are still bound.

    Pages closed private-suite fixes by (finished_at, id) in ``_BATCH_LIMIT`` chunks so
    both the bound-scenario lookup and cleanup stay bounded and failing older fixes never
    starve later ones."""
    newer = AgentFixRun.no_workspace_objects.filter(
        suite_version_id=OuterRef("suite_version_id"),
        created_at__gt=OuterRef("created_at"),
    )
    closed = (
        AgentFixRun.no_workspace_objects.exclude(
            Q(state__in=AgentFixRun.ACTIVE_STATES)
            | (Q(state__in=AgentFixRun.PAUSE_STATES) & Q(closed_as=""))
        )
        .filter(
            suite_version__origin=VersionOrigin.FIX,
            finished_at__gte=now - CLEANUP_WINDOW,
        )
        .exclude(Exists(newer))
        .order_by("finished_at", "id")
        .values_list(
            "id",
            "finished_at",
            "environment_id",
            "suite_version__documents__variations",
        )
    )
    left = 0
    after = Q()
    while True:
        candidates = list(closed.filter(after)[:_BATCH_LIMIT])
        if not candidates:
            return left
        keys_by_env = [
            (fix_run_id, environment, keys)
            for fix_run_id, _finished_at, environment, keys in candidates
            if keys
        ]
        if keys_by_env:
            bound = set(
                HostedHarnessScenario._base_manager.filter(
                    job_id__in={environment for _id, environment, _keys in keys_by_env},
                    scenario_key__in={
                        key for _id, _env, keys in keys_by_env for key in keys
                    },
                    scenario__isnull=False,
                ).values_list("job_id", "scenario_key")
            )
            pending = [
                fix_run_id
                for fix_run_id, environment, keys in keys_by_env
                if any((environment, key) in bound for key in keys)
            ]
            if pending:
                fix_runs = (
                    AgentFixRun.no_workspace_objects.filter(id__in=pending)
                    .select_related("suite_version", "environment")
                    .order_by("finished_at", "id")
                )
                left += sum(
                    1 for fix_run in fix_runs if not drop_variation_rows(fix_run)
                )
        if len(candidates) < _BATCH_LIMIT:
            return left
        last_id, last_finished_at, _env, _keys = candidates[-1]
        after = Q(finished_at__gt=last_finished_at) | Q(
            finished_at=last_finished_at, id__gt=last_id
        )


def _workflow_running(fix_run: AgentFixRun) -> bool:
    segment = resume_segment(fix_run)
    if segment > 0:
        return agent_fix_workflow_running(str(fix_run.id), segment=segment)
    return agent_fix_workflow_running(str(fix_run.id))


def _ending(fix_run: AgentFixRun, now: datetime) -> Closing | None:
    """How a fix that nothing drives ends, or None while its workflow still drives it."""
    queued_at = parse_note_datetime(fix_run.engine_notes, "queued_at")
    if queued_at is not None and (now - queued_at) < START_GRACE:
        return None
    grace = timedelta(seconds=settings.AGENT_FIX_TOKEN_GRACE_SECONDS)
    if fix_run.state == AgentFixRun.State.QUEUED:
        q_deadline = queue_deadline(fix_run)
        overdue = q_deadline is not None and now >= q_deadline + grace
        if overdue:
            return AgentFixRun.State.FAILED, _QUEUE_TIMEOUT
        if _workflow_running(fix_run):
            return None
        return AgentFixRun.State.FAILED, _NOT_SCHEDULED
    # Past its deadline and the engine's grace, a fix is over even when a stuck
    # workflow still counts as running.
    overdue = now >= fix_deadline(fix_run) + grace
    if not overdue and _workflow_running(fix_run):
        return None
    if fix_run.state == AgentFixRun.State.STOPPING:
        return AgentFixRun.State.STOPPED, None
    if overdue:
        return AgentFixRun.State.OUT_OF_TIME, _LATE
    return AgentFixRun.State.FAILED, _LOST
