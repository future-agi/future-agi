"""
Tracer Temporal schedules.

These replace the Celery Beat schedules for tracer tasks.
"""

from tfc.temporal.schedules.config import ScheduleConfig

# Tracer schedules (migrated from Celery Beat)
TRACER_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id="sweep-feed-escalations",
        activity_name="sweep_feed_escalations",
        interval_seconds=300,
        queue="tasks_s",
        description="Confirm finding-volume escalation and recover quiet Feed issues",
    ),
    ScheduleConfig(
        schedule_id="cleanup-derived-metric-snapshots",
        activity_name="tracer.cleanup_derived_metric_snapshots",
        interval_seconds=900,
        queue="tasks_l",
        description="Resume durable metric erasure and queued snapshot captures",
    ),
    # Reference-aware GC of trajectory_items. Not EE-gated and not tied to the
    # trajectory read flag: it runs wherever 040 exists. It deletes only when
    # FI_TRAJECTORY_GC_DELETES_ENABLED is on, the collectors' reuse contract
    # key is present and the reference audit is clean; otherwise it issues no
    # DELETE (with the switch off, no ClickHouse statement at all).
    ScheduleConfig(
        schedule_id="trajectory-items-gc",
        activity_name="tracer.trajectory_items_gc",
        interval_seconds=86400,
        catchup_window_seconds=6 * 3600,
        queue="tasks_l",
        description="Delete trajectory items no present span can reference",
    ),
    # Hourly trajectory store canary report (rollout S5 to S8). Returns at
    # once, with no I/O, while FI_TRAJECTORY_CANARY_PROJECTS is empty (the
    # default); otherwise it reads ClickHouse (SELECT only), the collectors'
    # /healthz and the usage log, and posts its alerts to Slack.
    ScheduleConfig(
        schedule_id="trajectory-canary-report",
        activity_name="tracer.trajectory_canary_report",
        interval_seconds=3600,
        catchup_window_seconds=600,
        queue="tasks_s",
        description="Report trajectory store canary health and alert",
    ),
    ScheduleConfig(
        schedule_id="process-inline-evals",
        activity_name="process_in_line_evals",
        interval_seconds=10,
        queue="tasks_s",
        description="Process pending inline evaluations",
    ),
    # Retired at the eval-task workflow cutover: eval tasks now run as one
    # Temporal workflow per task, started from the views. The cron round-robin
    # is left here (disabled) for reference; do not re-enable alongside the
    # workflows or tasks will be processed twice.
    # ScheduleConfig(
    #     schedule_id="eval-task-cron",
    #     activity_name="eval_task_cron",
    #     interval_seconds=60,
    #     queue="default",
    #     description="Process evaluation tasks",
    # ),
    # Recovery, not processing: the per-task workflow is still the only thing
    # that drains a task, and nothing restarted one that stopped. This reclaims
    # entries stuck ``running`` (the workflow-start reaper cannot reach a task
    # whose workflow is alive) and restarts the workflow of a task nothing is
    # draining. A task draining normally costs one describe and is left alone.
    ScheduleConfig(
        schedule_id="sweep-stranded-eval-tasks",
        activity_name="sweep_stranded_eval_tasks",
        interval_seconds=300,
        queue="tasks_s",
        description="Recover eval tasks whose drain stopped",
    ),
    # A Recalculate runs in the user's request; this finishes one whose
    # request died mid-eval, which would otherwise leave the result retired:
    # an eval-task result with its replacement running for ever, or a result
    # with no task (inline Observe eval, experiment span) with none at all.
    ScheduleConfig(
        schedule_id="sweep-stale-recalculations",
        activity_name="sweep_stale_recalculations",
        interval_seconds=600,
        queue="tasks_s",
        description="Finish Recalculates whose request died mid-eval",
    ),
    ScheduleConfig(
        schedule_id="sweep-lost-insight-runs",
        activity_name="sweep_lost_insight_runs",
        interval_seconds=60,
        queue="tasks_xl",
        description="Settle Insights reports whose workflow stopped",
    ),
    ScheduleConfig(
        schedule_id="check-alerts",
        activity_name="check_alerts",
        interval_seconds=60,
        queue="tasks_l",
        description="Check and process alert monitors",
    ),
    ScheduleConfig(
        schedule_id="drain-feed-alerts",
        activity_name="drain_feed_alerts",
        interval_seconds=30,
        queue="tasks_s",
        description="Dispatch committed Error Feed alerts to Slack",
    ),
    ScheduleConfig(
        schedule_id="run-evals-on-spans",
        activity_name="run_evals_on_spans",
        interval_seconds=10,
        queue="tasks_s",
        description="Run evaluations on observation spans",
    ),
    ScheduleConfig(
        schedule_id="process-external-evals",
        activity_name="process_external_evals",
        interval_seconds=30,
        queue="default",
        description="Process external evaluation configs",
    ),
    ScheduleConfig(
        schedule_id="fetch-observability-logs",
        activity_name="fetch_observability_logs",
        interval_seconds=600,
        queue="tasks_s",
        description="Fetch logs from observability providers (VAPI, Retell, etc.)",
    ),
]

# Enrolled projects still need policy expiry and physical debt cleanup when the
# rollout is disabled. Admission restricts those reservations to privacy work.
TRACER_SCHEDULES.append(
    ScheduleConfig(
        schedule_id="dispatch-derived-metrics",
        activity_name="tracer.dispatch_derived_metrics",
        interval_seconds=60,
        queue="tasks_s",
        description="Dispatch metric refresh or mandatory source-policy cleanup",
    )
)
