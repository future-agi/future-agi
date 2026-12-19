"""Recurring runs of a named suite: create and edit schedules, launch due slots, record results.

A slot is the moment a schedule is due (its hour, and its weekday for a weekly one). The
tick launches at most one run per (schedule, slot): the unique slot row is created under a
lock on the schedule, so a retried or concurrent tick finds the row and launches nothing.
A run the usage or run-credit policy refuses is recorded as skipped with its reason, and
the next slot is the next chance; nothing retries it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog
from django.db import IntegrityError, transaction
from django.utils import timezone

from simulate.models import HostedHarnessJob, TestExecution
from simulate.models.harness_named_suites import HarnessNamedSuite
from simulate.models.harness_versioning import HarnessEnvironmentVersion
from simulate.models.suite_schedule import (
    MAX_SCHEDULE_TRIALS,
    MAX_SCHEDULES_PER_ENVIRONMENT,
    SuiteSchedule,
    SuiteScheduleRun,
)
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.evaluation_denials import EvaluationDenied

if TYPE_CHECKING:
    from accounts.models import User

logger = structlog.get_logger(__name__)

MAX_HISTORY = 100
# Slots older than this are not launched late: a tick that was down for days runs only
# the newest slot, and only while it is still recent.
LAUNCH_GRACE = timedelta(hours=6)
_SKIP_REASON_LIMIT = 500

_TERMINAL_STATUS: dict[str, str] = {
    TestExecution.ExecutionStatus.COMPLETED: SuiteScheduleRun.Status.COMPLETED,
    TestExecution.ExecutionStatus.FAILED: SuiteScheduleRun.Status.FAILED,
    TestExecution.ExecutionStatus.CANCELLED: SuiteScheduleRun.Status.CANCELLED,
}


def _invalid(message: str) -> HostedHarnessError:
    return HostedHarnessError("suite_schedule_invalid", message, status_code=400)


def _not_found() -> HostedHarnessError:
    return HostedHarnessError(
        "suite_schedule_not_found",
        "No schedule with that id in this environment",
        status_code=404,
    )


# --- Slots ------------------------------------------------------------------


def latest_slot(schedule: SuiteSchedule, now: datetime) -> datetime:
    """The newest slot at or before ``now`` for the schedule's cadence, in UTC."""
    now = now.astimezone(UTC)
    slot = now.replace(hour=schedule.hour_utc, minute=0, second=0, microsecond=0)
    if schedule.cadence == SuiteSchedule.Cadence.WEEKLY:
        slot -= timedelta(days=(slot.weekday() - (schedule.weekday or 0)) % 7)
        if slot > now:
            slot -= timedelta(days=7)
    elif slot > now:
        slot -= timedelta(days=1)
    return slot


def next_slot(schedule: SuiteSchedule, now: datetime) -> datetime:
    """The first slot after ``now``."""
    step = timedelta(days=7 if schedule.cadence == SuiteSchedule.Cadence.WEEKLY else 1)
    return latest_slot(schedule, now) + step


def due_slot(schedule: SuiteSchedule, now: datetime) -> datetime | None:
    """The slot to launch now, or None: paused, already attempted, before the schedule
    existed, or too old to start late."""
    if schedule.paused or schedule.deleted:
        return None
    slot = latest_slot(schedule, now)
    if slot < schedule.created_at:
        return None
    if schedule.last_slot_at is not None and slot <= schedule.last_slot_at:
        return None
    if now - slot > LAUNCH_GRACE:
        return None
    return slot


# --- Writes -----------------------------------------------------------------


def _clean_cadence(
    cadence: str, hour_utc: int, weekday: int | None
) -> tuple[str, int, int | None]:
    if cadence not in SuiteSchedule.Cadence.values:
        raise _invalid("Cadence must be daily or weekly")
    if not isinstance(hour_utc, int) or not 0 <= hour_utc <= 23:
        raise _invalid("Hour must be between 0 and 23 (UTC)")
    if cadence == SuiteSchedule.Cadence.WEEKLY:
        if weekday is None or not 0 <= int(weekday) <= 6:
            raise _invalid("A weekly schedule needs a weekday from 0 (Monday) to 6")
        return cadence, hour_utc, int(weekday)
    return cadence, hour_utc, None


def _named_suite(environment: HostedHarnessJob, suite_id: UUID) -> HarnessNamedSuite:
    suite = HarnessNamedSuite.no_workspace_objects.filter(
        id=suite_id, environment=environment, deleted=False
    ).first()
    if suite is None:
        raise HostedHarnessError(
            "named_suite_not_found",
            "No named suite with that id in this environment",
            status_code=404,
        )
    return suite


def _environment_version(
    environment: HostedHarnessJob, version_id: UUID | None
) -> HarnessEnvironmentVersion | None:
    if version_id is None:
        return environment.environment_version
    version = HarnessEnvironmentVersion.no_workspace_objects.filter(
        id=version_id, job=environment, deleted=False
    ).first()
    if version is None:
        raise HostedHarnessError(
            "environment_version_not_found",
            "No environment version with that id in this environment",
            status_code=404,
        )
    return version


def create_schedule(
    *,
    environment: HostedHarnessJob,
    named_suite_id: UUID,
    cadence: str,
    hour_utc: int,
    weekday: int | None = None,
    environment_version_id: UUID | None = None,
    trials: int = 1,
    regression_threshold_pts: int | None = None,
    user: User | None = None,
) -> SuiteSchedule:
    cadence, hour_utc, weekday = _clean_cadence(cadence, hour_utc, weekday)
    if not 1 <= int(trials) <= MAX_SCHEDULE_TRIALS:
        raise _invalid(f"Trials must be between 1 and {MAX_SCHEDULE_TRIALS}")
    suite = _named_suite(environment, named_suite_id)
    version = _environment_version(environment, environment_version_id)
    existing = SuiteSchedule.no_workspace_objects.filter(
        environment=environment, deleted=False
    ).count()
    if existing >= MAX_SCHEDULES_PER_ENVIRONMENT:
        raise HostedHarnessError(
            "suite_schedule_limit",
            f"An environment can have at most {MAX_SCHEDULES_PER_ENVIRONMENT} schedules",
            status_code=409,
        )
    fields: dict[str, Any] = {}
    if regression_threshold_pts is not None:
        fields["regression_threshold_pts"] = regression_threshold_pts
    return SuiteSchedule.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        named_suite=suite,
        environment_version=version,
        cadence=cadence,
        hour_utc=hour_utc,
        weekday=weekday,
        trials=int(trials),
        created_by=user if getattr(user, "is_authenticated", False) else None,
        **fields,
    )


def get_schedule(
    *, environment: HostedHarnessJob, schedule_id: UUID
) -> SuiteSchedule | None:
    return (
        SuiteSchedule.no_workspace_objects.select_related(
            "named_suite", "environment_version", "created_by"
        )
        .filter(id=schedule_id, environment=environment, deleted=False)
        .first()
    )


def list_schedules(*, environment: HostedHarnessJob) -> list[SuiteSchedule]:
    return list(
        SuiteSchedule.no_workspace_objects.select_related(
            "named_suite", "environment_version", "created_by"
        )
        .filter(environment=environment, deleted=False)
        .order_by("-created_at")
    )


def update_schedule(
    *, environment: HostedHarnessJob, schedule_id: UUID, changes: dict[str, Any]
) -> SuiteSchedule:
    schedule = get_schedule(environment=environment, schedule_id=schedule_id)
    if schedule is None:
        raise _not_found()
    if "named_suite_id" in changes:
        schedule.named_suite = _named_suite(environment, changes["named_suite_id"])
    if "environment_version_id" in changes:
        schedule.environment_version = _environment_version(
            environment, changes["environment_version_id"]
        )
    cadence, hour_utc, weekday = _clean_cadence(
        changes.get("cadence", schedule.cadence),
        changes.get("hour_utc", schedule.hour_utc),
        changes.get("weekday", schedule.weekday),
    )
    schedule.cadence, schedule.hour_utc, schedule.weekday = cadence, hour_utc, weekday
    if "trials" in changes:
        if not 1 <= int(changes["trials"]) <= MAX_SCHEDULE_TRIALS:
            raise _invalid(f"Trials must be between 1 and {MAX_SCHEDULE_TRIALS}")
        schedule.trials = int(changes["trials"])
    if "regression_threshold_pts" in changes:
        schedule.regression_threshold_pts = changes["regression_threshold_pts"]
    if "paused" in changes:
        schedule.paused = bool(changes["paused"])
    schedule.save()
    return schedule


def set_paused(
    *, environment: HostedHarnessJob, schedule_id: UUID, paused: bool
) -> SuiteSchedule:
    schedule = get_schedule(environment=environment, schedule_id=schedule_id)
    if schedule is None:
        raise _not_found()
    if schedule.paused != paused:
        schedule.paused = paused
        fields = ["paused", "updated_at"]
        if not paused:
            # Resuming does not start the slots missed while paused.
            schedule.last_slot_at = latest_slot(schedule, timezone.now())
            fields.append("last_slot_at")
        schedule.save(update_fields=fields)
    return schedule


def delete_schedule(*, environment: HostedHarnessJob, schedule_id: UUID) -> None:
    schedule = get_schedule(environment=environment, schedule_id=schedule_id)
    if schedule is None:
        raise _not_found()
    schedule.deleted = True
    schedule.deleted_at = timezone.now()
    schedule.save(update_fields=["deleted", "deleted_at", "updated_at"])


def schedule_history(
    schedule: SuiteSchedule, *, limit: int = MAX_HISTORY
) -> list[SuiteScheduleRun]:
    return list(
        SuiteScheduleRun.no_workspace_objects.filter(schedule=schedule).order_by(
            "-slot_at"
        )[: max(1, min(limit, MAX_HISTORY))]
    )


# --- Launch -----------------------------------------------------------------


def _suite_keys(schedule: SuiteSchedule) -> list[str]:
    return list(
        schedule.named_suite.members.filter(deleted=False)
        .order_by("scenario_key")
        .values_list("scenario_key", flat=True)
    )


def _refusal(exc: Exception) -> tuple[str, str]:
    code = str(getattr(exc, "code", "") or type(exc).__name__)[:64]
    message = str(getattr(exc, "message", "") or exc) or code
    return code, message[:_SKIP_REASON_LIMIT]


def _dispatch(run: HostedHarnessJob) -> None:
    """Start the run's workflow; one that cannot start fails at once rather than waiting."""
    from simulate.services.hosted_harness import fail_unscheduled_run
    from simulate.services.hosted_harness_ingress import public_base_url
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    retry = run.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(run.id),
            public_base_url(),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except Exception:
        logger.exception("suite_schedule_dispatch_failed", run=str(run.id))
        fail_unscheduled_run(run)


def start_scheduled_run(schedule: SuiteSchedule, slot: datetime) -> HostedHarnessJob:
    """Start one run of the schedule's suite through the same path Run simulation uses:
    usage check, paused-telephony check, then the selected-scenario run with the
    workspace's run-credit policy applied. Raises the refusal when one applies."""
    from simulate.services.harness_provider import _refuse_paused_run
    from simulate.services.harness_usage import require_harness_call_usage
    from simulate.services.hosted_harness import (
        VersionPicks,
        create_selected_harness_run,
    )

    environment = schedule.environment
    keys = _suite_keys(schedule)
    if not keys:
        raise HostedHarnessError(
            "named_suite_empty", "The suite has no scenarios to run", status_code=409
        )
    require_harness_call_usage(environment)
    picks = VersionPicks(environment_version_id=schedule.environment_version_id)
    _refuse_paused_run(environment, picks=picks)
    run, created = create_selected_harness_run(
        environment,
        scenario_keys=keys,
        trials=schedule.trials,
        idempotency_key=f"suite-schedule:{schedule.id}:{slot.isoformat()}",
        picks=picks,
        apply_policy=True,
    )
    if created:
        transaction.on_commit(lambda: _dispatch(run))
    return run


def launch_slot(schedule_id: UUID, slot: datetime) -> SuiteScheduleRun | None:
    """Launch the schedule's run for ``slot`` once. A second call for the same slot
    returns the row the first one wrote and starts nothing."""
    with transaction.atomic():
        schedule = (
            SuiteSchedule.no_workspace_objects.select_for_update()
            .filter(id=schedule_id, deleted=False)
            .first()
        )
        if schedule is None:
            return None
        existing = SuiteScheduleRun.no_workspace_objects.filter(
            schedule=schedule, slot_at=slot
        ).first()
        if existing is not None:
            return existing
        if schedule.paused:
            return None
        try:
            with transaction.atomic():
                entry = SuiteScheduleRun.no_workspace_objects.create(
                    schedule=schedule, slot_at=slot
                )
        except IntegrityError:
            return SuiteScheduleRun.no_workspace_objects.get(
                schedule=schedule, slot_at=slot
            )
        schedule.last_slot_at = slot
        schedule.save(update_fields=["last_slot_at", "updated_at"])
        try:
            with transaction.atomic():
                run = start_scheduled_run(schedule, slot)
        except (HostedHarnessError, EvaluationDenied) as exc:
            code, message = _refusal(exc)
            entry.status = SuiteScheduleRun.Status.SKIPPED
            entry.skip_code, entry.skip_reason = code, message
            entry.finished_at = timezone.now()
            entry.save()
            logger.info(
                "suite_schedule_slot_skipped",
                schedule=str(schedule.id),
                slot=slot.isoformat(),
                code=code,
            )
            return entry
        except Exception as exc:
            logger.exception(
                "suite_schedule_launch_failed",
                schedule=str(schedule.id),
                slot=slot.isoformat(),
            )
            entry.status = SuiteScheduleRun.Status.FAILED
            entry.skip_code = "launch_failed"
            entry.skip_reason = (str(exc) or "The run could not be started")[
                :_SKIP_REASON_LIMIT
            ]
            entry.finished_at = timezone.now()
            entry.save()
            return entry
        entry.run = run
        entry.test_execution_id = run.test_execution_id
        entry.save(update_fields=["run", "test_execution_id", "updated_at"])
        return entry


# --- Results ----------------------------------------------------------------


def run_pass_rate(execution: TestExecution) -> int | None:
    """The run's graded pass rate, counted as the run's results page counts it."""
    from simulate.services.run_results_v3_page import run_outcome_summaries

    summary = run_outcome_summaries([execution]).get(execution.id) or {}
    rate = summary.get("pass_rate")
    return None if rate is None else int(round(float(rate)))


def _previous_completed(entry: SuiteScheduleRun) -> SuiteScheduleRun | None:
    return (
        SuiteScheduleRun.no_workspace_objects.filter(
            schedule_id=entry.schedule_id,
            status=SuiteScheduleRun.Status.COMPLETED,
            pass_rate__isnull=False,
            slot_at__lt=entry.slot_at,
        )
        .order_by("-slot_at")
        .first()
    )


def is_regression(previous: int | None, current: int | None, threshold: int) -> bool:
    if previous is None or current is None:
        return False
    return previous - current >= threshold


def sync_run(entry: SuiteScheduleRun) -> bool:
    """Record a finished run's status and pass rate, flag a regression and alert on it.
    Returns whether the entry finished."""
    if entry.test_execution_id is None:
        return False
    execution = TestExecution.no_workspace_objects.filter(
        id=entry.test_execution_id
    ).first()
    if execution is None:
        entry.status = SuiteScheduleRun.Status.FAILED
        entry.finished_at = timezone.now()
        entry.save(update_fields=["status", "finished_at", "updated_at"])
        return True
    status = _TERMINAL_STATUS.get(execution.status)
    if status is None:
        return False
    entry.status = status
    entry.finished_at = execution.completed_at or timezone.now()
    if status == SuiteScheduleRun.Status.COMPLETED:
        entry.pass_rate = run_pass_rate(execution)
        previous = _previous_completed(entry)
        entry.previous_pass_rate = previous.pass_rate if previous else None
        entry.regression = is_regression(
            entry.previous_pass_rate,
            entry.pass_rate,
            entry.schedule.regression_threshold_pts,
        )
    entry.save()
    if entry.regression and entry.alerted_at is None:
        from simulate.services.suite_schedule_alerts import alert_regression

        claimed = SuiteScheduleRun.no_workspace_objects.filter(
            id=entry.id, alerted_at__isnull=True
        ).update(alerted_at=timezone.now())
        if claimed:
            alert_regression(entry)
    return True


def sync_outstanding_runs(limit: int = 500) -> int:
    finished = 0
    pending = (
        SuiteScheduleRun.no_workspace_objects.select_related("schedule")
        .filter(status=SuiteScheduleRun.Status.RUNNING, test_execution_id__isnull=False)
        .order_by("slot_at")[:limit]
    )
    for entry in pending:
        try:
            finished += int(sync_run(entry))
        except Exception:
            logger.exception("suite_schedule_sync_failed", entry=str(entry.id))
    return finished


def tick(now: datetime | None = None) -> dict[str, int]:
    """Record finished scheduled runs, then launch every schedule's due slot."""
    now = now or timezone.now()
    finished = sync_outstanding_runs()
    launched = skipped = 0
    candidates = SuiteSchedule.no_workspace_objects.filter(
        paused=False,
        deleted=False,
        environment__deleted=False,
        named_suite__deleted=False,
    ).only(
        "id",
        "cadence",
        "hour_utc",
        "weekday",
        "paused",
        "deleted",
        "created_at",
        "last_slot_at",
    )
    for schedule in candidates.iterator():
        slot = due_slot(schedule, now)
        if slot is None:
            continue
        try:
            entry = launch_slot(schedule.id, slot)
        except Exception:
            logger.exception("suite_schedule_tick_failed", schedule=str(schedule.id))
            continue
        if entry is None:
            continue
        if entry.status == SuiteScheduleRun.Status.SKIPPED:
            skipped += 1
        elif entry.run_id is not None:
            launched += 1
    return {"finished": finished, "launched": launched, "skipped": skipped}
