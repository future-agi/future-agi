"""
Temporal workflow and activity registry.

Feature modules register their workflows and activities for specific queues.
Uses separate loading for workflows (no Django) and activities (has Django)
to avoid sandbox validation issues.
"""

from collections.abc import Callable
from importlib import import_module

from tfc.ee_loader import USAGE_TEMPORAL_MODULES

# =============================================================================
# Registry Storage
# =============================================================================

# Maps queue name -> list of workflow classes
_workflow_registry: dict[str, list[type]] = {}

# Maps queue name -> list of activity functions
_activity_registry: dict[str, list[Callable]] = {}

# Track registration state
_workflows_registered: bool = False
_activities_registered: bool = False

TEMPORAL_ACTIVITY_MODULES = [
    # agent_prompt_optimiser eval activities
    "tfc.temporal.agent_prompt_optimiser.eval_activities",
    # Background tasks (post-registration, huggingface, etc.)
    "tfc.temporal.background_tasks.activities",
    # Password reset emails
    "accounts.services.password_reset",
    # agentcc gateway alert emails
    "agentcc.services.email_sender",
    # agentcc gateway config re-sync after a health check on a cold sync cache
    "agentcc.services.config_push",
    # model_hub tasks
    "model_hub.tasks.run_prompt",
    "model_hub.tasks.experiment_runner",
    "model_hub.tasks.experiment_schedules",
    "model_hub.tasks.user_evaluation",
    "model_hub.tasks.insights",
    "model_hub.tasks.agent",
    "model_hub.tasks.dataset_embeddings",
    # Few-shot vector tombstones of cascaded feedback deletes
    "model_hub.tasks.feedback_vectors",
    "model_hub.tasks.optimisation_runner",
    "model_hub.tasks.prompt_template_optimizer",
    "model_hub.tasks.develop_dataset",
    "model_hub.tasks.annotation_automation",
    "model_hub.tasks.annotation_export",
    "model_hub.tasks.skills_hub_v11",
    "model_hub.services.dataset_imports",
    "model_hub.tasks.sdk_evaluation_reconciler",
    "model_hub.tasks.remote_eval",
    # model_hub views
    "model_hub.views.run_prompt",
    "model_hub.views.experiment_runner",
    "model_hub.views.dynamic_columns",
    "model_hub.views.optimize_dataset",
    "model_hub.views.prompt_template",
    "model_hub.views.develop_dataset",
    "model_hub.views.datasets.create.file_upload",
    "model_hub.views.utils.evals",
    # model_hub utils
    "model_hub.utils.auto_annotate",
    # tracer tasks
    "tracer.tasks",
    "tracer.tasks.trace_scanner",
    "tracer.tasks.eval_task_sweeper",
    "tracer.tasks.eval_block_alerts",
    # ClickHouse span tombstones of Postgres trace, session and version deletes
    "tracer.tasks.span_tombstones",
    # The Topics hours recounted after a write changed them
    "tracer.tasks.topic_hour_counts",
    # What stored Topics units cost over all their spans
    "tracer.tasks.topic_usage",
    # Retry of what a trace or session delete could not finish at once
    "tracer.tasks.trace_delete_cascade",
    # The stored data of deleted projects, marked deleted in the background
    "tracer.tasks.project_retirement",
    # Attachment recording imports/derivatives/sweeps (no-op when disabled)
    "tracer.tasks.attachment_recordings",
    # Offloaded observe media purge (PII redaction on) and prefix sweeps
    "tracer.tasks.media_purge",
    # Observe exports, and the dispatch-export-schedules schedule's activity
    "tracer.tasks.bulk_export",
    "tracer.tasks.export_schedule",
    "tracer.services.feed_escalation",
    # The sweep-lost-insight-runs schedule's activity
    "tfc.temporal.insights.activities",
    # The change explanation sweeps' activities, next to Insights
    "tfc.temporal.why.activities",
    "tfc.temporal.topics.refit",
    "tracer.tasks.outbox_cdc",
    "tracer.tasks.attachment_binding",
    "tracer.sql_workbench.tasks",
    "tracer.utils.span",
    "tracer.utils.eval",
    "tracer.utils.observability_provider",
    "tracer.utils.trace_ingestion",
    "tracer.utils.inline_evals",
    "tracer.utils.external_eval",
    "tracer.utils.eval_tasks",
    "tracer.utils.monitor",
    "tracer.services.feed_alerts.events",
    "tracer.tasks.attachment_lifecycle",
    # simulate tasks
    "simulate.tasks.eval_summary_tasks",
    "simulate.tasks.scenario_tasks",
    "simulate.services.test_executor",
    "simulate.tasks.chat_sim",
    "simulate.tasks.alk_sim",
    "simulate.tasks.environment_source_imports",
    "simulate.tasks.hosted_harness_usage",
    "simulate.tasks.hosted_harness_parked",
    "simulate.tasks.hosted_harness_cancel",
    "simulate.tasks.hosted_harness_submit",
    "simulate.tasks.live_view_retention",
    "simulate.tasks.hosted_harness_key_retirement",
    "simulate.tasks.harness_bundle_upload",
    "simulate.tasks.agent_scans",
    "simulate.tasks.stranded_runs_sweep",
    # The ask's job and its later settle
    "simulate.services.ask_engine",
    # voice tasks
    "ee.voice.tasks.call_log_tasks",
    # Low credit balance emails
    "ee.usage.services.low_balance_alerts",
    # integration tasks
    "integrations.temporal.activities",
    "integrations.services.langfuse_service",
    "integrations.transformers.langfuse_transformer",
    # billing tasks (Phase 4.6 — budget catch-up)
    "tfc.temporal.schedules.billing",
    "tfc.temporal.schedules.managed_tool_pricing",
    # agentcc managed-credit settlement and reservation reconcilers
    "tfc.temporal.schedules.agentcc_managed",
    # agentcc gateway email alerts
    "tfc.temporal.schedules.agentcc_alerts",
    # agentcc gateway API key notices at each key's version
    "tfc.temporal.schedules.agentcc_key_notices",
    # agentcc gateway API key secret rotation: grace period expiry
    "tfc.temporal.schedules.agentcc_key_rotation",
    # org retention enforcement (gateway logs, eval results, simulation recordings)
    "tfc.temporal.schedules.agentcc_mcp_approvals",
    # agentcc shared MCP credentials: removals the gateway has not confirmed
    "tfc.temporal.schedules.agentcc_mcp_credentials",
    # agentcc MCP tool revisions: held tool changes and first pins
    "tfc.temporal.schedules.agentcc_mcp_revisions",
    "tfc.temporal.schedules.agentcc_retention",
    "tfc.temporal.schedules.agentcc_webhooks",
    "tfc.temporal.schedules.data_retention",
    # Self-hosted deployment registration and usage heartbeat
    "tfc.temporal.schedules.deployment_telemetry",
    # Agent Hub durable outbox, lease reaper, retention and rules notices
    "omega_hub.temporal",
    # Deployment telemetry receiver-side integrations (PostHog, HubSpot, Slack)
    "ee.cloud.telemetry.deployment_telemetry_integrations",
    # Bounded SAML login-state retention.
    "saml2_auth.tasks",
]


# =============================================================================
# Registration Functions
# =============================================================================


def register_workflows(queue: str, workflows: list[type]) -> None:
    """Register workflow classes for a specific queue."""
    if queue not in _workflow_registry:
        _workflow_registry[queue] = []

    for workflow_class in workflows:
        if workflow_class not in _workflow_registry[queue]:
            _workflow_registry[queue].append(workflow_class)


def register_activities(queue: str, activities: list[Callable]) -> None:
    """Register activity functions for a specific queue."""
    if queue not in _activity_registry:
        _activity_registry[queue] = []

    for activity_func in activities:
        if activity_func not in _activity_registry[queue]:
            _activity_registry[queue].append(activity_func)


def register_for_queues(
    queues: list[str],
    workflows: list[type] = None,
    activities: list[Callable] = None,
) -> None:
    """Register workflows and activities for multiple queues at once."""
    for queue in queues:
        if workflows:
            register_workflows(queue, workflows)
        if activities:
            register_activities(queue, activities)


# =============================================================================
# Lazy Loading (separate for workflows and activities)
# =============================================================================


def _load_usage_temporal_registry(name: str) -> Callable[[], list] | None:
    """Load cloud usage Temporal hooks, with legacy EE compatibility."""
    for module_name in USAGE_TEMPORAL_MODULES:
        try:
            temporal_module = import_module(module_name)
        except ModuleNotFoundError as exc:
            # Treat only the candidate module (or one of its parents) as
            # optional.  A missing dependency imported *by* that module is a
            # real packaging error and must remain visible at worker startup.
            if not exc.name or not (
                module_name == exc.name or module_name.startswith(f"{exc.name}.")
            ):
                raise
            continue

        registry = getattr(temporal_module, name, None)
        if callable(registry):
            return registry

    return None


def _register_usage_temporal_workflows() -> None:
    """Register optional usage workflows without masking packaging failures."""
    get_workflows = _load_usage_temporal_registry("get_workflows")
    if get_workflows is not None:
        register_for_queues(
            queues=["default"],
            workflows=get_workflows(),
        )


def _register_usage_temporal_activities(log) -> None:
    """Register optional usage activities without masking packaging failures."""
    get_activities = _load_usage_temporal_registry("get_activities")
    if get_activities is not None:
        activities = get_activities()
        register_for_queues(
            queues=["default"],
            activities=activities,
        )
        log.info("registered_usage_metering_activities", count=len(activities))


def _ensure_workflows_registered() -> None:
    """
    Load workflows only. Does NOT import Django.
    Safe to call before Worker creation.
    """
    global _workflows_registered

    if _workflows_registered:
        return

    try:
        # Import only workflows (no Django)
        from tfc.temporal.experiments import get_workflows

        workflows = get_workflows()
        register_for_queues(
            queues=["tasks_l", "tasks_xl"],
            workflows=workflows,
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_experiment_workflows", error=str(e)
        )

    # Historical Vapi recording backfill (dedicated queue)
    try:
        from tfc.temporal.backfill.minimal_backfill import (
            get_workflows as get_vapi_backfill_workflows,
        )

        register_for_queues(
            queues=["backfill"], workflows=get_vapi_backfill_workflows()
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_vapi_backfill_workflows", error=str(e)
        )

    # Agent prompt optimiser workflows (tasks_xl)
    try:
        from tfc.temporal.agent_prompt_optimiser import (
            get_workflows as get_apo_workflows,
        )

        register_for_queues(
            queues=["tasks_xl"],
            workflows=get_apo_workflows(),
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_agent_prompt_optimiser_workflows", error=str(e)
        )

    # Dataset optimization workflows (tasks_xl)
    try:
        from tfc.temporal.dataset_optimization import get_workflows as get_do_workflows

        register_for_queues(
            queues=["tasks_xl"],
            workflows=get_do_workflows(),
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_dataset_optimization_workflows", error=str(e)
        )

    # Register evaluation workflows for tasks_s queue
    try:
        from tfc.temporal.evaluations.workflows import (
            RunEvaluationBatchWorkflow,
            RunEvaluationWorkflow,
        )

        register_for_queues(
            queues=["tasks_s", "default"],
            workflows=[RunEvaluationWorkflow, RunEvaluationBatchWorkflow],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_evaluation_workflows", error=str(e)
        )

    # Register per-task eval-task workflows for tasks_s queue
    try:
        from tfc.temporal.eval_tasks import get_workflows as get_eval_task_workflows

        register_for_queues(
            queues=["tasks_s", "default"],
            workflows=get_eval_task_workflows(),
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning("could_not_load_eval_task_workflows", error=str(e))

    # Register ground truth embedding workflows for tasks_xl queue
    try:
        from tfc.temporal.ground_truth.workflows import (
            GenerateGroundTruthEmbeddingsWorkflow,
        )

        register_for_queues(
            queues=["tasks_xl"],
            workflows=[GenerateGroundTruthEmbeddingsWorkflow],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_ground_truth_workflows", error=str(e)
        )

    # Register Imagine analysis workflows for tasks_xl queue
    try:
        from tfc.temporal.imagine.activities import (
            fetch_trace_data,
            run_llm_analysis,
            save_analysis_result,
        )
        from tfc.temporal.imagine.workflows import ImagineAnalysisWorkflow

        register_for_queues(
            queues=["tasks_xl"],
            workflows=[ImagineAnalysisWorkflow],
            activities=[fetch_trace_data, run_llm_analysis, save_analysis_result],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning("could_not_load_imagine_workflows", error=str(e))

    # Register Insight report workflows for tasks_xl queue
    try:
        from tfc.temporal.insights.activities import (
            insight_extract,
            insight_fail,
            insight_finish,
            insight_organise,
            insight_prepare,
            insight_retry_failed,
        )
        from tfc.temporal.insights.workflows import InsightReportWorkflow

        register_for_queues(
            queues=["tasks_xl"],
            workflows=[InsightReportWorkflow],
            activities=[
                insight_prepare,
                insight_extract,
                insight_retry_failed,
                insight_organise,
                insight_finish,
                insight_fail,
            ],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning("could_not_load_insight_workflows", error=str(e))

    # Workflow modules contain only Temporal and plain types at import
    # time. Entitlement and optional model code are resolved in activities.
    from tfc.temporal.topics import activities as topic_setup
    from tfc.temporal.topics import drain, enable, layout, refit, resort
    from tfc.temporal.topics.workflows import TopicSetupWorkflow

    register_for_queues(
        queues=["tasks_s"],
        workflows=[
            drain.TopicSweepWorkflow,
            drain.TopicDrainWorkflow,
            drain.TopicWarmExploreWorkflow,
            enable.TopicEnableWorkflow,
            enable.TopicLensBackfillWorkflow,
            enable.TopicLensGroupsPreviewWorkflow,
            resort.TopicResortWorkflow,
        ],
        activities=[
            drain.topics_sweep_projects,
            drain.topics_sweep_candidates,
            drain.topics_drain_batch,
            drain.topics_advance_watermark,
            drain.topics_mark_paused,
            drain.topics_warm_explore,
            enable.topics_enable_discover,
            enable.topics_enable_backfill_ids,
            enable.topics_enable_progress,
            enable.topics_enable_finish,
            enable.topics_enable_fail,
            enable.topics_lens_groups_preview,
            resort.topics_resort_lens,
            topic_setup.topics_setup_preview_fail,
        ],
    )
    register_for_queues(
        queues=["tasks_xl"],
        workflows=[
            TopicSetupWorkflow,
            layout.TopicLayoutWorkflow,
            layout.TopicLayoutPlaceWorkflow,
            refit.TopicRefitWorkflow,
        ],
        activities=[
            topic_setup.topics_setup_preview,
            topic_setup.topics_setup_preview_fail,
            layout.topics_layout_lens,
            layout.topics_layout_place_targets,
            refit.topics_refit_plan,
            refit.topics_refit_lens,
            refit.topics_emerging_lens,
            refit.topics_refit_end,
            refit.topics_refit_finish,
        ],
    )

    # Register change explanation workflows on the queue Insights reports use
    try:
        from tfc.temporal.why.activities import (
            why_behaviour,
            why_compare,
            why_decompose,
            why_events,
            why_explain,
            why_fail,
            why_save,
            why_series,
        )
        from tfc.temporal.why.types import QUEUE as WHY_QUEUE
        from tfc.temporal.why.workflows import WhyExplanationWorkflow

        register_for_queues(
            queues=[WHY_QUEUE],
            workflows=[WhyExplanationWorkflow],
            activities=[
                why_series,
                why_events,
                why_compare,
                why_decompose,
                why_explain,
                why_behaviour,
                why_save,
                why_fail,
            ],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning("could_not_load_why_workflows", error=str(e))

    # Register drop-in TaskRunnerWorkflow for all queues
    try:
        from simulate.temporal.constants import QUEUE_RUNNER
        from tfc.temporal.drop_in import TaskRunnerWorkflow

        register_for_queues(
            queues=[
                "default",
                "tasks_s",
                "tasks_l",
                "tasks_xl",
                "exact_aggregation",
                "trace_ingestion",
                "agent_compass",
                QUEUE_RUNNER,
            ],
            workflows=[TaskRunnerWorkflow],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning("could_not_load_dropin_workflow", error=str(e))

    # Jobs whose dead runs are marked failed by a local marker.
    from tfc.temporal.drop_in.marks_failed import (
        MARKS_FAILED_QUEUES,
        MarksFailedTaskWorkflow,
    )

    register_for_queues(
        queues=list(MARKS_FAILED_QUEUES), workflows=[MarksFailedTaskWorkflow]
    )

    from tfc.temporal.sql_workbench import SQLExecutionWorkflow, SQLRetentionWorkflow

    register_for_queues(
        queues=["exact_aggregation", "tasks_xl"],
        workflows=[SQLExecutionWorkflow, SQLRetentionWorkflow],
    )

    # Register simulate workflows for tasks_xl queue
    # Note: Test execution workflows have been removed - using Celery tasks instead
    try:
        from tfc.temporal.simulate.workflows import (
            AddScenarioColumnsWorkflow,
            AddScenarioRowsWorkflow,
            CreateDatasetScenarioWorkflow,
            CreateGraphScenarioWorkflow,
            CreateScriptScenarioWorkflow,
            ScenarioGenerationWorkflow,
        )

        register_for_queues(
            queues=["tasks_xl"],
            workflows=[
                ScenarioGenerationWorkflow,
                AddScenarioRowsWorkflow,
                AddScenarioColumnsWorkflow,
                CreateDatasetScenarioWorkflow,
                CreateScriptScenarioWorkflow,
                CreateGraphScenarioWorkflow,
            ],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning("could_not_load_simulate_workflows", error=str(e))

    # Native Skills jobs never share the generic task-workflow execution path.
    try:
        from tfc.temporal.skills_hub import get_workflows as get_skills_workflows

        register_for_queues(queues=["tasks_l"], workflows=get_skills_workflows())
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning("could_not_load_skills_workflows", error=str(e))

    # Register agent_playground graph execution workflow for tasks_l queue
    try:
        from tfc.temporal.agent_playground import get_workflows as get_ap_workflows

        register_for_queues(
            queues=["tasks_l"],
            workflows=get_ap_workflows(),
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_agent_playground_workflows", error=str(e)
        )

    # Register simulation orchestration workflows for tasks_l queue.
    # TestExecutionWorkflow: Parent orchestrator for test executions
    # RerunCoordinatorWorkflow: Parent orchestrator for call execution reruns
    # Registered separately from the ee.voice workflows below: their imports
    # of CallExecutionWorkflow are function-scoped (inside _launch_batch), so
    # this block has no IMPORT-TIME dependency on ee.voice and registration
    # succeeds on builds without the `voice` extra. At runtime, launching a
    # voice batch on such a build fails visibly with a non-retryable
    # ApplicationError (see _launch_batch in both workflows).
    try:
        from simulate.temporal.workflows.rerun_coordinator_workflow import (
            RerunCoordinatorWorkflow,
        )
        from simulate.temporal.workflows.test_execution_workflow import (
            TestExecutionWorkflow,
        )

        register_for_queues(
            queues=["tasks_l"],
            workflows=[
                TestExecutionWorkflow,
                RerunCoordinatorWorkflow,
            ],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_simulation_orchestration_workflows", error=str(e)
        )

    # Register voice call execution workflows for tasks_l queue.
    # CallExecutionWorkflow: Individual call lifecycle (outbound/inbound)
    # CallDispatcherWorkflow: Singleton rate limiter for call slots
    # These live under ee/, so this block is skipped on builds where the ee
    # code tree is stripped. Note: the workflow modules themselves import only
    # temporalio + simulate types at module level, so on a deps-stripped build
    # that still ships ee/ code they DO register — there, voice dispatch is
    # blocked up front by the shared voice simulation gate at every entry point.
    try:
        from ee.voice.temporal.workflows.call_dispatcher_workflow import (
            CallDispatcherWorkflow,
        )
        from ee.voice.temporal.workflows.call_execution_workflow import (
            CallExecutionWorkflow,
        )
        from ee.voice.temporal.workflows.phone_number_dispatcher_workflow import (
            PhoneNumberDispatcherWorkflow,
        )

        register_for_queues(
            queues=["tasks_l"],
            workflows=[
                CallExecutionWorkflow,
                CallDispatcherWorkflow,
                PhoneNumberDispatcherWorkflow,
            ],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_call_execution_workflows", error=str(e)
        )

    # Register the hosted simulation-runner workflow on its dedicated queue.
    # This workflow dispatches the released SDK to the simulation-runner worker
    # (plan §9); it runs on `simulation_runner`, not the native call queues.
    try:
        from simulate.temporal.constants import (
            QUEUE_RUNNER,
            QUEUE_RUNNER_POLL,
        )
        from simulate.temporal.workflows.agent_fix_issue_workflow import (
            AgentFixIssueWorkflow,
        )
        from simulate.temporal.workflows.agent_fix_verify_workflow import (
            AgentFixVerifyWorkflow,
        )
        from simulate.temporal.workflows.agent_fix_workflow import AgentFixWorkflow
        from simulate.temporal.workflows.agent_version_workflow import (
            AgentVersionWorkflow,
        )
        from simulate.temporal.workflows.certification_case_workflow import (
            CertificationCaseWorkflow,
        )
        from simulate.temporal.workflows.certification_workflow import (
            ProductionCertificationWorkflow,
        )
        from simulate.temporal.workflows.evidence_reproduce_workflow import (
            EvidenceReproduceWorkflow,
        )
        from simulate.temporal.workflows.hosted_harness_gateway_workflow import (
            DeferredHostedHarnessCancelWorkflow,
            HostedHarnessGatewayWorkflow,
        )
        from simulate.temporal.workflows.remote_browser_sweeper_workflow import (
            SweepOrphanRemoteBrowserSessionsWorkflow,
        )
        from simulate.temporal.workflows.simulation_runner_workflow import (
            SimulationRunnerWorkflow,
        )

        register_for_queues(
            queues=[QUEUE_RUNNER],
            workflows=[
                SimulationRunnerWorkflow,
                HostedHarnessGatewayWorkflow,
                DeferredHostedHarnessCancelWorkflow,
                ProductionCertificationWorkflow,
                CertificationCaseWorkflow,
                AgentFixWorkflow,
                AgentFixVerifyWorkflow,
                AgentFixIssueWorkflow,
                AgentVersionWorkflow,
                EvidenceReproduceWorkflow,
                SweepOrphanRemoteBrowserSessionsWorkflow,
            ],
        )
        register_for_queues(
            queues=["default"],
            workflows=[SweepOrphanRemoteBrowserSessionsWorkflow],
        )
        register_for_queues(
            queues=[QUEUE_RUNNER_POLL],
            workflows=[HostedHarnessGatewayWorkflow],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_simulation_runner_workflow", error=str(e)
        )

    # Register billing/usage workflows for default queue
    # UsageConsumerWorkflow (long-running singleton) + MonthlyResetWorkflow
    _register_usage_temporal_workflows()

    # Cloud Marketplace lifecycle consumer (long-running singleton)
    try:
        from tfc.temporal.marketplace.activities import (
            drain_gcp_marketplace_events_activity,
        )
        from tfc.temporal.marketplace.workflows import GCPMarketplaceConsumerWorkflow

        register_for_queues(
            queues=["default"],
            workflows=[GCPMarketplaceConsumerWorkflow],
            activities=[drain_gcp_marketplace_events_activity],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_gcp_marketplace_workflow", error=str(e)
        )

    try:
        from tfc.temporal.billing.workflows import MonthlyClosingWorkflow

        register_for_queues(
            queues=["tasks_s"],
            workflows=[MonthlyClosingWorkflow],
        )
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning(
            "could_not_load_monthly_closing_workflow", error=str(e)
        )

    # Webhooks dispatcher loops (webhooks DESIGN.md section 13.1)
    try:
        from webhooks.temporal import QUEUE as WEBHOOKS_QUEUE
        from webhooks.temporal import get_workflows as get_webhooks_workflows

        register_for_queues(queues=[WEBHOOKS_QUEUE], workflows=get_webhooks_workflows())
    except ImportError as e:
        from tfc.logging.temporal import get_logger

        get_logger(__name__).warning("could_not_load_webhooks_workflows", error=str(e))

    _workflows_registered = True


def _ensure_activities_registered() -> None:
    """
    Load activities. DOES import Django.
    Only call AFTER Worker creation (after workflow validation).
    """
    global _activities_registered

    if _activities_registered:
        return

    from tfc.logging.temporal import get_logger

    log = get_logger(__name__)

    try:
        # Import activities (has Django dependencies)
        from tfc.temporal.experiments import get_activities

        activities = get_activities()
        register_for_queues(
            queues=["tasks_l", "tasks_xl"],
            activities=activities,
        )

        # Status check activity also on tasks_s
        from tfc.temporal.experiments.activities import check_experiment_status_activity

        register_for_queues(
            queues=["tasks_s"],
            activities=[check_experiment_status_activity],
        )
    except ImportError as e:
        log.warning("could_not_load_experiment_activities", error=str(e))

    # Register evaluation activities for tasks_s queue
    try:
        from tfc.temporal.evaluations.activities import run_single_evaluation_activity

        register_for_queues(
            queues=["tasks_s", "default"],
            activities=[run_single_evaluation_activity],
        )
        log.info("registered_evaluation_activities", queues=["tasks_s", "default"])
    except ImportError as e:
        log.warning("could_not_load_evaluation_activities", error=str(e))

    # Register per-task eval-task activities for tasks_s queue
    try:
        from tfc.temporal.eval_tasks import get_activities as get_eval_task_activities

        register_for_queues(
            queues=["tasks_s", "default"],
            activities=get_eval_task_activities(),
        )
        log.info("registered_eval_task_activities", queues=["tasks_s", "default"])
    except ImportError as e:
        log.warning("could_not_load_eval_task_activities", error=str(e))

    # Register ground truth embedding activities for tasks_xl queue
    try:
        from tfc.temporal.ground_truth.activities import (
            generate_ground_truth_embeddings_activity,
        )

        register_for_queues(
            queues=["tasks_xl"],
            activities=[generate_ground_truth_embeddings_activity],
        )
        log.info("registered_ground_truth_embedding_activities", queues=["tasks_xl"])
    except ImportError as e:
        log.warning("could_not_load_ground_truth_activities", error=str(e))

    # Agent prompt optimiser activities (tasks_xl)
    try:
        from tfc.temporal.agent_prompt_optimiser import (
            get_activities as get_apo_activities,
        )

        register_for_queues(
            queues=["tasks_xl"],
            activities=get_apo_activities(),
        )
        log.info("registered_agent_prompt_optimiser_activities")
    except ImportError as e:
        log.warning("could_not_load_agent_prompt_optimiser_activities", error=str(e))

    # Register drop-in activities from @temporal_activity decorators
    try:
        # Import all modules that have @temporal_activity decorators
        # This triggers the decorators to register activities in _ACTIVITY_REGISTRY
        log.info("importing_temporal_activity_modules")
        _import_temporal_activity_modules()

        # Check what's in the registry after importing
        from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

        log.info(
            "activity_registry_loaded",
            count=len(_ACTIVITY_REGISTRY),
            sample=list(_ACTIVITY_REGISTRY.keys())[:10],
        )

        # Now get all the registered activities. Exact aggregation is excluded
        # from the generic queues so an accidental queue override cannot bypass
        # the production single-slot admission boundary. Keep only tasks_xl as
        # the explicit compatibility route for deployments not yet running the
        # dedicated worker.
        from simulate.temporal.constants import QUEUE_RUNNER
        from tfc.temporal.drop_in.decorator import get_temporal_activities

        drop_in_activities = get_temporal_activities()
        exact_aggregation_activities = get_temporal_activities(
            queue="exact_aggregation"
        )
        sql_activities = get_temporal_activities(queue="sql_workbench")
        runner_activities = get_temporal_activities(queue=QUEUE_RUNNER)
        dedicated_activities = {
            *exact_aggregation_activities,
            *runner_activities,
            *sql_activities,
        }
        generic_drop_in_activities = [
            registered_activity
            for registered_activity in drop_in_activities
            if registered_activity not in dedicated_activities
        ]
        tasks_xl_drop_in_activities = [
            registered_activity
            for registered_activity in drop_in_activities
            if registered_activity not in {*runner_activities, *sql_activities}
        ]
        log.info("registering_dropin_activities", count=len(drop_in_activities))

        # Keep exact reads and hosted-runner activities on their dedicated queues.
        register_for_queues(
            queues=[
                "default",
                "tasks_s",
                "tasks_l",
                "agent_compass",
                "trace_ingestion",
            ],
            activities=generic_drop_in_activities,
        )
        register_for_queues(
            queues=["tasks_xl"],
            activities=tasks_xl_drop_in_activities,
        )

        # Each marker runs as a local activity of the worker that runs its
        # job's MarksFailedTaskWorkflow, so it is registered on the job's queue.
        from tfc.temporal.drop_in.marks_failed import markers_by_queue

        for marker_queue, markers in markers_by_queue(_ACTIVITY_REGISTRY).items():
            register_activities(marker_queue, markers)

        # Exact graph reads have their own single-slot production worker.  Keep
        # this queue intentionally narrow: the generic workflow plus only the
        # activity whose decorator explicitly targets exact aggregation.
        register_for_queues(
            queues=["exact_aggregation"],
            activities=exact_aggregation_activities,
        )
        register_for_queues(queues=["sql_workbench"], activities=sql_activities)
        register_for_queues(
            queues=[QUEUE_RUNNER],
            activities=runner_activities,
        )
    except Exception as e:
        log.exception("could_not_load_dropin_activities", error=str(e))

    try:
        from tfc.temporal.skills_hub import get_activities as get_skills_activities

        register_for_queues(queues=["tasks_l"], activities=get_skills_activities())
        log.info("registered_skills_activities")
    except ImportError as e:
        log.warning("could_not_load_skills_activities", error=str(e))

    # Register agent_playground graph execution activities for tasks_l queue
    try:
        from tfc.temporal.agent_playground import get_activities as get_ap_activities

        register_for_queues(
            queues=["tasks_l"],
            activities=get_ap_activities(),
        )
        log.info("registered_agent_playground_activities")
    except ImportError as e:
        log.warning("could_not_load_agent_playground_activities", error=str(e))

    # Historical Vapi recording backfill (dedicated queue)
    try:
        from tfc.temporal.backfill.minimal_backfill import (
            get_activities as get_vapi_backfill_activities,
        )

        register_for_queues(
            queues=["backfill"], activities=get_vapi_backfill_activities()
        )
        log.info("registered_vapi_backfill_activities")
    except ImportError as e:
        log.warning("could_not_load_vapi_backfill_activities", error=str(e))

    # Register simulate activities for tasks_xl, tasks_l, and tasks_s queues
    # (tasks_s needed for scheduled cleanup workflows)
    try:
        from tfc.temporal.simulate.activities import (
            ALL_ACTIVITIES as SIMULATE_ACTIVITIES,
        )

        register_for_queues(
            queues=["tasks_xl", "tasks_l", "tasks_s"],
            activities=SIMULATE_ACTIVITIES,
        )
        log.info("registered_simulate_activities", count=len(SIMULATE_ACTIVITIES))
    except ImportError as e:
        log.warning("could_not_load_simulate_activities", error=str(e))

    # Register call execution activities
    # Small queue (tasks_s): Fast operations - phone acquisition, status updates, signals
    # Large queue (tasks_l): Provider interactions, monitoring, persistence
    # XL queue (tasks_xl): Long-running evaluations, client data fetch
    # Non-voice small activities (always available)
    try:
        from simulate.temporal.activities.small import (
            check_call_balance,
            persist_processing_skip_state,
            release_call_slot,
            report_workflow_error,
            request_call_slot,
            signal_call_analyzing,
            signal_call_completed,
            signal_slots_granted_batch,
            update_call_status,
        )

        register_for_queues(
            queues=["tasks_s"],
            activities=[
                update_call_status,
                persist_processing_skip_state,
                check_call_balance,
                signal_slots_granted_batch,
                request_call_slot,
                report_workflow_error,
            ],
        )
        register_for_queues(
            queues=["tasks_l"],
            activities=[
                release_call_slot,
                signal_call_analyzing,
                signal_call_completed,
            ],
        )
        log.info("registered_call_execution_small_activities", count=9)
    except ImportError as e:
        log.warning("could_not_load_call_execution_small_activities", error=str(e))

    # Hosted simulation-runner activities (plan §9) — dedicated queue. The
    # runner spawns the released SDK as a child process; these do not run on the
    # native voice queues.
    try:
        from simulate.temporal.activities.agent_fix import (
            advance_agent_fix_issue,
            advance_agent_fix_variations,
            close_agent_fix_issue,
            close_agent_fix_run,
            launch_agent_fix_sandbox,
            release_agent_fix_sandbox,
            watch_agent_fix_engine,
        )
        from simulate.temporal.activities.agent_fix_verify import (
            advance_agent_fix_verify,
            prepare_agent_fix_recheck,
        )
        from simulate.temporal.activities.agent_version import (
            check_agent_version,
            fail_agent_version,
            read_agent_version,
            snapshot_agent_version,
            supersede_agent_versions,
        )
        from simulate.temporal.activities.certification import (
            certification_advance_case,
            certification_cancel_case,
            certification_deliver_notifications,
            certification_finalize_campaign,
            certification_load_cases,
            certification_poll_case,
            certification_reconcile_case,
            certification_record_case_result,
            certification_submit_case,
            certification_submit_run,
        )
        from simulate.temporal.activities.evidence_reproduce import (
            advance_evidence_reproduce,
        )
        from simulate.temporal.activities.hosted_harness_gateway import (
            acquire_hosted_harness_slot,
            cancel_hosted_harness_attempt,
            cancel_waiting_hosted_harness_job,
            deferred_cancel_hosted_harness_attempt,
            launch_hosted_harness_job,
            poll_hosted_harness_attempt,
            record_hosted_harness_launch_failure,
            recover_hosted_harness_offline_delivery,
            recover_or_release_hosted_harness_launch,
        )
        from simulate.temporal.activities.hosted_runner import (
            acquire_hosted_runner_slot,
            build_runner_job,
            finalize_hosted_execution,
            release_hosted_runner_slot,
            run_hosted_sdk_job,
        )
        from simulate.temporal.activities.remote_browser_sweeper import (
            sweep_orphan_remote_browser_sessions,
        )
        from simulate.temporal.constants import (
            QUEUE_RUNNER,
            QUEUE_RUNNER_LAUNCH,
            QUEUE_RUNNER_POLL,
        )

        hosted_runner_activities: list[Callable] = [
            build_runner_job,
            acquire_hosted_runner_slot,
            release_hosted_runner_slot,
            run_hosted_sdk_job,
            finalize_hosted_execution,
            acquire_hosted_harness_slot,
            cancel_waiting_hosted_harness_job,
            recover_or_release_hosted_harness_launch,
            launch_hosted_harness_job,
            record_hosted_harness_launch_failure,
            poll_hosted_harness_attempt,
            recover_hosted_harness_offline_delivery,
            cancel_hosted_harness_attempt,
            deferred_cancel_hosted_harness_attempt,
            advance_agent_fix_variations,
            advance_agent_fix_issue,
            close_agent_fix_issue,
            advance_agent_fix_verify,
            prepare_agent_fix_recheck,
            launch_agent_fix_sandbox,
            watch_agent_fix_engine,
            release_agent_fix_sandbox,
            close_agent_fix_run,
            supersede_agent_versions,
            snapshot_agent_version,
            read_agent_version,
            check_agent_version,
            fail_agent_version,
            advance_evidence_reproduce,
            sweep_orphan_remote_browser_sessions,
            certification_load_cases,
            certification_submit_case,
            certification_advance_case,
            certification_submit_run,
            certification_poll_case,
            certification_reconcile_case,
            certification_record_case_result,
            certification_deliver_notifications,
            certification_cancel_case,
            certification_finalize_campaign,
        ]
        register_for_queues(
            queues=[QUEUE_RUNNER],
            activities=hosted_runner_activities,
        )
        register_for_queues(
            queues=["default"],
            activities=[sweep_orphan_remote_browser_sessions],
        )
        register_for_queues(
            queues=[QUEUE_RUNNER_LAUNCH],
            activities=[launch_hosted_harness_job, launch_agent_fix_sandbox],
        )
        register_for_queues(
            queues=[QUEUE_RUNNER_POLL],
            activities=[
                acquire_hosted_harness_slot,
                cancel_waiting_hosted_harness_job,
                recover_or_release_hosted_harness_launch,
                poll_hosted_harness_attempt,
                cancel_hosted_harness_attempt,
                record_hosted_harness_launch_failure,
            ],
        )
        log.info(
            "registered_hosted_runner_activities", count=len(hosted_runner_activities)
        )
    except ImportError as e:
        log.warning("could_not_load_hosted_runner_activities", error=str(e))

    # Voice small activities (Enterprise Edition)
    try:
        from ee.voice.temporal.activities.voice_small import (
            acquire_and_signal_phone_numbers_batch,
            acquire_phone_number,
            prepare_call,
            release_phone_number,
            release_phone_number_slot,
            request_phone_number_slot,
            sync_available_phone_numbers,
        )

        register_for_queues(
            queues=["tasks_s"],
            activities=[
                acquire_phone_number,
                prepare_call,
                request_phone_number_slot,
                acquire_and_signal_phone_numbers_batch,
                sync_available_phone_numbers,
            ],
        )
        register_for_queues(
            queues=["tasks_l"],
            activities=[
                release_phone_number,
                release_phone_number_slot,
            ],
        )
        log.info("registered_voice_small_activities", count=7)
    except ImportError as e:
        log.warning("could_not_load_voice_small_activities", error=str(e))

    try:
        from ee.voice.temporal.activities.voice_large import (
            calculate_conversation_metrics,
            deduct_call_cost,
            fetch_and_persist_call_result,
            initiate_call,
            monitor_call_until_complete,
        )

        register_for_queues(
            queues=["tasks_l"],
            activities=[
                initiate_call,
                monitor_call_until_complete,
                fetch_and_persist_call_result,
                deduct_call_cost,
                calculate_conversation_metrics,
            ],
        )
        log.info("registered_call_execution_large_activities", count=5)
    except ImportError as e:
        log.warning("could_not_load_call_execution_large_activities", error=str(e))

    # Non-voice XL activities (always available)
    try:
        from simulate.temporal.activities.xl import (
            run_simulate_evaluations,
            run_tool_call_evaluation,
        )

        register_for_queues(
            queues=["tasks_xl"],
            activities=[
                run_simulate_evaluations,
                run_tool_call_evaluation,
            ],
        )
        log.info("registered_call_execution_xl_activities", count=2)
    except ImportError as e:
        log.warning("could_not_load_call_execution_xl_activities", error=str(e))

    # Voice XL activities (Enterprise Edition)
    try:
        from ee.voice.temporal.activities.voice_xl import (
            calculate_voice_csat_score,
            fetch_client_call_data,
        )

        register_for_queues(
            queues=["tasks_xl"],
            activities=[
                fetch_client_call_data,
                calculate_voice_csat_score,
            ],
        )
        log.info("registered_voice_xl_activities", count=2)
    except ImportError as e:
        log.warning("could_not_load_voice_xl_activities", error=str(e))

    # Verified client call enrichment (Enterprise Edition)
    try:
        from ee.voice.temporal.activities.voice_xl import (
            fetch_verified_client_call_data,
        )

        register_for_queues(
            queues=["tasks_xl"],
            activities=[fetch_verified_client_call_data],
        )
        log.info("registered_verified_client_call_activities", count=1)
    except ImportError as e:
        log.warning("could_not_load_verified_client_call_activities", error=str(e))

    # Register bridge activities
    try:
        from ee.voice.temporal.activities.bridge import run_bridge

        register_for_queues(
            queues=["tasks_l"],
            activities=[run_bridge],
        )
        log.info("registered_bridge_activities")
    except ImportError as e:
        log.warning("could_not_load_bridge_activities", error=str(e))

    # Register test execution activities
    try:
        from simulate.temporal.activities.test_execution import (
            cancel_pending_calls,
            create_call_execution_records,
            create_call_execution_records_bounded,
            finalize_test_execution,
            get_unlaunched_call_ids,
            setup_test_execution,
            update_test_execution_counts,
        )

        register_for_queues(
            queues=["tasks_l"],
            activities=[
                setup_test_execution,
                create_call_execution_records,
                create_call_execution_records_bounded,
                get_unlaunched_call_ids,
                finalize_test_execution,
                cancel_pending_calls,
            ],
        )
        register_for_queues(
            queues=["tasks_s"],
            activities=[
                update_test_execution_counts,
            ],
        )
        log.info("registered_test_execution_activities", count=6)
    except ImportError as e:
        log.warning("could_not_load_test_execution_activities", error=str(e))

    # Register rerun activities for RerunCoordinatorWorkflow
    try:
        from simulate.temporal.activities.rerun import (
            cancel_rerun_calls,
            finalize_rerun_execution,
        )

        register_for_queues(
            queues=["tasks_l"],
            activities=[
                finalize_rerun_execution,
                cancel_rerun_calls,
            ],
        )
        log.info("registered_rerun_activities", count=2)
    except ImportError as e:
        log.warning("could_not_load_rerun_activities", error=str(e))

    # Register dataset optimization activities for tasks_xl queue
    try:
        from tfc.temporal.dataset_optimization.activities import (
            ALL_ACTIVITIES as DATASET_OPTIMIZATION_ACTIVITIES,
        )

        register_for_queues(
            queues=["tasks_xl"],  # Dataset optimization uses tasks_xl queue
            activities=DATASET_OPTIMIZATION_ACTIVITIES,
        )
        log.info(
            "registered_dataset_optimization_activities",
            count=len(DATASET_OPTIMIZATION_ACTIVITIES),
        )
    except ImportError as e:
        log.warning("could_not_load_dataset_optimization_activities", error=str(e))

    # Register billing activities (Stripe usage reporting)
    try:
        from tfc.temporal.billing import get_activities as get_billing_activities

        billing_activities = get_billing_activities()
        register_for_queues(
            queues=["default", "tasks_l", "tasks_s"],
            activities=billing_activities,
        )
        log.info("registered_billing_activities", count=len(billing_activities))
    except ImportError as e:
        log.warning("could_not_load_billing_activities", error=str(e))

    # Register usage metering activities (consumer, sync, monthly reset)
    _register_usage_temporal_activities(log)

    # Webhooks dispatcher activities (webhooks DESIGN.md section 13.1)
    try:
        from webhooks.temporal import QUEUE as WEBHOOKS_QUEUE
        from webhooks.temporal import get_activities as get_webhooks_activities

        webhooks_activities = get_webhooks_activities()
        register_for_queues(queues=[WEBHOOKS_QUEUE], activities=webhooks_activities)
        log.info("registered_webhooks_activities", count=len(webhooks_activities))
    except ImportError as e:
        log.warning("could_not_load_webhooks_activities", error=str(e))

    _activities_registered = True


def _import_temporal_activity_modules() -> None:
    """
    Import all modules that contain @temporal_activity decorated functions.
    This ensures they're registered in the decorator's _ACTIVITY_REGISTRY.
    """
    from tfc.logging.temporal import get_logger

    log = get_logger(__name__)

    for module_name in TEMPORAL_ACTIVITY_MODULES:
        try:
            __import__(module_name)
            log.debug("module_imported", module=module_name)
        except ImportError as e:
            log.debug("module_import_failed", module=module_name, error=str(e))
        except Exception as e:
            log.warning("module_import_error", module=module_name, error=str(e))


# =============================================================================
# Retrieval Functions (separate for workflows and activities)
# =============================================================================


def get_workflows_for_queue(queue: str) -> list[type]:
    """
    Get workflow classes for a queue.
    Does NOT import Django - safe to call before Worker creation.
    """
    _ensure_workflows_registered()
    return _workflow_registry.get(queue, [])


def get_activities_for_queue(queue: str) -> list[Callable]:
    """
    Get activity functions for a queue.
    DOES import Django - only call when setting up Worker activities.
    """
    _ensure_activities_registered()
    return _activity_registry.get(queue, [])


def get_all_queues() -> list[str]:
    """Get product queues that have registered workflows or activities.

    Excludes ``backfill``: that queue is opt-in via
    ``start_vapi_backfill_worker`` / ``start_backfill_worker`` only. Multi-queue
    workers must not poll it (sync activities need a dedicated executor, and the
    Vapi rate limiter is process-local).
    """
    _ensure_workflows_registered()
    _ensure_activities_registered()
    queues = set(list(_workflow_registry.keys()) + list(_activity_registry.keys()))
    queues.discard("backfill")
    return list(queues)


def get_all_workflows() -> list[type]:
    """Get all unique workflow classes across all queues."""
    _ensure_workflows_registered()
    all_workflows = []
    seen = set()
    for workflows in _workflow_registry.values():
        for w in workflows:
            if w not in seen:
                all_workflows.append(w)
                seen.add(w)
    return all_workflows


def get_all_activities() -> list[Callable]:
    """Get all unique activity functions across all queues."""
    _ensure_activities_registered()
    all_activities = []
    seen = set()
    for activities in _activity_registry.values():
        for a in activities:
            if a not in seen:
                all_activities.append(a)
                seen.add(a)
    return all_activities


def get_registry_info() -> dict:
    """Get debug info about the registry."""
    _ensure_workflows_registered()
    _ensure_activities_registered()
    return {
        "workflows": {
            queue: [w.__name__ for w in workflows]
            for queue, workflows in _workflow_registry.items()
        },
        "activities": {
            queue: [a.__name__ for a in activities]
            for queue, activities in _activity_registry.items()
        },
    }


__all__ = [
    "register_workflows",
    "register_activities",
    "register_for_queues",
    "get_workflows_for_queue",
    "get_activities_for_queue",
    "get_all_queues",
    "get_all_workflows",
    "get_all_activities",
    "get_registry_info",
]
