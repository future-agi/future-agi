"""
Model Hub Temporal schedules.

These replace the Celery Beat schedules for model_hub tasks.
"""

from tfc.temporal.schedules.config import ScheduleConfig

# Model Hub schedules (migrated from Celery Beat)
# Note: execute_run_prompt removed - workflows are now triggered directly from API
MODEL_HUB_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="reconcile-skills-jobs",
        activity_name="reconcile_skills_jobs",
        interval_seconds=30,
        queue="tasks_l",
        description="Recover committed Skills jobs and settle reservations",
    ),
    ScheduleConfig(
        schedule_id="purge-skills-payloads",
        activity_name="purge_skills_payloads",
        interval_seconds=86400,
        queue="tasks_l",
        description="Purge expired private Skills evidence",
    ),
    ScheduleConfig(
        schedule_id="record-skill-label-consequences",
        activity_name="record_skill_label_consequences",
        interval_seconds=900,
        queue="tasks_l",
        description="Record outcomes of production and protected skill label moves",
    ),
    ScheduleConfig(
        schedule_id="deliver-skills-webhooks",
        activity_name="deliver_skills_webhooks",
        interval_seconds=15,
        queue="tasks_l",
        description="Deliver due Skills webhook events with backoff",
    ),
    ScheduleConfig(
        schedule_id="purge-skills-webhook-events",
        activity_name="purge_skills_webhook_events",
        interval_seconds=900,
        queue="tasks_l",
        description="Drain settled Skills webhook events past retention",
    ),
    ScheduleConfig(
        schedule_id="eval-evaluation",
        activity_name="execute_evaluation",
        interval_seconds=10,
        queue="default",
        description="Execute pending evaluations",
    ),
    ScheduleConfig(
        schedule_id="reconcile-pending-evaluations",
        activity_name="reconcile_pending_evaluations",
        interval_seconds=300,
        queue="default",
        description="Fail SDK evaluations left PENDING with no running workflow",
    ),
    ScheduleConfig(
        schedule_id="error-localizer",
        activity_name="error_localizer_task",
        interval_seconds=30,
        queue="default",
        description="Process error localization tasks",
    ),
    ScheduleConfig(
        schedule_id="process-pending-row-tasks",
        activity_name="process_pending_row_tasks",
        interval_seconds=10,
        queue="default",
        description="Process pending experiment row tasks",
    ),
    ScheduleConfig(
        schedule_id="optimization-runner",
        activity_name="optimization_runner",
        interval_seconds=10,
        queue="tasks_l",
        description="Run optimization tasks",
    ),
    ScheduleConfig(
        schedule_id="delete-unused-compare-folder",
        activity_name="delete_unused_compare_folder",
        interval_seconds=36000,  # 10 hours
        queue="default",
        description="Clean up unused compare folders",
    ),
    ScheduleConfig(
        schedule_id="recover-stuck-run-prompts",
        activity_name="recover_stuck_run_prompts",
        interval_seconds=300,  # 5 minutes
        queue="default",
        description="Recover run prompts stuck in RUNNING status",
    ),
    ScheduleConfig(
        schedule_id="recover-stuck-dataset-columns",
        activity_name="recover_stuck_dataset_columns",
        interval_seconds=300,  # 5 minutes
        queue="default",
        description="Recover dataset columns and evals stuck in Running/Uploading status",
    ),
    ScheduleConfig(
        schedule_id="annotation-automation-rules",
        activity_name="evaluate_due_automation_rules",
        interval_seconds=3600,  # Due checker for hourly/daily/weekly/monthly rules
        queue="default",
        description="Evaluate due annotation automation rules",
    ),
    ScheduleConfig(
        schedule_id="annotation-realtime-digest",
        activity_name="send_annotation_realtime_digest_task",
        # 15-min cron. Per-user throttle of 1/hour is enforced in the
        # activity body so users see at most 4 ticks/hour but at most one
        # email/hour even if they accrue items continuously.
        interval_seconds=900,
        queue="default",
        description="Realtime annotation digest (new items since last email)",
    ),
    ScheduleConfig(
        schedule_id="annotation-daily-digest",
        activity_name="send_annotation_daily_digest_task",
        # Hourly cron; the activity decides per-user whether the user's
        # local hour matches their preferred digest hour (default 9).
        interval_seconds=3600,
        queue="default",
        description="Daily annotation digest at user-local morning",
    ),
    ScheduleConfig(
        schedule_id="annotation-export-cleanup",
        activity_name="cleanup_expired_export_jobs",
        interval_seconds=36000,  # 10 hours, like delete-unused-compare-folder
        queue="default",
        description="Reclaim finished annotation export jobs past retention",
    ),
    ScheduleConfig(
        schedule_id="dataset-import-preview-sweep",
        activity_name="sweep_stale_import_previews",
        interval_seconds=3600,  # 1 hour; previews expire after 24 hours
        queue="default",
        description="Delete dataset import previews never committed",
    ),
    ScheduleConfig(
        schedule_id="dispatch-experiment-schedules",
        activity_name="dispatch_experiment_schedules",
        interval_seconds=60,  # does nothing while no experiment has a schedule
        queue="tasks_s",
        description="Start due scheduled experiment runs and send regression alerts",
    ),
]
