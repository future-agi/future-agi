"""
Tracer Temporal schedules.

These replace the Celery Beat schedules for tracer tasks.
"""

from tfc.temporal.schedules.config import ScheduleConfig
from tfc.temporal.topics.drain import TopicSweepWorkflow
from tfc.temporal.topics.layout import TopicLayoutPlaceWorkflow
from tfc.utils.env import env_int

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
    ScheduleConfig(
        schedule_id="dispatch-export-schedules",
        activity_name="dispatch_export_schedules",
        interval_seconds=60,
        queue="tasks_s",
        description="Queue due scheduled project exports",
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
        interval_seconds=env_int(
            "FI_SCHEDULE_PROCESS_INLINE_EVALS_SECONDS", 10, minimum=1
        ),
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
    ScheduleConfig(
        schedule_id="check-continuous-eval-block-alerts",
        activity_name="check_continuous_eval_block_alerts",
        interval_seconds=900,
        queue="tasks_s",
        description="Email workspaces when continuous evals are blocked by plan rate limits or credits",
    ),
    ScheduleConfig(
        schedule_id="sweep-eval-clustering",
        activity_name="sweep_eval_clustering",
        interval_seconds=env_int(
            "FI_SCHEDULE_SWEEP_EVAL_CLUSTERING_SECONDS", 900, minimum=1
        ),
        queue="tasks_s",
        description="Dispatch coalesced eval-clustering drains for recent projects",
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
        schedule_id="sweep-topic-sessions",
        activity_name="topics_sweep_projects",
        workflow_class=TopicSweepWorkflow,
        interval_seconds=90,
        queue="tasks_s",
        description="Drain newly settled sessions for opted-in Topics projects",
    ),
    # The Topics pages read an hour from its counts only once this has
    # recounted it after its last change; until then from its units.
    ScheduleConfig(
        schedule_id="roll-topic-hour-counts",
        activity_name="roll_topic_hour_counts",
        interval_seconds=60,
        queue="tasks_xl",
        description="Recount the Topics hours that writes have changed",
    ),
    # A unit's cost and tokens are of all its spans; units stored before they
    # were, or while the spans could not be read, get them here.
    ScheduleConfig(
        schedule_id="read-topic-usage",
        activity_name="read_topic_usage",
        interval_seconds=300,
        queue="tasks_xl",
        description="Read what stored Topics sessions cost over all their spans",
    ),
    ScheduleConfig(
        schedule_id="layout-topics-place",
        activity_name="topics_layout_place_targets",
        workflow_class=TopicLayoutPlaceWorkflow,
        interval_seconds=600,
        queue="tasks_xl",
        description="Place newly sorted sessions on enabled conversation maps",
    ),
    ScheduleConfig(
        schedule_id="refit-topics-nightly",
        activity_name="topics_refit_nightly",
        cron_expression="10 2 * * *",
        catchup_window_seconds=3600,
        queue="tasks_xl",
        description="Refresh topic centroids, surface emerging groups and rebuild maps",
    ),
    ScheduleConfig(
        schedule_id="sweep-lost-insight-runs",
        activity_name="sweep_lost_insight_runs",
        interval_seconds=60,
        queue="tasks_xl",
        description="Settle Insights reports whose workflow stopped",
    ),
    # Attachment recordings: both are no-ops unless FI_ATTACHMENTS_ENABLED.
    ScheduleConfig(
        schedule_id="run-attachment-recording-jobs",
        activity_name="run_attachment_recording_jobs",
        interval_seconds=30,
        queue="tasks_xl",
        description="Advance completed-recording imports and derivatives",
    ),
    ScheduleConfig(
        schedule_id="sweep-attachment-recordings",
        activity_name="sweep_attachment_recordings",
        interval_seconds=300,
        queue="tasks_xl",
        description="Expire attachment import jobs and source envelopes",
    ),
    ScheduleConfig(
        schedule_id="sweep-lost-why-explanations",
        activity_name="sweep_lost_why_explanations",
        interval_seconds=60,
        queue="tasks_xl",
        description="Fail change explanations whose workflow stopped",
    ),
    ScheduleConfig(
        schedule_id="recheck-why-explanations",
        activity_name="recheck_why_explanations",
        interval_seconds=300,
        queue="tasks_xl",
        description="Recheck whether saved metric changes still hold",
    ),
    ScheduleConfig(
        schedule_id="check-alerts",
        activity_name="check_alerts",
        interval_seconds=env_int("FI_SCHEDULE_CHECK_ALERTS_SECONDS", 60, minimum=1),
        queue="tasks_l",
        description="Check and process alert monitors",
    ),
    ScheduleConfig(
        schedule_id="drain-feed-alerts",
        activity_name="drain_feed_alerts",
        interval_seconds=env_int(
            "FI_SCHEDULE_DRAIN_FEED_ALERTS_SECONDS", 30, minimum=1
        ),
        queue="tasks_s",
        description="Dispatch committed Error Feed alerts to Slack",
    ),
    ScheduleConfig(
        schedule_id="run-evals-on-spans",
        activity_name="run_evals_on_spans",
        interval_seconds=env_int(
            "FI_SCHEDULE_RUN_EVALS_ON_SPANS_SECONDS", 10, minimum=1
        ),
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
        interval_seconds=env_int(
            "FI_SCHEDULE_DISPATCH_DERIVED_METRICS_SECONDS", 60, minimum=1
        ),
        queue="tasks_s",
        description="Dispatch metric refresh or mandatory source-policy cleanup",
    )
)
