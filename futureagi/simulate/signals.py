import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from model_hub.models.error_localizer_model import (
    ErrorLocalizerSource,
    ErrorLocalizerStatus,
    ErrorLocalizerTask,
)
from simulate.models import (
    AgentVersion,
    EvidenceImport,
    EvidenceImportCase,
    HarnessAgentVersionRuntime,
    HarnessBenchmarkImport,
    HarnessNudge,
    HarnessSourceReview,
    HarnessSourceScenarioGeneration,
    HostedHarnessConversation,
    HostedHarnessJob,
    ReadinessFixRun,
    SimulateAsk,
)
from simulate.services import erasure as _erasure  # noqa: F401
from simulate.utils.websocket_notifications import (
    EnvironmentUpdateResource,
    schedule_agent_runtime_update,
    schedule_environment_update,
)
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationJob,
    TraceInvestigationReport,
)

logger = logging.getLogger(__name__)

_HARNESS_JOB_NOTIFY_FIELDS = frozenset(
    {
        "state",
        "current_stage",
        "cancel_requested_at",
        "cancel_reason",
        "completed_count",
        "failed_count",
        "stage_outputs",
        "payload",
        "failure",
        "terminal_at",
        "test_execution",
        "test_execution_id",
        "run_test",
        "run_test_id",
        "content_updated_at",
        "cost_final_at",
        "fix_cost_usd",
        "fix_eval_cost_usd",
        "agent_version",
        "agent_version_id",
        "environment_version",
        "environment_version_id",
        "suite_version",
        "suite_version_id",
        "name",
        "deleted",
    }
)
_CONVERSATION_NOTIFY_FIELDS = frozenset(
    {
        "state",
        "current_stage",
        "event_acked_through",
        "command_acked_through",
        "next_message_sequence",
        "blocking_input",
        "active_invocation_id",
        "latest_workspace_digest",
        "latest_scenario_count",
    }
)
_SOURCE_REVIEW_NOTIFY_FIELDS = frozenset({"state", "revision", "acceptance"})
_READINESS_FIX_NOTIFY_FIELDS = frozenset(
    {"state", "state_changed_at", "finished_at", "autosave"}
)
_AGENT_RUNTIME_NOTIFY_FIELDS = frozenset(
    {"preflight_status", "preflighted_at", "check_started_at"}
)
_EVIDENCE_IMPORT_NOTIFY_FIELDS = frozenset(
    {
        "drafting_job",
        "drafting_job_id",
        "drafting_stopped_at",
        "drafting_batches_done",
        "check_suite_version",
        "check_suite_version_id",
        "check_environment_version",
        "check_environment_version_id",
    }
)
_EVIDENCE_IMPORT_CASE_NOTIFY_FIELDS = frozenset(
    {"status", "reproduction", "reason_code"}
)
_BENCHMARK_IMPORT_NOTIFY_FIELDS = frozenset(
    {"status", "locked_at", "parity_matched", "job_failure"}
)
_ASK_NOTIFY_FIELDS = frozenset({"status", "stop_cause"})
_INVESTIGATION_JOB_NOTIFY_FIELDS = frozenset(
    {"state", "current_report", "current_report_id"}
)
_INVESTIGATION_REPORT_NOTIFY_FIELDS = frozenset(
    {"grouping_status", "execution_status", "is_current"}
)
_ERROR_LOCALIZER_NOTIFY_FIELDS = frozenset({"status"})
_ERROR_LOCALIZER_TERMINAL_STATUSES = frozenset(
    {
        ErrorLocalizerStatus.COMPLETED,
        ErrorLocalizerStatus.FAILED,
        ErrorLocalizerStatus.SKIPPED,
    }
)


def _should_notify(
    created: bool, update_fields, relevant_fields: frozenset[str]
) -> bool:
    if created or update_fields is None:
        return True
    return bool(relevant_fields.intersection(update_fields))


@receiver(post_save, sender=AgentVersion, dispatch_uid="harness_agent_version_saved")
def _agent_version_saved(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw:
        return
    # Fires on every AgentVersion save platform-wide: only a creation or a save that
    # can have set status ACTIVE goes on.
    if not created and update_fields is not None and "status" not in update_fields:
        return
    status = instance.status
    if not created and status != AgentVersion.StatusChoices.ACTIVE:
        return
    version_id, definition_id = instance.id, instance.agent_definition_id

    def saved():
        from simulate.services.harness_agent_changes import on_agent_version_saved

        try:
            on_agent_version_saved(
                version_id, definition_id=definition_id, status=status, created=created
            )
        except Exception:  # noqa: BLE001 - never raised into the save
            logger.exception(
                "harness_agent_version_saved_failed version=%s", version_id
            )

    transaction.on_commit(saved)


@receiver(
    post_save, sender=HostedHarnessJob, dispatch_uid="ws_hosted_harness_job_saved"
)
def _hosted_harness_job_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw or instance.fix_run_id is not None or instance.verify_of_id is not None:
        return
    if not _should_notify(created, update_fields, _HARNESS_JOB_NOTIFY_FIELDS):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.HARNESS_JOB,
        environment_id=instance.environment_id or instance.id,
        job_id=instance.id,
        run_test_id=instance.run_test_id,
        test_execution_id=instance.test_execution_id,
        state=instance.state,
        stage=instance.current_stage,
    )


@receiver(
    post_save,
    sender=HostedHarnessConversation,
    dispatch_uid="ws_hosted_harness_conversation_saved",
)
def _hosted_harness_conversation_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw or not _should_notify(created, update_fields, _CONVERSATION_NOTIFY_FIELDS):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.CONVERSATION,
        environment_id=instance.job_id,
        job_id=instance.job_id,
        state=instance.state,
        stage=instance.current_stage,
    )


@receiver(
    post_save,
    sender=HarnessSourceReview,
    dispatch_uid="ws_harness_source_review_saved",
)
def _harness_source_review_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw or not _should_notify(created, update_fields, _SOURCE_REVIEW_NOTIFY_FIELDS):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.SOURCE_REVIEW,
        environment_id=instance.owner_id,
        review_id=instance.id,
        state=instance.state,
    )


@receiver(
    post_save,
    sender=HarnessSourceScenarioGeneration,
    dispatch_uid="ws_harness_source_generation_saved",
)
def _harness_source_generation_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw:
        return
    review = instance._state.fields_cache.get("review")
    if review is None:
        return
    schedule_environment_update(
        organization_id=review.organization_id,
        workspace_id=review.workspace_id,
        resource=EnvironmentUpdateResource.SOURCE_GENERATION,
        environment_id=review.owner_id,
        review_id=instance.review_id,
        state=instance.state,
    )


@receiver(
    post_save,
    sender=ReadinessFixRun,
    dispatch_uid="ws_readiness_fix_run_saved",
)
def _readiness_fix_run_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw or not _should_notify(created, update_fields, _READINESS_FIX_NOTIFY_FIELDS):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.VERSIONING,
        environment_id=instance.job_id,
        state=instance.state,
    )


@receiver(post_save, sender=HarnessNudge, dispatch_uid="ws_harness_nudge_saved")
def _harness_nudge_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw or not _should_notify(created, update_fields, frozenset({"state"})):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.VERSIONING,
        environment_id=instance.job_id,
        state=instance.state,
    )


@receiver(
    post_save,
    sender=HarnessAgentVersionRuntime,
    dispatch_uid="ws_harness_agent_runtime_saved",
)
def _harness_agent_runtime_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw or not _should_notify(created, update_fields, _AGENT_RUNTIME_NOTIFY_FIELDS):
        return
    schedule_agent_runtime_update(instance)


@receiver(post_save, sender=EvidenceImport, dispatch_uid="ws_evidence_import_saved")
def _evidence_import_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw:
        return
    if created and instance.drafting_job_id is None:
        return
    if not _should_notify(created, update_fields, _EVIDENCE_IMPORT_NOTIFY_FIELDS):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.EVIDENCE_IMPORT,
        environment_id=instance.environment_id,
        import_id=instance.id,
    )


@receiver(
    post_save,
    sender=EvidenceImportCase,
    dispatch_uid="ws_evidence_import_case_saved",
)
def _evidence_import_case_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw:
        return
    if created and instance.status == EvidenceImportCase.Status.PENDING:
        return
    if not _should_notify(created, update_fields, _EVIDENCE_IMPORT_CASE_NOTIFY_FIELDS):
        return
    evidence_import = instance._state.fields_cache.get("evidence_import")
    if evidence_import is not None:
        organization_id = evidence_import.organization_id
        workspace_id = evidence_import.workspace_id
        environment_id = evidence_import.environment_id
    else:
        meta = (
            EvidenceImport._base_manager.filter(id=instance.evidence_import_id)
            .values("organization_id", "workspace_id", "environment_id")
            .first()
        )
        if meta is None:
            return
        organization_id = meta["organization_id"]
        workspace_id = meta["workspace_id"]
        environment_id = meta["environment_id"]
    schedule_environment_update(
        organization_id=organization_id,
        workspace_id=workspace_id,
        resource=EnvironmentUpdateResource.EVIDENCE_IMPORT,
        environment_id=environment_id,
        import_id=instance.evidence_import_id,
        state=instance.status,
    )


@receiver(
    post_save,
    sender=HarnessBenchmarkImport,
    dispatch_uid="ws_harness_benchmark_import_saved",
)
def _harness_benchmark_import_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw or not _should_notify(
        created, update_fields, _BENCHMARK_IMPORT_NOTIFY_FIELDS
    ):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.BENCHMARK_IMPORT,
        environment_id=instance.environment_job_id,
        import_id=instance.id,
        state=instance.status,
    )


@receiver(post_save, sender=SimulateAsk, dispatch_uid="ws_simulate_ask_saved")
def _simulate_ask_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if raw or not _should_notify(created, update_fields, _ASK_NOTIFY_FIELDS):
        return
    selection = instance.selection if isinstance(instance.selection, dict) else {}
    run_ids = selection.get("run_ids") or []
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.RUN_ASK,
        ask_id=instance.id,
        test_execution_id=run_ids[0] if run_ids else None,
        state=instance.status,
    )


@receiver(
    post_save,
    sender=TraceInvestigationJob,
    dispatch_uid="ws_simulation_investigation_job_saved",
)
def _simulation_investigation_job_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if (
        raw
        or instance.workload_type != InvestigationWorkload.SIMULATION_TEST_EXECUTION
        or instance.test_execution_id is None
    ):
        return
    if not _should_notify(created, update_fields, _INVESTIGATION_JOB_NOTIFY_FIELDS):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.DEBUG_ANALYSIS,
        test_execution_id=instance.test_execution_id,
        call_execution_id=instance.call_execution_id,
        state=instance.state,
    )


@receiver(
    post_save,
    sender=TraceInvestigationReport,
    dispatch_uid="ws_simulation_investigation_report_saved",
)
def _simulation_investigation_report_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if (
        raw
        or instance.workload_type != InvestigationWorkload.SIMULATION_TEST_EXECUTION
        or instance.test_execution_id is None
    ):
        return
    if not _should_notify(created, update_fields, _INVESTIGATION_REPORT_NOTIFY_FIELDS):
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.DEBUG_ANALYSIS,
        test_execution_id=instance.test_execution_id,
        state=instance.grouping_status,
    )


@receiver(
    post_save,
    sender=ErrorLocalizerTask,
    dispatch_uid="ws_simulation_error_localizer_saved",
)
def _simulation_error_localizer_ws_notify(
    sender, instance, created, raw=False, update_fields=None, **kwargs
):
    if (
        raw
        or instance.source != ErrorLocalizerSource.SIMULATE
        or instance.status not in _ERROR_LOCALIZER_TERMINAL_STATUSES
    ):
        return
    if not _should_notify(created, update_fields, _ERROR_LOCALIZER_NOTIFY_FIELDS):
        return
    metadata = instance.metadata if isinstance(instance.metadata, dict) else {}
    call_execution_id = metadata.get("call_execution_id")
    if not call_execution_id:
        return
    schedule_environment_update(
        organization_id=instance.organization_id,
        workspace_id=instance.workspace_id,
        resource=EnvironmentUpdateResource.SIMULATION_RUN,
        call_execution_id=call_execution_id,
        state=instance.status,
    )
