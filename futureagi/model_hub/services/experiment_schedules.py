"""Timetable validation and slot calculation for experiment schedule configuration."""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from model_hub.models.choices import StatusType
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.experiment_schedules import ExperimentSchedule
from model_hub.models.experiments import ExperimentRun, ExperimentsTable

logger = structlog.get_logger(__name__)
SAVED_VERSION_FORMAT = "dataset-rows-v1"
FINISHED = ("completed", "failed", "cancelled")
ALERT_KEYS = ("regressed", "improved", "unchanged", "not_comparable")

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


def newest_saved_version(dataset_id):
    return (
        DatasetVersion.no_workspace_objects.filter(
            dataset_id=dataset_id,
            deleted=False,
            metadata__snapshot_format=SAVED_VERSION_FORMAT,
        )
        .order_by("-created_at", "-id")
        .first()
    )


def start_scheduled_run(experiment, version, execution_key):
    """Start one re-run of the experiment the way Re-run does; return the run id.

    The execution key makes a repeated start of the same slot a no-op.
    """
    from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
    from model_hub.services import experiment_target_admission as target_admission
    from model_hub.services.experiment_submit import admit_submission, stage_rerun_batch

    if not NativeExperimentSnapshot.objects.filter(
        experiment_id=experiment.id
    ).exists():
        from tfc.temporal.experiments import start_experiment_v2_workflow

        target_admission.experiments_admitted([str(experiment.id)], request=None)
        ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk).update(
            status=StatusType.QUEUED.value
        )
        start_experiment_v2_workflow(
            experiment_id=str(experiment.id), max_concurrent_rows=10
        )
        return None
    known = set(
        ExperimentRun.no_workspace_objects.filter(
            experiment_id=experiment.id
        ).values_list("id", flat=True)
    )
    data = {"experiment_ids": [str(experiment.id)], "max_concurrent_rows": 10}
    with transaction.atomic():
        locked = list(
            ExperimentsTable.no_workspace_objects.select_for_update(
                of=("self",)
            ).filter(pk=experiment.pk, deleted=False)
        )
        if not locked:
            return None
        target_admission.experiments_admitted([str(experiment.id)], request=None)
        admissions = stage_rerun_batch(
            locked,
            data,
            experiment.dataset.workspace,
            execution_key=execution_key,
        )
    admit_submission(str(experiment.id), admissions[str(experiment.id)])
    fresh = (
        ExperimentRun.no_workspace_objects.filter(experiment_id=experiment.id)
        .exclude(id__in=known)
        .order_by("-created_at")
        .first()
    )
    return str(fresh.id) if fresh else None


def dispatch_due_schedules(*, now=None):
    """Start one run for each schedule whose latest slot is unclaimed.

    A slot is claimed under the schedule's row lock before anything starts, so
    concurrent or repeated dispatches cannot start it twice; a failed start
    releases the claim and the same execution key is used on the retry.
    """
    now = now or timezone.now()
    started = []
    ids = ExperimentSchedule.no_workspace_objects.filter(
        frequency__in=FREQUENCIES, experiment__deleted=False
    ).values_list("pk", flat=True)
    for schedule_id in list(ids):
        with transaction.atomic():
            schedule = (
                ExperimentSchedule.no_workspace_objects.select_for_update(of=("self",))
                .select_related("experiment", "experiment__dataset")
                .filter(pk=schedule_id, frequency__in=FREQUENCIES)
                .first()
            )
            if schedule is None:
                continue
            slot = schedule_slot(schedule, now)
            if slot is None or (
                schedule.last_slot_at and schedule.last_slot_at >= slot
            ):
                continue
            experiment = schedule.experiment
            version = newest_saved_version(experiment.dataset_id)
            if version is None:
                continue
            previous = schedule.last_slot_at
            schedule.last_slot_at = slot
            schedule.save(update_fields=["last_slot_at", "updated_at"])
        try:
            run_id = start_scheduled_run(
                experiment, version, slot_key(experiment.id, slot)
            )
        except Exception as error:  # noqa: BLE001 - per-schedule tick boundary; rolls back slot
            ExperimentSchedule.no_workspace_objects.filter(
                pk=schedule_id, last_slot_at=slot
            ).update(last_slot_at=previous)
            logger.warning(
                "experiment_schedule_start_failed",
                experiment_id=str(experiment.id),
                error_type=type(error).__name__,
            )
            continue
        ExperimentSchedule.no_workspace_objects.filter(pk=schedule_id).update(
            last_run_at=now, last_run_id=run_id
        )
        started.append(str(experiment.id))
    return started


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


def check_finished_runs():
    """Compare each finished scheduled run to baseline once; alert past threshold."""
    alerted = []
    pending = ExperimentSchedule.no_workspace_objects.filter(
        last_run_id__isnull=False, experiment__deleted=False
    ).exclude(alerted_run_id=F("last_run_id"))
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
            run = ExperimentRun.no_workspace_objects.filter(  # type: ignore[misc]
                pk=schedule.last_run_id
            ).first()
            if run is None or run.status not in FINISHED:
                continue
            # Claim the run before delivering: one alert per run, never a retry storm.
            schedule.alerted_run_id = schedule.last_run_id
            schedule.save(update_fields=["alerted_run_id", "updated_at"])
        if run.status != "completed":
            continue
        try:
            counts = regression_counts(schedule.experiment, run.id)
        except Exception as error:  # noqa: BLE001 - per-schedule alert check boundary; continues tick
            logger.warning(
                "experiment_schedule_check_failed",
                experiment_id=str(schedule.experiment_id),
                error_type=type(error).__name__,
            )
            continue
        if counts is None or counts["regressed"] <= schedule.threshold:
            continue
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
    return {
        "started": dispatch_due_schedules(now=now),
        "alerted": check_finished_runs(),
    }
