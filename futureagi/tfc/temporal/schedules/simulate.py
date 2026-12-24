"""
Simulate Temporal schedules.

Schedules for test execution monitoring and call creation.
Scenario workflows remain in Temporal (tfc/temporal/simulate/).
"""

from typing import Any

from tfc.temporal.schedules.config import ScheduleConfig


def _remote_browser_sweeper_workflow() -> Any:
    """Lazy import — workflow module pulls in temporalio's sandbox guards."""
    from simulate.temporal.workflows.remote_browser_sweeper_workflow import (
        SweepOrphanRemoteBrowserSessionsWorkflow,
    )

    return SweepOrphanRemoteBrowserSessionsWorkflow


# Simulate schedules for test execution
SIMULATE_SCHEDULES: list[ScheduleConfig] = [
    # ScheduleConfig(
    #     schedule_id="create-call-executions",
    #     activity_name="create_call_executions",
    #     interval_seconds=60,  # Every minute
    #     queue="tasks_s",
    #     description="Create call executions for active test executions and handle stuck calls",
    # ),
    # ScheduleConfig(
    #     schedule_id="monitor-test-executions",
    #     activity_name="monitor_test_executions",
    #     interval_seconds=60,  # Every minute
    #     queue="tasks_s",
    #     description="Monitor all active test executions and update their status",
    # ),
    ScheduleConfig(
        schedule_id="monitor-chat-test-executions",
        activity_name="monitor_chat_test_executions",
        interval_seconds=60,  # Every minute
        queue="tasks_s",
        description="Monitor all active chat test executions and update their status",
    ),
    ScheduleConfig(
        schedule_id="monitor-chat-timeout-call-executions",
        activity_name="monitor_chat_timeout_call_executions",
        interval_seconds=2700,  # Every 45 minutes
        queue="tasks_s",
        description="Fail native chats idle for 30 minutes and close never-started native chats whose run has been idle for 2 hours",
    ),
    ScheduleConfig(
        schedule_id="sweep-stuck-scoring",
        activity_name="sweep_stuck_scoring",
        interval_seconds=60,  # Every minute
        queue="tasks_s",
        description="Time out stuck eval/CSAT scoring in evaluating/cancelling simulate runs",
    ),
    ScheduleConfig(
        schedule_id="sweep-orphaned-execution-reservations",
        activity_name="sweep_orphaned_execution_reservations",
        interval_seconds=300,  # Every 5 minutes
        queue="tasks_s",
        description="Terminalize stale simulation execution reservations left active without a running workflow or valid lease",
    ),
    ScheduleConfig(
        schedule_id="process-prompt-based-chat-simulations",
        activity_name="process_prompt_based_chat_simulations",
        interval_seconds=30,  # Every 30 seconds
        queue="tasks_s",
        description="Process REGISTERED CallExecutions for prompt-based chat simulations",
    ),
    ScheduleConfig(
        schedule_id="recover-hosted-harness-conversations",
        activity_name="recover_hosted_harness_conversations",
        interval_seconds=15,
        queue="default",
        description="Restart hosted environment chat runtimes that died with messages waiting",
    ),
    ScheduleConfig(
        schedule_id="sweep-stale-evidence-drafts",
        activity_name="sweep_stale_evidence_drafts",
        interval_seconds=600,
        queue="default",
        description="Settle and delete evidence drafting chats that never finished",
    ),
    ScheduleConfig(
        schedule_id="sweep-lost-agent-fixes",
        activity_name="sweep_lost_agent_fixes",
        interval_seconds=300,
        queue="default",
        description="End Fix my agent runs whose workflow is gone or that outlived their deadline",
    ),
    ScheduleConfig(
        schedule_id="sweep-rl-sessions",
        activity_name="sweep_rl_sessions",
        interval_seconds=60,
        queue="default",
        description="Expire idle outside-trainer sessions and delete the sandboxes of ended ones",
    ),
    ScheduleConfig(
        schedule_id="reconcile-sandbox-slots",
        activity_name="reconcile_sandbox_slots",
        interval_seconds=30,
        queue="default",
        description="Expire stale sandbox leases, evaluate queue alerts, release reconciled/dead slots, and redispatch deferred design readings",
    ),
    ScheduleConfig(
        schedule_id="advance-rl-test-evaluations",
        activity_name="advance_rl_test_evaluations",
        interval_seconds=30,
        queue="default",
        description="Dispatch and finish blind test evaluations of trainers' checkpoints",
    ),
    ScheduleConfig(
        schedule_id="sweep-stale-design-readings",
        activity_name="sweep_stale_design_readings",
        interval_seconds=300,
        queue="default",
        description="Fail builds whose agent reading outlived its deadline",
    ),
    ScheduleConfig(
        schedule_id="sweep-held-builds",
        activity_name="sweep_held_builds",
        interval_seconds=300,
        queue="default",
        description="Start or fail builds held on an agent version check, and fail those held past their deadline",
    ),
    ScheduleConfig(
        schedule_id="seal-unsealed-hosted-harness-usage",
        activity_name="seal_unsealed_hosted_harness_usage",
        interval_seconds=600,
        queue="default",
        description="Re-enqueue usage sealing for hosted sandbox cleanups whose seal never ran",
    ),
    ScheduleConfig(
        schedule_id="sweep-orphaned-queued-harness-runs",
        activity_name="sweep_orphaned_queued_harness_runs",
        interval_seconds=60,
        queue="default",
        description="Re-dispatch queued hosted harness runs older than 2 minutes whose workflow never started",
    ),
    ScheduleConfig(
        schedule_id="prune-old-live-view-events",
        activity_name="prune_old_live_view_events",
        interval_seconds=86400,
        jitter_seconds=300,
        queue="default",
        description="Prune aged heartbeat and scenario_turn live-view events for terminal hosted harness jobs",
    ),
    ScheduleConfig(
        schedule_id="expire-parked-hosted-harness-builds",
        activity_name="expire_parked_hosted_harness_builds",
        interval_seconds=3600,
        queue="default",
        description="Fail parked hosted environment builds whose build question wait window expired",
    ),
    ScheduleConfig(
        schedule_id="harness-github-poll",
        activity_name="poll_harness_github_heads",
        interval_seconds=600,
        jitter_seconds=60,
        queue="default",
        description="Read the head commit of GitHub repositories that hosted environments watch and record new agent versions",
    ),
    ScheduleConfig(
        schedule_id="tick-harness-nudges",
        activity_name="tick_harness_nudges",
        interval_seconds=30,
        queue="default",
        description="Move open environment rebuilds along and retry agent activations that waited for a busy environment",
    ),
    ScheduleConfig(
        schedule_id="discard-expired-harness-candidates",
        activity_name="discard_expired_harness_candidates",
        interval_seconds=86400,
        queue="default",
        description="Discard environment versions built by Validate that nobody saved within a week",
    ),
    ScheduleConfig(
        schedule_id="tick-suite-schedules",
        activity_name="tick_suite_schedules",
        interval_seconds=300,
        queue="default",
        description="Launch due scheduled suite runs and record the results of finished ones",
    ),
    ScheduleConfig(
        schedule_id="sweep-orphan-remote-browser-sessions",
        activity_name="sweep_orphan_remote_browser_sessions",
        interval_seconds=300,
        queue="default",
        description="Close orphaned remote cloud browser sessions for terminal or expired hosted jobs",
        workflow_class=_remote_browser_sweeper_workflow(),
    ),
    ScheduleConfig(
        schedule_id="sweep-expired-sandbox-gateway-keys",
        activity_name="sweep_expired_sandbox_gateway_keys",
        interval_seconds=300,
        queue="default",
        description="Retire expired sandbox gateway keys and retry unconfirmed revokes",
    ),
    ScheduleConfig(
        schedule_id="cleanup-unused-uploaded-bundles",
        activity_name="cleanup_unused_uploaded_bundles",
        interval_seconds=3600,
        queue="default",
        description="Delete expired, unreferenced hosted harness bundle uploads from object storage",
    ),
]
