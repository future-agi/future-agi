"""Experiment schedules: slots, the tick that starts their runs, and the alerts."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiment_schedules import ExperimentSchedule
from model_hub.models.experiments import ExperimentRun, ExperimentsTable

logger = structlog.get_logger(__name__)
# partial: the run has ended, but some of its rows failed or were skipped.
FINISHED = ("completed", "partial", "failed", "cancelled")
ALERT_KEYS = ("regressed", "improved", "unchanged", "not_comparable")

# Why an experiment can't run on a schedule: the form shows these as they are.
ONLY_NEWEST_RESULTS = (
    "This experiment keeps only its newest results, so a scheduled run would "
    "replace them. Duplicate the experiment and schedule the copy."
)
CREATOR_WITHOUT_ACCESS = (
    "Scheduled runs start in the name of the person who created the experiment, "
    "and that person can no longer edit here. Duplicate the experiment and "
    "schedule your copy."
)
NO_SCORES_TO_COMPARE = (
    "Alerts compare recorded scores, and this experiment has an evaluator whose "
    "results are not recorded per run (a composite one, or one that gives labels "
    "without scores). Remove the alert emails and the webhook URL to save."
)

FREQUENCIES = ("daily", "weekly")
TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def valid_timezone(name):
    """Return True if ``name`` is a valid IANA timezone identifier."""
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError, TypeError):
        return False
    return isinstance(name, str) and bool(name)


def _clock(value):
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    match = TIME_PATTERN.match(str(value))
    if match is None:
        raise ValueError("time must be HH:MM")
    return time(int(match.group(1)), int(match.group(2)))


def _slot_on(day, clock, zone):
    """The instant the schedule's local ``clock`` occurs on ``day`` (UTC)."""
    local = datetime(
        day.year, day.month, day.day, clock.hour, clock.minute, tzinfo=zone
    )
    return local.astimezone(UTC)


def _slots_around(frequency, clock, weekday, zone, now):
    """Return (latest slot <= now, first slot > now) in UTC."""
    local_today = now.astimezone(zone).date()
    latest = upcoming = None
    # A week plus margin covers the weekly gap and DST day shifts.
    for offset in range(-8, 9):
        day = local_today + timedelta(days=offset)
        if frequency == "weekly" and day.weekday() != weekday:
            continue
        slot = _slot_on(day, clock, zone)
        if slot <= now:
            latest = slot if latest is None or slot > latest else latest
        elif upcoming is None or slot < upcoming:
            upcoming = slot
    return latest, upcoming


def latest_slot(frequency, time_of_day, weekday, tz_name, now):
    """Start of the most recent slot at or before ``now``, or None when off."""
    if frequency not in FREQUENCIES:
        return None
    return _slots_around(
        frequency, _clock(time_of_day), weekday, ZoneInfo(tz_name), now
    )[0]


def next_run_at(frequency, time_of_day, weekday, tz_name, now):
    """Start of the first slot after ``now``, or None when off."""
    if frequency not in FREQUENCIES:
        return None
    return _slots_around(
        frequency, _clock(time_of_day), weekday, ZoneInfo(tz_name), now
    )[1]


def schedule_slot(schedule, now):
    """Return the latest due slot instant for a persisted schedule model."""
    return latest_slot(
        schedule.frequency, schedule.time, schedule.weekday, schedule.timezone, now
    )


def slot_key(experiment_id, slot):
    return f"sched-{experiment_id}-{slot.astimezone(UTC):%Y%m%dT%H%M%SZ}"


def run_workspace(experiment):
    """The live workspace a scheduled run starts in; raises when there is none.

    Nobody presses Re-run for a scheduled run, so the experiment's creator
    answers for it: they must still be able to write in the workspace.
    """
    from model_hub.services import experiment_target_admission as target_admission

    context = target_admission._execution_context(experiment.dataset, experiment.user)
    if not experiment.user.can_write_to_workspace(context.workspace):
        raise target_admission.AgentTargetNotQualified()
    return context.workspace


def schedule_refusal(experiment, *, alerts=False):
    """Why the experiment can't run on a schedule, worded for its form, or None.

    With ``alerts``, also why its runs could not raise a regression alert.
    """
    from model_hub.services.experiment_submit import (
        evaluators_without_version,
        records_runs,
    )
    from model_hub.services.experiment_target_admission import AgentTargetNotQualified

    if not records_runs(experiment):
        return ONLY_NEWEST_RESULTS
    try:
        run_workspace(experiment)
    except AgentTargetNotQualified:
        return CREATOR_WITHOUT_ACCESS
    if alerts and evaluators_without_version(experiment):
        return NO_SCORES_TO_COMPARE
    return None


def start_scheduled_run(experiment, execution_key):
    """Start one re-run of the experiment the way Re-run does; return a run id.

    It runs the rows the experiment was created with, as Re-run does. The
    execution key makes a repeated start of the same slot a no-op.
    """
    from model_hub.models.native_experiment_runs import NativeRunBinding
    from model_hub.services import experiment_target_admission as target_admission
    from model_hub.services.experiment_submit import (
        admit_submission,
        stage_rerun_batch,
        state_of,
    )
    from model_hub.services.http_experiment_source import (
        bind_http_submission,
        http_source_ids,
    )

    experiment_id = str(experiment.id)
    workspace = run_workspace(experiment)
    with transaction.atomic():
        # The dataset before the experiment, as Re-run and the workers lock them.
        Dataset.no_workspace_objects.select_for_update(of=("self",)).get(
            pk=experiment.dataset_id
        )
        locked = ExperimentsTable.no_workspace_objects.select_for_update(
            of=("self",)
        ).get(pk=experiment.pk)
        target_admission.experiments_admitted([experiment_id], request=None)
        state = state_of(locked)
        unconfirmed = str(state.get("execution_key") or "")
        if state.get("state") == "pending" and unconfirmed.startswith(
            f"sched-{experiment_id}-"
        ):
            # An earlier slot's start was never confirmed, and nothing else can
            # start before it: finish that one.
            execution_key = unconfirmed
        data: dict[str, Any] = {"experiment_ids": [experiment_id]}
        if "max_concurrency" not in (locked.run_policy or {}):
            data["max_concurrent_rows"] = 10
        admission_id = stage_rerun_batch(
            [locked], data, workspace, execution_key=execution_key
        )[experiment_id]
        if (
            http_source_ids(locked)
            and state_of(locked).get("admission_id") == admission_id
        ):
            bind_http_submission(locked, admission_id, retry=True)
    admit_submission(experiment_id, admission_id)
    run_id = (
        NativeRunBinding.objects.filter(
            snapshot__experiment_id=experiment.id, execution_id=admission_id
        )
        .values_list("run_id", flat=True)
        .first()
    )
    return str(run_id) if run_id else None


def _live_schedules():
    """Schedules that are on, of an experiment, dataset and workspace still there."""
    return ExperimentSchedule.no_workspace_objects.filter(
        frequency__in=FREQUENCIES,
        experiment__deleted=False,
        experiment__dataset__deleted=False,
    ).exclude(experiment__dataset__workspace__is_active=False)


def dispatch_due_schedules(*, now=None):
    """Start one run for each schedule whose latest slot is unclaimed.

    A slot is claimed under the schedule's row lock before anything starts, so
    concurrent or repeated dispatches cannot start it twice; a failed start
    releases the claim and the same execution key is used on the retry.
    """
    now = now or timezone.now()
    started = []
    for schedule_id in list(_live_schedules().values_list("pk", flat=True)):
        try:
            experiment_id = _start_due_slot(schedule_id, now)
        except Exception as error:  # noqa: BLE001 - one schedule never stops the others
            logger.warning(
                "experiment_schedule_start_failed",
                schedule_id=str(schedule_id),
                error_type=type(error).__name__,
            )
            continue
        if experiment_id:
            started.append(experiment_id)
    return started


def _start_due_slot(schedule_id, now):
    """Claim and start the schedule's latest slot; the experiment id if it started."""
    from model_hub.services.experiment_submit import SubmissionCancelled

    with transaction.atomic():
        schedule = (
            _live_schedules()
            .select_for_update(of=("self",))
            .select_related("experiment", "experiment__dataset")
            .filter(pk=schedule_id)
            .first()
        )
        if schedule is None:
            return None
        slot = schedule_slot(schedule, now)
        if slot is None or (schedule.last_slot_at and schedule.last_slot_at >= slot):
            return None
        experiment = schedule.experiment
        refusal = schedule_refusal(experiment)
        previous = schedule.last_slot_at
        schedule.last_slot_at = slot
        schedule.save(update_fields=["last_slot_at", "updated_at"])
    if refusal is not None:
        # The slot is spent, so this is said once per slot, not on every tick.
        logger.info(
            "experiment_schedule_slot_skipped",
            experiment_id=str(experiment.id),
            reason=refusal,
        )
        return None
    try:
        run_id = start_scheduled_run(experiment, slot_key(experiment.id, slot))
    except SubmissionCancelled:
        # Someone stopped this slot's run before it had started: leave it stopped.
        return None
    except Exception:
        ExperimentSchedule.no_workspace_objects.filter(
            pk=schedule_id, last_slot_at=slot
        ).update(last_slot_at=previous)
        raise
    ExperimentSchedule.no_workspace_objects.filter(pk=schedule_id).update(
        last_run_at=now, last_run_id=run_id
    )
    return str(experiment.id)


def send_alert_email(emails, payload):
    from tfc.utils.email import email_helper

    message = (
        f"Experiment {payload['experiment_name']} ({payload['experiment_id']}), "
        f"run {payload['run_id']}: {payload['regressed']} regressed "
        f"(threshold {payload['threshold']}), {payload['improved']} improved, "
        f"{payload['unchanged']} unchanged, {payload['not_comparable']} not comparable."
    )
    email_helper(
        mail_subject=f"[REGRESSION] Scheduled run: {payload['experiment_name']}",
        template_name="alert_user.html",
        template_data={
            "alert_name": payload["experiment_name"],
            "alert_message": message,
            "alert_type": "regression",
            "alert_url": (
                f"{settings.FRONTEND_BASE_URL}/dashboard/develop/experiment/"
                f"{payload['experiment_id']}/data"
            ),
            "alert_action": "Open experiment",
            "alert_hint": "Open the experiment to see which results changed.",
        },
        to_email_list=list(emails),
    )


def send_alert_webhook(url, payload):
    from tfc.utils.webhook_delivery import post_webhook, validate_webhook_url

    validate_webhook_url(url, https_only=True)
    post_webhook(
        url,
        json=payload,
        headers={"Content-Type": "application/json"},
        timeout=10,
    )


def regression_counts(experiment, run_id):
    """Totals across evaluators of the run versus the dataset baseline, or None."""
    from model_hub.services.results_catalog import live_runs, pinned_baseline
    from model_hub.services.results_grid import vs_baseline_counts
    from model_hub.services.results_selection import _select_population

    dataset = experiment.dataset
    run_id = str(run_id)
    if not live_runs(dataset).filter(pk=run_id, experiment=experiment).exists():
        return None
    baseline, _ = pinned_baseline(dataset)
    if baseline is None or baseline == run_id:
        return None
    selection = _select_population(
        dataset, [run_id], baseline, {"runs": [run_id], "baseline": baseline}
    )
    counts = vs_baseline_counts(selection)
    if counts is None:
        return None
    totals = dict.fromkeys(ALERT_KEYS, 0)
    for per_run in counts.values():
        for key in ALERT_KEYS:
            totals[key] += per_run[run_id][key]
    return {"baseline_run_id": baseline, **totals}


def slot_runs(run_id):
    """Every recorded run of the slot that ``run_id`` belongs to.

    An experiment with several variants records one run for each of them, all
    under one execution.
    """
    from model_hub.models.native_experiment_runs import NativeRunBinding

    execution = NativeRunBinding.objects.filter(run_id=run_id).values("execution_id")
    return list(
        ExperimentRun.no_workspace_objects.filter(
            Q(pk=run_id) | Q(native_binding__execution_id__in=execution)
        ).order_by("created_at", "id")
    )


def _worst_regression(schedule, runs):
    """The ended run with the most regressions past the threshold, or None."""
    worst = None
    for run in runs:
        if run.status not in ("completed", "partial"):
            continue
        try:
            counts = regression_counts(schedule.experiment, run.id)
        except Exception as error:  # noqa: BLE001 - one run's check never stops the tick
            logger.warning(
                "experiment_schedule_check_failed",
                experiment_id=str(schedule.experiment_id),
                error_type=type(error).__name__,
            )
            continue
        if counts is None or counts["regressed"] <= schedule.threshold:
            continue
        if worst is None or counts["regressed"] > worst[1]["regressed"]:
            worst = (run, counts)
    return worst


def check_finished_runs():
    """Compare each finished scheduled run to baseline once; alert past threshold."""
    alerted = []
    pending = (
        _live_schedules()
        .filter(last_run_id__isnull=False)
        .exclude(alerted_run_id=F("last_run_id"))
    )
    for schedule_id in list(pending.values_list("pk", flat=True)):
        with transaction.atomic():
            schedule = (
                ExperimentSchedule.no_workspace_objects.select_for_update(of=("self",))
                .select_related("experiment", "experiment__dataset")
                .filter(pk=schedule_id, last_run_id__isnull=False)
                .first()
            )
            if schedule is None or schedule.alerted_run_id == schedule.last_run_id:
                continue
            runs = slot_runs(schedule.last_run_id)
            if not runs or any(run.status not in FINISHED for run in runs):
                continue
            # Claim the slot before delivering: one alert per slot, never a retry storm.
            schedule.alerted_run_id = schedule.last_run_id
            schedule.save(update_fields=["alerted_run_id", "updated_at"])
        worst = _worst_regression(schedule, runs)
        if worst is None:
            continue
        run, counts = worst
        payload = {
            "experiment_id": str(schedule.experiment_id),
            "experiment_name": schedule.experiment.name,
            "run_id": str(run.id),
            "baseline_run_id": counts["baseline_run_id"],
            "threshold": schedule.threshold,
            **{key: counts[key] for key in ALERT_KEYS},
        }
        _deliver(schedule, payload)
        alerted.append(str(run.id))
    return alerted


def _deliver(schedule, payload):
    if schedule.notification_emails:
        try:
            send_alert_email(list(schedule.notification_emails), dict(payload))
        except Exception as error:  # noqa: BLE001 - best-effort email alert; webhook still runs
            logger.error(
                "experiment_alert_email_failed", error_type=type(error).__name__
            )
    if schedule.webhook_url:
        try:
            send_alert_webhook(schedule.webhook_url, dict(payload))
        except Exception as error:  # noqa: BLE001 - best-effort webhook alert; logs error type
            logger.error(
                "experiment_alert_webhook_failed", error_type=type(error).__name__
            )


def run_schedule_tick(*, now=None):
    # Alerts first: starting a slot that waited for the last run to finish
    # replaces the run that the alert is about.
    alerted = check_finished_runs()
    return {"started": dispatch_due_schedules(now=now), "alerted": alerted}
