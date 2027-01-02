import json
import time
import uuid
from typing import TYPE_CHECKING, Any

import structlog
from django.db import (
    InterfaceError,
    OperationalError,
    close_old_connections,
    transaction,
)
from django.db.models import Q
from django.utils import timezone

from accounts.models import workspace
from accounts.models.workspace import Workspace
from agentic_eval.core.utils.functions import detect_input_type
from agentic_eval.core_evals.fi_utils.token_count_helper import usage_cost
from model_hub.services.localization_errors import LocalizationFailure
from tfc.utils.evaluation_denials import UsageRefused, record_usage_limit_denial
from tfc.utils.media_tools import MediaToolUnavailable
from tfc.utils.safe_traceback import sanitized_exception_traceback

logger = structlog.get_logger(__name__)
try:
    from ee.evals.localizer.claude_harness import create_localizer as ErrorLocalizer
except ImportError:
    # Activity-aware stub: runs inside Temporal evaluation activities.
    from tfc.ee_stub import _ee_activity_stub

    ErrorLocalizer = _ee_activity_stub("ErrorLocalizer")
from analytics.utils import (
    MixpanelEvents,
    MixpanelSources,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from evaluations.engine.instance import resolve_pass_threshold
from model_hub.models.choices import CellStatus, ModelChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.error_localizer_model import (
    ErrorLocalizerSource,
    ErrorLocalizerStatus,
    ErrorLocalizerTask,
)
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.evaluation import Evaluation
from model_hub.models.run_prompt import RunPrompter
from model_hub.services.error_localizer_service import should_run_error_localizer
from model_hub.utils.api_log_config import parse_api_log_config
from model_hub.views.develop_optimiser import DevelopOptimizer
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.experiment_runner import ExperimentRunner
from sdk.utils.helpers import _get_api_call_type
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.temporal import temporal_activity
from tfc.utils.distributed_locks import distributed_lock_manager

# Distributed state management for tracking running evaluations across instances
from tfc.utils.distributed_state import evaluation_tracker
from tfc.utils.error_codes import get_error_for_api_status
from tracer.models.observation_span import EvalLogger

if TYPE_CHECKING:
    from simulate.models.eval_config import SimulateEvalConfig
    from simulate.models.test_execution import CallExecution
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.project import Project

try:
    from ee.usage.models.usage import APICallLog
except ImportError:
    APICallLog = None
try:
    from ee.usage.utils.usage_entries import (
        log_and_deduct_cost_for_api_request,
        refund_cost_for_api_call,
    )
except ImportError:
    log_and_deduct_cost_for_api_request = None
    refund_cost_for_api_call = None


_EVAL_EXECUTION_FAILED_MESSAGE = (
    "Evaluation failed before completing. Please rerun this cell."
)
_RUNNING_CELL_STATUSES = (CellStatus.RUNNING.value, StatusType.RUNNING.value)


def _fail_running_eval_cells(
    user_eval_metric, message: str = _EVAL_EXECUTION_FAILED_MESSAGE
) -> int:
    """Flip still-running cells for ``user_eval_metric`` to ERROR and mark a
    still-running metric as FAILED so unhandled errors do not leave cells loading."""
    updated = 0
    try:
        from model_hub.models.experiments import ExperimentsTable
        from model_hub.utils.eval_cell_status import mark_eval_cells_stopped

        metric_id = getattr(user_eval_metric, "id", None)
        dataset_id = getattr(user_eval_metric, "dataset_id", None)
        org_id = getattr(user_eval_metric, "organization_id", None)
        if metric_id is not None and dataset_id is not None:
            updated += mark_eval_cells_stopped(user_eval_metric, reason=message)
            if org_id is not None:
                target_dataset_ids = {dataset_id}
                source_id = getattr(user_eval_metric, "source_id", None)
                if source_id:
                    experiments = ExperimentsTable.objects.filter(
                        user_eval_template_ids=user_eval_metric,
                        dataset_id=dataset_id,
                        dataset__organization_id=org_id,
                        snapshot_dataset__organization_id=org_id,
                        snapshot_dataset__deleted=False,
                        deleted=False,
                    ).values_list("id", "snapshot_dataset_id")
                    for exp_id, snapshot_id in experiments:
                        if str(exp_id) == str(source_id) and snapshot_id is not None:
                            target_dataset_ids.add(snapshot_id)
                col_ids = list(
                    Column.objects.filter(
                        Q(
                            source=SourceChoices.EVALUATION.value,
                            source_id=str(metric_id),
                        )
                        | Q(
                            source__in=[
                                SourceChoices.EXPERIMENT_EVALUATION.value,
                                SourceChoices.OPTIMISATION_EVALUATION.value,
                            ],
                            source_id__endswith=f"-sourceid-{metric_id}",
                        )
                        | Q(
                            source=SourceChoices.EVALUATION_REASON.value,
                            source_id__endswith=f"-sourceid-{metric_id}",
                        ),
                        dataset_id__in=target_dataset_ids,
                        dataset__organization_id=org_id,
                        deleted=False,
                    ).values_list("id", flat=True)
                )
                if col_ids:
                    updated += Cell.objects.filter(
                        column_id__in=col_ids,
                        status__in=_RUNNING_CELL_STATUSES,
                        deleted=False,
                    ).update(
                        status=CellStatus.ERROR.value,
                        value=message,
                        value_infos={"reason": message},
                    )
        if metric_id is not None:
            UserEvalMetric.objects.filter(
                id=metric_id, status=StatusType.RUNNING.value
            ).update(status=StatusType.FAILED.value)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup on failure path
        logger.warning(
            "fail_running_eval_cells_error",
            eval_metric_id=str(getattr(user_eval_metric, "id", "")),
            error_type=type(exc).__name__,
        )
    return updated


def _fail_running_batch_cells(
    column_id,
    row_ids,
    runner_params=None,
    message: str = _EVAL_EXECUTION_FAILED_MESSAGE,
) -> int:
    """Flip still-running eval and reason cells for a failed eval batch to ERROR.

    ``column_id`` passed to ``process_eval_batch_async_task`` is the experiment
    output column (``source=experiment``), not the evaluation column. Resolve the
    corresponding eval and paired reason columns from ``runner_params`` so we
    never overwrite experiment output cells and actually clear stuck eval cells.
    """
    params = runner_params or {}
    metric_id = params.get("user_eval_metric_id")
    if not metric_id or not row_ids:
        return 0
    try:
        from model_hub.services.experiment_utils import is_user_eval_stopped

        if is_user_eval_stopped(metric_id):
            return 0

        exp_dataset_id = params.get("experiment_dataset_id")
        if exp_dataset_id and column_id:
            eval_col_ids = list(
                Column.objects.filter(
                    source=SourceChoices.EXPERIMENT_EVALUATION.value,
                    source_id=f"{exp_dataset_id}-{column_id}-sourceid-{metric_id}",
                    deleted=False,
                ).values_list("id", flat=True)
            )
        else:
            eval_col_ids = list(
                Column.objects.filter(
                    source=SourceChoices.EVALUATION.value,
                    source_id=str(metric_id),
                    deleted=False,
                ).values_list("id", flat=True)
            )
        if not eval_col_ids:
            return 0

        reason_col_ids = list(
            Column.objects.filter(
                source=SourceChoices.EVALUATION_REASON.value,
                source_id__in=[
                    f"{col_id}-sourceid-{metric_id}" for col_id in eval_col_ids
                ],
                deleted=False,
            ).values_list("id", flat=True)
        )
        target_col_ids = eval_col_ids + reason_col_ids
        return Cell.objects.filter(
            column_id__in=target_col_ids,
            row_id__in=row_ids,
            status__in=_RUNNING_CELL_STATUSES,
            deleted=False,
        ).update(
            status=CellStatus.ERROR.value,
            value=message,
            value_infos={"reason": message},
        )
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup on failure path
        logger.warning(
            "fail_running_batch_cells_error",
            column_id=str(column_id),
            error_type=type(exc).__name__,
        )
        return 0


def _mark_cells_usage_limit_error(user_eval_metric, usage_check):
    """Write ERROR cells for this eval when a pre-check fails.

    Used for credit/usage denials and OSS agent-eval entitlement blocks.
    Pre-checks often fail *before* EvaluationRunner creates RUNNING cells, so
    we must upsert ERROR cells for every dataset row — not only flip RUNNING.
    Otherwise the UI shows empty columns instead of the same error treatment
    as other eval failures.

    Structured `value_infos` lets the frontend render a credit/entitlement
    message + upgrade CTA (see ErrorCellRenderer).
    """
    try:
        from django.db.models import Q

        from model_hub.views.eval_runner import bulk_update_or_create_cells

        # Dataset evals: Column.source_id == uem.id, source = 'evaluation'.
        # Experiment evals: one column per (prompt_config, dataset snapshot,
        # uem) with source = 'experiment_evaluation' and
        # source_id like '{...}-sourceid-{uem.id}'. We need to catch both.
        eval_columns = Column.objects.filter(
            Q(source=SourceChoices.EVALUATION.value, source_id=str(user_eval_metric.id))
            | Q(
                source=SourceChoices.EXPERIMENT_EVALUATION.value,
                source_id__endswith=f"-sourceid-{user_eval_metric.id}",
            ),
            dataset_id=user_eval_metric.dataset_id,
            dataset__organization_id=user_eval_metric.organization_id,
            deleted=False,
        )
        eval_column_ids = list(eval_columns.values_list("id", flat=True))
        if not eval_column_ids:
            return

        # Reason columns only exist for dataset evals. Experiments render
        # reason inline inside the eval cell's value_infos, so there is no
        # separate experiment_evaluation_reason column source.
        reason_column_ids = list(
            Column.objects.filter(
                source=SourceChoices.EVALUATION_REASON.value,
                source_id__endswith=f"-sourceid-{user_eval_metric.id}",
                dataset_id=user_eval_metric.dataset_id,
                dataset__organization_id=user_eval_metric.organization_id,
                deleted=False,
            ).values_list("id", flat=True)
        )

        dataset_id = user_eval_metric.dataset_id
        if not dataset_id:
            return

        row_ids = list(
            Row.objects.filter(dataset_id=dataset_id, deleted=False).values_list(
                "id", flat=True
            )
        )
        if not row_ids:
            return

        upgrade_cta = None
        cta = getattr(usage_check, "upgrade_cta", None)
        if cta is not None:
            upgrade_cta = cta.model_dump() if hasattr(cta, "model_dump") else dict(cta)

        value_infos = {
            "error_code": usage_check.error_code or "USAGE_LIMIT_EXCEEDED",
            "reason": usage_check.reason or "Usage limit exceeded",
            "dimension": usage_check.dimension,
            "current_usage": usage_check.current_usage,
            "limit": usage_check.limit,
            "upgrade_cta": upgrade_cta,
        }
        display = usage_check.reason or "Usage limit exceeded"
        new_values = {
            "status": CellStatus.ERROR.value,
            "value": display,
            "value_infos": value_infos,
        }

        updated = 0
        created = 0
        eval_column_id_set = set(eval_column_ids)
        for column_id in eval_column_ids + reason_column_ids:
            u, c = bulk_update_or_create_cells(
                row_ids,
                column_id,
                dataset_id,
                new_values,
                user_eval_metric_id=str(user_eval_metric.id),
                skip_completed=True,
                preserve_existing_value=column_id in eval_column_id_set,
            )
            updated += u
            created += c

        logger.info(
            "usage_limit_error_marked_on_cells",
            eval_id=str(user_eval_metric.id),
            cells_updated=updated,
            cells_created=created,
            error_code=usage_check.error_code,
        )
    except Exception as exc:
        # Surfacing the limit is a UX enhancement — never let it mask the
        # original failure.
        logger.warning(
            "failed_to_mark_cells_usage_limit_error",
            eval_id=str(user_eval_metric.id),
            error=str(exc),
        )


_IN_PROGRESS_RUN_PROMPT_STATUSES = (
    StatusType.QUEUED.value,
    StatusType.RUNNING.value,
    StatusType.PROCESSING.value,
    StatusType.EDITING.value,
    StatusType.PARTIAL_RUN.value,
)


def _has_in_progress_run_prompt_dependency(dataset, columns_used, row_ids=None) -> bool:
    """Return True if any referenced RUN_PROMPT column has an active RunPrompter.

    Checks the RunPrompter lifecycle status (covering queued, running,
    processing, editing, and partial-run states) in a single batched ``id__in``
    query. ``NotStarted`` runners and orphan ``CellStatus.RUNNING`` cells on
    already-settled runners are intentionally excluded so dependent evaluations
    are never deferred indefinitely.
    """
    prompt_columns = [
        column
        for column in columns_used
        if column.source == SourceChoices.RUN_PROMPT.value
    ]
    if not prompt_columns:
        return False

    prompt_source_ids = [
        column.source_id for column in prompt_columns if column.source_id
    ]
    if not prompt_source_ids:
        return False

    return RunPrompter.objects.filter(
        id__in=prompt_source_ids,
        status__in=_IN_PROGRESS_RUN_PROMPT_STATUSES,
    ).exists()


def process_single_evaluation(user_eval_metric):
    """
    Process a single evaluation with distributed locking and state tracking.

    This function uses distributed locks and state management to:
    - Prevent duplicate processing across multiple instances
    - Propagate cancel signals across all instances
    - Track running evaluations in Redis for visibility
    """
    eval_id = user_eval_metric.id

    logger.info(
        "process_single_evaluation_starting",
        eval_id=str(eval_id),
        dataset_id=(
            str(user_eval_metric.dataset.id) if user_eval_metric.dataset else None
        ),
        instance_id=evaluation_tracker.instance_id,
    )

    # Check if evaluation is already running and request cancellation if needed
    # This works across all instances via Redis
    if evaluation_tracker.is_running(eval_id):
        running_info = evaluation_tracker.get_running_info(eval_id)
        logger.info(
            "process_single_evaluation_already_running",
            eval_id=str(eval_id),
            running_on=running_info.instance_id if running_info else "unknown",
            current_instance=evaluation_tracker.instance_id,
        )
        evaluation_tracker.request_cancel(eval_id, reason="New evaluation requested")

    rows = Row.objects.filter(dataset=user_eval_metric.dataset, deleted=False)
    properties = get_mixpanel_properties(
        eval=user_eval_metric.template,
        org=user_eval_metric.organization,
        source=MixpanelSources.DATASET.value,
        dataset=user_eval_metric.dataset,
        count=rows.count(),
    )
    track_mixpanel_event(MixpanelEvents.EVAL_RUN_STARTED.value, properties)

    # Agent-type evals need the ee/ AgentEvaluator. Gate via the capability
    # service (self-hosted runs them on user-keyed models; deployment mode
    # alone must not deny) — deny only on capability denial, or genuinely
    # absent ee code before the service is configured.
    if getattr(user_eval_metric.template, "eval_type", "") == "agent":
        _agent_denied = False
        _agent_check_unavailable = False
        try:
            from tfc.capabilities import service as capability_service

            if capability_service.is_configured():
                _decision = capability_service.check(
                    "agentic_eval",
                    org_id=str(user_eval_metric.organization.id),
                )
                if not _decision.allowed:
                    if (
                        getattr(_decision, "reason_code", None)
                        == "RESOLVER_UNAVAILABLE"
                    ):
                        _agent_check_unavailable = True
                    else:
                        _agent_denied = True
            else:
                from tfc.ee_loader import has_ee

                _agent_denied = not has_ee("ee.evals")
        except Exception:
            # Permission checks fail closed. Do not fall back to has_ee()
            # (True on every build shipping ee/) — refuse as transient so the
            # activity can retry instead of permanently marking a plan denial.
            logger.exception("agentic_eval_capability_check_failed")
            _agent_check_unavailable = True

        if _agent_check_unavailable:
            user_eval_metric.status = StatusType.FAILED.value
            UserEvalMetric.objects.filter(id=user_eval_metric.id).update(
                status=StatusType.FAILED.value
            )
            _err_msg = (
                "Unable to verify plan entitlements for agent evaluations. "
                "Please try again."
            )

            # Mark cells as error so the UI doesn't stay stuck on loading if all
            # retries fail; a passing retry overwrites these cells normally.
            class _UnavailableErrInfo:
                error_code = "ENTITLEMENT_CHECK_UNAVAILABLE"
                reason = _err_msg
                dimension = ""
                current_usage = 0
                limit = 0
                upgrade_cta = None

            _mark_cells_usage_limit_error(user_eval_metric, _UnavailableErrInfo())
            raise UsageRefused(_err_msg, code="ENTITLEMENT_CHECK_UNAVAILABLE")

        if _agent_denied:
            user_eval_metric.status = StatusType.FAILED.value
            UserEvalMetric.objects.filter(id=user_eval_metric.id).update(
                status=StatusType.FAILED.value
            )
            _err_msg = (
                "Agent evaluations are not available on your plan. "
                "Use LLM-as-a-Judge or Code evaluations instead."
            )

            # Mark cells as error so the UI doesn't stay stuck on loading
            class _ErrInfo:
                error_code = "ENTITLEMENT_DENIED"
                reason = _err_msg
                dimension = ""
                current_usage = 0
                limit = 0
                upgrade_cta = None

            _mark_cells_usage_limit_error(user_eval_metric, _ErrInfo())
            raise UsageRefused(_err_msg, code="ENTITLEMENT_DENIED")

    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        check_usage = None
    from sdk.utils.helpers import _without_unconfigured_jev_label

    column_model = user_eval_metric.model or ModelChoices.TURING_LARGE.value
    # Can only remove the Jev label from what the column gives.
    api_call_type = _without_unconfigured_jev_label(
        _get_api_call_type(column_model),
        column_model,
        user_eval_metric.template,
        user_eval_metric.config,
    )
    if check_usage is not None:
        usage_check = check_usage(str(user_eval_metric.organization.id), api_call_type)
        if not usage_check.allowed:
            user_eval_metric.status = StatusType.FAILED.value
            UserEvalMetric.objects.filter(id=user_eval_metric.id).update(
                status=StatusType.FAILED.value
            )
            _mark_cells_usage_limit_error(user_eval_metric, usage_check)
            record_usage_limit_denial(user_eval_metric.organization.id, usage_check)
            raise UsageRefused.from_check(usage_check)

    # Stamp which eval version will run — pinned version wins, else the
    # template default (EvalTemplateVersion.objects.resolve_for_metric).
    source_configs = {
        "dataset_id": str(user_eval_metric.dataset.id),
        "source": "dataset",
    }
    from evaluations.engine.version_switch import (
        build_from_version_enabled,
        resolve_version_for_tracking,
    )

    version = resolve_version_for_tracking(
        lambda: EvalTemplateVersion.objects.resolve_for_metric(user_eval_metric),
        path="tasks.user_evaluation.process_single_evaluation",
        pinned=bool(getattr(user_eval_metric, "pinned_version_id", None)),
        eval_id=str(getattr(user_eval_metric, "id", "")),
    )
    if version:
        from model_hub.services.eval_template_as_of import (
            validate_pinned_version_template,
        )

        if build_from_version_enabled():
            validate_pinned_version_template(
                version, getattr(user_eval_metric, "template_id", None)
            )
        source_configs["version_id"] = str(version.id)
        source_configs["version_number"] = version.version_number

    runner = EvaluationRunner(
        user_eval_metric_id=user_eval_metric.id,
        is_only_eval=True,
        source="dataset_evaluation",
        source_id=user_eval_metric.template.id,
        source_configs=source_configs,
        actor_user_id=getattr(user_eval_metric, "user_id", None),
    )
    cols_used = runner._get_all_column_ids_being_used()

    columns_used = Column.objects.filter(id__in=cols_used)

    # Mark evaluation as running in distributed state (visible to all instances)
    evaluation_tracker.mark_running(
        eval_id,
        runner_info={
            "dataset_id": str(user_eval_metric.dataset.id),
            "template": (
                user_eval_metric.template.name if user_eval_metric.template else None
            ),
            "type": "single_evaluation",
        },
    )

    try:
        skip_process = _has_in_progress_run_prompt_dependency(
            user_eval_metric.dataset, columns_used
        )
        if skip_process:
            logger.info(
                "process_single_evaluation_waiting_on_prompt",
                eval_id=str(user_eval_metric.id),
            )

        if not skip_process:
            # Inject distributed cancel checker into runner if it supports it
            if hasattr(runner, "_check_cancel_callback"):
                runner._check_cancel_callback = lambda: (
                    evaluation_tracker.should_cancel(eval_id)
                )
            logger.info(
                "process_single_evaluation_running",
                eval_id=str(eval_id),
            )
            runner.run_prompt()
            logger.info(
                "process_single_evaluation_completed",
                eval_id=str(eval_id),
            )
        else:
            logger.info(
                "process_single_evaluation_skipped_dependent_prompt",
                eval_id=str(user_eval_metric.id),
            )
            now = timezone.now()
            user_eval_metric.status = StatusType.NOT_STARTED.value
            UserEvalMetric.objects.filter(id=user_eval_metric.id).update(
                status=StatusType.NOT_STARTED.value,
                updated_at=now,
            )
    except Exception as e:
        logger.error(
            "process_single_evaluation_error",
            eval_id=str(eval_id),
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        _fail_running_eval_cells(user_eval_metric)
        raise
    finally:
        # Always mark as completed and clear any cancel flags
        evaluation_tracker.mark_completed(eval_id)
        evaluation_tracker.clear_cancel_flag(eval_id)
        logger.debug(
            "process_single_evaluation_cleanup_done",
            eval_id=str(eval_id),
        )


def process_experiment_evaluation(user_eval_metric):
    """
    Process an experiment evaluation with distributed locking and state tracking.

    Uses experiment's source_id as the tracking key since multiple evaluations
    can be part of the same experiment.
    """
    experiment_id = user_eval_metric.source_id
    tracking_key = f"experiment_{experiment_id}"

    logger.info(
        "process_experiment_evaluation_starting",
        experiment_id=str(experiment_id),
        eval_metric_id=str(user_eval_metric.id),
        instance_id=evaluation_tracker.instance_id,
    )

    from model_hub.services.experiment_submit import (
        mark_results_in_cells,
        recorded_run_scores,
    )

    if recorded_run_scores(experiment_id, user_eval_metric.id):
        # Picked up between the save of a run and its start: that run scores it,
        # and scoring it here as well would be paid for twice.
        logger.info(
            "process_experiment_evaluation_left_to_recorded_run",
            experiment_id=str(experiment_id),
            eval_metric_id=str(user_eval_metric.id),
        )
        return

    # Check if experiment is already running and request cancellation if needed
    if evaluation_tracker.is_running(tracking_key):
        running_info = evaluation_tracker.get_running_info(tracking_key)
        logger.info(
            "process_experiment_evaluation_already_running",
            experiment_id=str(experiment_id),
            running_on=running_info.instance_id if running_info else "unknown",
            current_instance=evaluation_tracker.instance_id,
        )
        evaluation_tracker.request_cancel(
            tracking_key, reason="New experiment evaluation requested"
        )

    rows = Row.objects.filter(dataset=user_eval_metric.dataset, deleted=False)
    properties = get_mixpanel_properties(
        eval=user_eval_metric.template,
        org=user_eval_metric.organization,
        source=MixpanelSources.EXPERIMENT.value,
        dataset=user_eval_metric.dataset,
        count=rows.count(),
        experiment_id=user_eval_metric.source_id,
    )
    track_mixpanel_event(MixpanelEvents.EVAL_RUN_STARTED.value, properties)

    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        check_usage = None
    from sdk.utils.helpers import _without_unconfigured_jev_label

    column_model = user_eval_metric.model or ModelChoices.TURING_LARGE.value
    if user_eval_metric.template.template_type == "composite":
        # A composite's children choose their own models and are each checked when they run.
        api_call_type = _get_api_call_type(column_model)
    else:
        # Can only remove the Jev label from what the column gives.
        api_call_type = _without_unconfigured_jev_label(
            _get_api_call_type(column_model),
            column_model,
            user_eval_metric.template,
            user_eval_metric.config,
        )
    if check_usage is not None:
        usage_check = check_usage(str(user_eval_metric.organization.id), api_call_type)
        if not usage_check.allowed:
            user_eval_metric.status = StatusType.FAILED.value
            UserEvalMetric.objects.filter(id=user_eval_metric.id).update(
                status=StatusType.FAILED.value
            )
            _mark_cells_usage_limit_error(user_eval_metric, usage_check)
            record_usage_limit_denial(user_eval_metric.organization.id, usage_check)
            raise UsageRefused.from_check(usage_check)

    runner = ExperimentRunner(experiment_id=user_eval_metric.source_id)
    runner.load_experiment()

    # Mark experiment as running in distributed state
    evaluation_tracker.mark_running(
        tracking_key,
        runner_info={
            "experiment_id": str(experiment_id),
            "eval_metric_id": str(user_eval_metric.id),
            "type": "experiment_evaluation",
        },
    )

    try:
        # Inject distributed cancel checker into runner if it supports it
        if hasattr(runner, "_check_cancel_callback"):
            runner._check_cancel_callback = lambda: evaluation_tracker.should_cancel(
                tracking_key
            )

        # These scores go to the result cells only, never to a recorded run.
        mark_results_in_cells(experiment_id)
        runner.run_additional_evaluations([user_eval_metric.id])

        # Check if all evaluations for this experiment are finished. An eval
        # whose every cell failed ends FAILED; it is finished too, and each
        # cell holds its reason.
        experiment = runner.experiment
        all_evals_completed = all(
            eval.status in (StatusType.COMPLETED.value, StatusType.FAILED.value)
            for eval in experiment.user_eval_template_ids.filter(deleted=False).all()
        )
        if all_evals_completed:
            experiment.status = StatusType.COMPLETED.value
            experiment.save(update_fields=["status"])
            logger.info(
                "process_experiment_evaluation_all_completed",
                experiment_id=str(experiment_id),
            )
        else:
            logger.info(
                "process_experiment_evaluation_partial_complete",
                experiment_id=str(experiment_id),
            )
    except Exception as e:
        logger.error(
            "process_experiment_evaluation_error",
            experiment_id=str(experiment_id),
            eval_metric_id=str(user_eval_metric.id),
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        _fail_running_eval_cells(user_eval_metric)
        raise
    finally:
        # Always mark as completed and clear any cancel flags
        evaluation_tracker.mark_completed(tracking_key)
        evaluation_tracker.clear_cancel_flag(tracking_key)
        logger.debug(
            "process_experiment_evaluation_cleanup_done",
            experiment_id=str(experiment_id),
        )


def _is_ambiguous_dispatch_error(exc: BaseException) -> bool:
    """True when Temporal may have accepted the start before the error occurred."""
    try:
        from temporalio.exceptions import TimeoutError as TemporalTimeoutError
        from temporalio.service import RPCError, RPCStatusCode

        ambiguous_rpc_statuses = {
            RPCStatusCode.DEADLINE_EXCEEDED,
            RPCStatusCode.UNKNOWN,
            RPCStatusCode.CANCELLED,
            RPCStatusCode.INTERNAL,
            RPCStatusCode.ABORTED,
            RPCStatusCode.DATA_LOSS,
        }
    except ImportError:
        TemporalTimeoutError = ()  # type: ignore[assignment,misc]
        RPCError = ()  # type: ignore[assignment,misc]
        ambiguous_rpc_statuses = set()

    ambiguous_types = (
        TimeoutError,
        ConnectionResetError,
        BrokenPipeError,
        ConnectionAbortedError,
    )
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ambiguous_types) or isinstance(
            current, TemporalTimeoutError
        ):
            return True
        if isinstance(current, RPCError) and current.status in ambiguous_rpc_statuses:
            return True
        current = current.__cause__ or current.__context__
    return False


@temporal_activity(time_limit=3600, queue="default")
def execute_evaluation():
    from tfc.temporal.drop_in.runner import is_workflow_already_started

    close_old_connections()
    try:
        # Get evaluations that need to be processed - single ORM call
        all_evaluations = list(
            UserEvalMetric.objects.filter(
                status__in=[
                    StatusType.NOT_STARTED.value,
                    StatusType.EXPERIMENT_EVALUATION.value,
                    StatusType.OPTIMIZATION_EVALUATION.value,
                ]
            ).all()[:30]
        )

        if not all_evaluations:
            logger.info("No evaluations to process")
            return

        # Update status for all evaluations
        all_eval_ids = [metric.id for metric in all_evaluations]
        UserEvalMetric.objects.filter(id__in=all_eval_ids).update(
            status=StatusType.RUNNING.value
        )

        # Prepare data for processing - check status directly
        evaluations_to_process: list[dict[str, str]] = []
        for metric in all_evaluations:
            eval_id = str(metric.id)

            if metric.status == StatusType.NOT_STARTED.value:
                evaluations_to_process.append({"type": "single", "eval_id": eval_id})
            elif metric.status == StatusType.EXPERIMENT_EVALUATION.value:
                evaluations_to_process.append(
                    {"type": "experiment", "eval_id": eval_id}
                )
            elif metric.status == StatusType.OPTIMIZATION_EVALUATION.value:
                evaluations_to_process.append(
                    {"type": "optimization", "eval_id": eval_id}
                )

        batch_id = uuid.uuid4().hex[:12]
        queued_ids: set[str] = set()
        ambiguous_ids: set[str] = set()
        try:
            for eval_task in evaluations_to_process:
                eval_id = eval_task["eval_id"]
                task_id = f"user-eval-{eval_id}-{batch_id}"
                try:
                    process_evaluation_single_task.apply_async(
                        args=(eval_task,), task_id=task_id
                    )
                    queued_ids.add(eval_id)
                except Exception as exc:  # noqa: BLE001 - external Temporal dispatch boundary; retries once with same task_id or re-raises
                    if is_workflow_already_started(exc):
                        queued_ids.add(eval_id)
                        continue
                    logger.warning(
                        "execute_evaluation_dispatch_retry",
                        eval_id=eval_id,
                        task_id=task_id,
                        error_type=type(exc).__name__,
                    )
                    # Record ambiguity before touching the DB so a DB blip during
                    # the status check cannot drop the guard and double-bill.
                    if _is_ambiguous_dispatch_error(exc):
                        ambiguous_ids.add(eval_id)
                    # If the workflow already completed and moved status off RUNNING,
                    # do not retry with ALLOW_DUPLICATE or reset it.
                    if not UserEvalMetric.objects.filter(
                        id=eval_id, status=StatusType.RUNNING.value
                    ).exists():
                        queued_ids.add(eval_id)
                        ambiguous_ids.discard(eval_id)
                        continue
                    # Retry once with the same task_id so an accepted start whose
                    # reply was lost returns WorkflowAlreadyStartedError instead of
                    # being reset and billed twice under a fresh id.
                    try:
                        process_evaluation_single_task.apply_async(
                            args=(eval_task,), task_id=task_id
                        )
                        queued_ids.add(eval_id)
                        ambiguous_ids.discard(eval_id)
                    except Exception as retry_exc:
                        if is_workflow_already_started(retry_exc):
                            queued_ids.add(eval_id)
                            ambiguous_ids.discard(eval_id)
                            continue
                        if _is_ambiguous_dispatch_error(retry_exc):
                            ambiguous_ids.add(eval_id)
                        raise
        except Exception:
            # Restore only evaluations that were not started (or ambiguously timed out).
            skip_reset = queued_ids | ambiguous_ids
            for metric in all_evaluations:
                if str(metric.id) not in skip_reset:
                    UserEvalMetric.objects.filter(
                        id=metric.id, status=StatusType.RUNNING.value
                    ).update(status=metric.status)
            raise

    except Exception as e:
        logger.error(
            "execute_evaluation_failed",
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        raise


@temporal_activity(time_limit=3600, queue="tasks_l")
def process_evaluation_single_task(evaluation):
    close_old_connections()

    if evaluation.get("type") == "summary_run":
        from model_hub.services.experiment_summary import process_summary_result

        try:
            return process_summary_result(evaluation["result_id"])
        finally:
            close_old_connections()

    # External evaluator runs are persisted runs rather than UserEvalMetric
    # records.  Keep this dispatch ahead of the metric lookup: the publisher
    # intentionally sends only the run id, so falling through would raise a
    # misleading KeyError for ``eval_id`` and leave the child queued forever.
    if evaluation.get("type") == "stored_run":
        from model_hub.services.external_run_evaluations import (
            process_stored_run_evaluation,
        )

        try:
            return process_stored_run_evaluation(evaluation["run_id"])
        finally:
            close_old_connections()

    from evaluations.engine.version_switch import build_from_version_enabled

    # Only join pinned_version when building from saved versions is enabled so
    # switch-off version-table outages stay inside resolve_version_for_tracking.
    metric_related = (
        ("dataset", "template", "pinned_version")
        if build_from_version_enabled()
        else ("dataset", "template")
    )
    eval_obj = UserEvalMetric.objects.select_related(*metric_related).get(
        id=evaluation["eval_id"]
    )
    logger.info(f"Processing evaluation {eval_obj.id}")

    if evaluation["type"] == "single":
        # Composite evals need the composite runner, not the single-eval one
        if eval_obj.template and eval_obj.template.template_type == "composite":
            from model_hub.tasks.composite_runner import CompositeEvaluationRunner

            composite_runner = CompositeEvaluationRunner(
                user_eval_metric_id=str(eval_obj.id),
            )
            composite_runner.run_prompt()
        else:
            process_single_evaluation(eval_obj)
    elif evaluation["type"] == "experiment":
        process_experiment_evaluation(eval_obj)
    elif evaluation["type"] == "optimization":
        runner = DevelopOptimizer(
            optim_obj_id=eval_obj.source_id,
        )
        runner.create_column()
        runner.run_feedback_eval(runner.old_column, eval_obj)
        runner.run_feedback_eval(runner.new_column, eval_obj)

    close_old_connections()


@temporal_activity(time_limit=3600, queue="default")
def error_localizer_task():
    """
    Celery task to run error localization on evaluation results.
    Processes all pending tasks concurrently using multithreading.
    """
    logger.info("Starting error localization task")
    try:
        # Get the IDs of the pending tasks
        pending_task_ids = list(
            ErrorLocalizerTask.objects.filter(
                status=ErrorLocalizerStatus.PENDING
            ).values_list("id", flat=True)[:50]
        )

        if not pending_task_ids:
            logger.info("No pending error localization tasks found")
            return

        # Update the status of all pending tasks to RUNNING
        ErrorLocalizerTask.objects.filter(id__in=pending_task_ids).update(
            status=ErrorLocalizerStatus.RUNNING
        )

        # Fetch the pending tasks for processing
        pending_tasks = ErrorLocalizerTask.objects.filter(id__in=pending_task_ids)

        # Process tasks concurrently
        # with ThreadPoolExecutor(max_workers=10) as executor:
        #     futures = []
        #     for pending_task in pending_tasks:
        #         futures.append(executor.submit(process_single_error_localization, pending_task.id))

        #     # Wait for all futures to complete
        #     for future in as_completed(futures):
        #         try:
        #             future.result()
        #         except Exception as e:
        #             logger.error(f"Error in processing task: {str(e)}")

        for pending_task in pending_tasks:
            pending_task.mark_as_running()
            process_single_error_localization.apply_async(args=(pending_task.id,))

    except Exception as e:
        logger.error(f"Error in error_localizer_task: {str(e)}")


@temporal_activity(time_limit=3600, queue="tasks_xl")
def process_eval_batch_async_task(column_id, row_ids, runner_params):
    """
    Process a batch of rows for evaluation asynchronously.
    This task recreates the EvaluationRunner with all params and processes the batch.

    Args:
        column_id: UUID string of the evaluation column
        dataset_id: UUID string of the dataset
        row_ids: List of row UUID strings to process in this batch
        runner_params: Dictionary containing all EvaluationRunner initialization params
    """
    close_old_connections()
    try:
        logger.info(f"Processing batch of {len(row_ids)} rows for column {column_id}")

        # Get experiment_dataset if provided
        experiment_dataset = None
        if runner_params.get("experiment_dataset_id"):
            from model_hub.models.experiments import ExperimentDatasetTable

            experiment_dataset_uuid = uuid.UUID(runner_params["experiment_dataset_id"])
            experiment_dataset = ExperimentDatasetTable.objects.get(
                id=experiment_dataset_uuid
            )

        # Get optimize if provided
        optimize = None
        if runner_params.get("optimize_id"):
            from model_hub.models.develop_optimisation import OptimizationDataset

            optimize_uuid = uuid.UUID(runner_params["optimize_id"])
            optimize = OptimizationDataset.objects.get(id=optimize_uuid)

        # Get the column object from column_id
        if column_id and isinstance(column_id, str):
            column_id = uuid.UUID(column_id)
            column = Column.objects.get(id=column_id)
        else:
            column = None

        # Branch on template_type: composites need a separate runner that
        # fans out each row across child evals and writes linked
        # Evaluation rows. Single evals go through the existing
        # EvaluationRunner path untouched.
        metric_for_dispatch = UserEvalMetric.objects.select_related("template").get(
            id=runner_params["user_eval_metric_id"]
        )

        if metric_for_dispatch.template.template_type == "composite":
            from model_hub.tasks.composite_runner import CompositeEvaluationRunner

            composite_runner = CompositeEvaluationRunner(
                user_eval_metric_id=runner_params["user_eval_metric_id"],
                experiment_dataset=experiment_dataset,
                column=column if experiment_dataset else None,
                optimize=optimize,
                source=runner_params.get("source"),
                source_id=runner_params.get("source_id"),
                source_configs=runner_params.get("source_configs", {}),
            )
            composite_runner.run_prompt(row_ids=row_ids)
            logger.info(
                f"Completed composite batch of {len(row_ids)} rows for column {column_id}"
            )
            return

        # Create EvaluationRunner instance with all params
        runner_kwargs = {
            "user_eval_metric_id": runner_params["user_eval_metric_id"],
            "experiment_dataset": experiment_dataset,
            "optimize": optimize,
            "is_only_eval": runner_params.get("is_only_eval", False),
            "format_output": runner_params.get("format_output", False),
            "cancel_event": runner_params.get("cancel_event"),
            "futureagi_eval": runner_params.get("futureagi_eval", False),
            "protect": runner_params.get("protect", False),
            "protect_flash": runner_params.get("protect_flash", False),
            "source": runner_params.get("source"),
            "source_id": runner_params.get("source_id"),
            "source_configs": runner_params.get("source_configs", {}),
        }

        # Pass column parameter only for experiments (matching experiment_runner.py pattern)
        if experiment_dataset:
            runner_kwargs["column"] = column
        if runner_params.get("actor_user_id") is not None:
            runner_kwargs["actor_user_id"] = runner_params["actor_user_id"]

        runner = EvaluationRunner(**runner_kwargs)

        # Call run_prompt with the batch row_ids to process this batch
        # This will handle initialization, processing, and status checking
        runner.run_prompt(row_ids=row_ids)

        logger.info(
            f"Completed processing batch of {len(row_ids)} rows for column {column_id}"
        )

    except Exception as e:  # noqa: BLE001 - task boundary; sanitized log
        logger.error(
            "process_eval_batch_async_task_failed",
            column_id=str(column_id),
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        _fail_running_batch_cells(column_id, row_ids, runner_params)
    finally:
        close_old_connections()


def _get_input_type(input):
    """Determine input types for a dictionary of inputs."""
    input_type = {}
    for key, value in input.items():
        input_type[key] = detect_input_type(value).get("type", "text")
    return input_type


def _validate_error_localizer_fields(rule_prompt, input_data, eval_result):
    """
    Validate required fields for error localization.
    Returns (status, error_message) tuple.
    If validation fails, returns FAILED status with appropriate error message.
    """
    missing_fields = []
    if not rule_prompt:
        missing_fields.append("rule_prompt")
    if not input_data:
        missing_fields.append("input_data")
    if eval_result is None:
        missing_fields.append("eval_result")

    if missing_fields:
        error_msg = f"Missing required fields: {', '.join(missing_fields)}"
        # Expected, handled: localizer is skipped (FAILED status persisted) when
        # required fields are absent (e.g. no eval_result). Warning, not error.
        logger.warning(f"ErrorLocalizerTask validation failed - {error_msg}")
        return ErrorLocalizerStatus.FAILED, error_msg

    return ErrorLocalizerStatus.PENDING, ""


def _has_localized_segments(error_analysis: dict | list | None) -> bool:
    if not error_analysis:
        return False
    if isinstance(error_analysis, dict):
        return any(isinstance(v, list) and v for v in error_analysis.values())
    if isinstance(error_analysis, list):
        return bool(error_analysis)
    return True


def trigger_error_localization_for_column(
    eval_template: EvalTemplate,
    config: dict,
    required_field: list,
    mapping: list,
    eval_result: Any,
    response: dict,
    cell: Cell,
    log_id: str | None = None,
    eval_config: dict | None = None,
) -> None:
    """
    Helper function to create ErrorLocalizerTask records for cells.

    `config` is the per-evaluator prepared config (used for input variables
    and rule_prompt fallback). `eval_config` is the caller's runtime config
    (typically ``UserEvalMetric.config``) so the pass_threshold resolver can
    honour ``run_config`` overrides instead of the template default the
    prepared config carries.
    """
    input_data_dict = {}
    required_keys = []

    if eval_template.name == "Deterministic Evals":
        input_variables = config.get("input", [])
        for idx, input_variable in enumerate(input_variables):
            input_data_dict[f"variable_{idx + 1}"] = input_variable

    else:
        if isinstance(required_field, list):
            for idx, field in enumerate(required_field):
                if field == "required_keys":
                    required_keys = mapping[idx]
                    break

        if required_keys and isinstance(required_keys, list):
            for idx, field in enumerate(required_field):
                if field in required_keys:
                    input_data_dict[field] = mapping[idx]

    input_type_dict = _get_input_type(input_data_dict)
    input_keys = list(input_data_dict.keys())
    rule_prompt = (
        config.get("rule_prompt") or eval_template.criteria or eval_template.description
    )

    cell = Cell.objects.select_related(
        "dataset", "dataset__organization", "dataset__workspace"
    ).get(id=cell.id)
    workspace = cell.dataset.workspace
    if not workspace:
        workspace = Workspace.objects.get(
            organization=cell.dataset.organization, is_default=True, is_active=True
        )

    task_exists = ErrorLocalizerTask.objects.filter(source_id=cell.id).exists()

    # Validate required fields before creating/updating task
    initial_status, error_message = _validate_error_localizer_fields(
        rule_prompt, input_data_dict, eval_result
    )

    pass_threshold = resolve_pass_threshold(eval_template, eval_config)

    if task_exists:
        task = ErrorLocalizerTask.objects.get(source_id=cell.id)
        metadata = task.metadata or {}
        metadata.update({"log_id": log_id, "pass_threshold": pass_threshold})
        task.eval_result = eval_result
        task.eval_explanation = response.get("reason", "")
        task.input_data = input_data_dict
        task.input_keys = input_keys
        task.input_types = input_type_dict
        task.status = initial_status
        task.rule_prompt = rule_prompt
        task.error_message = error_message
        task.metadata = metadata
        task.save()

    else:
        task = ErrorLocalizerTask(
            eval_template=eval_template,
            source=ErrorLocalizerSource.DATASET,
            source_id=cell.id,
            input_data=input_data_dict,
            input_keys=input_keys,
            input_types=input_type_dict,
            eval_result=eval_result,
            eval_explanation=response.get("reason", ""),
            rule_prompt=rule_prompt,
            organization=cell.dataset.organization,
            workspace=workspace,
            metadata={"log_id": log_id, "pass_threshold": pass_threshold},
            status=initial_status,
            error_message=error_message,
        )
        task.save()

    logger.info(f"Created ErrorLocalizerTask for cell {cell.id}")


# Statement-level PostgreSQL failures (a statement timeout or cancel, or a
# dropped connection Django reopens) that the span trigger retries in place.
_TRANSIENT_DB_ERRORS = (OperationalError, InterfaceError)
SPAN_LOCALIZATION_ATTEMPTS = 3
SPAN_LOCALIZATION_RETRY_DELAY_SECONDS = 0.5


def trigger_error_localization_for_span(
    eval_template: EvalTemplate,
    eval_logger: EvalLogger,
    value: Any,
    mapping: dict,
    eval_explanation: str,
    log_id: str | None = None,
    eval_config: dict | None = None,
    *,
    observation_span: "ObservationSpan",
) -> None:
    """Create or refresh localization for an accepted span result.

    Runs after the evaluator persisted the result, so nothing raised here
    reaches the caller. Deliberate refusals log a WARNING. Once the entry is
    completed nothing else retries localization, so a transient database
    failure is retried here.

    Each attempt checks the span's context in one short transaction or
    savepoint and writes in another. Input types are detected between the two,
    outside any transaction: detection fetches every URL-shaped mapping value
    over the network, and an open transaction would hold a pooled connection
    and table locks for the whole fetch. A refused entry never fetches, and a
    retried write reuses the types already detected.
    """
    log_context = {
        "eval_logger_id": str(eval_logger.id),
        "span_id": str(observation_span.id),
    }
    span_context: dict[str, Any] = {
        "eval_template": eval_template,
        "eval_logger": eval_logger,
        "observation_span": observation_span,
    }
    input_types = None
    for attempt in range(1, SPAN_LOCALIZATION_ATTEMPTS + 1):
        try:
            if input_types is None:
                with transaction.atomic():
                    if _resolve_span_localization_workspace(**span_context) is None:
                        return
                input_types = _get_input_type(mapping)
            with transaction.atomic():
                # The owning task is read again: its project may have been
                # deleted while the media was being fetched.
                target_workspace = _resolve_span_localization_workspace(**span_context)
                if target_workspace is None:
                    return
                _create_or_refresh_span_localization(
                    eval_template=eval_template,
                    eval_logger=eval_logger,
                    project=observation_span.project,
                    target_workspace=target_workspace,
                    value=value,
                    mapping=mapping,
                    input_types=input_types,
                    eval_explanation=eval_explanation,
                    log_id=log_id,
                    eval_config=eval_config,
                )
        except _TRANSIENT_DB_ERRORS as e:
            if attempt < SPAN_LOCALIZATION_ATTEMPTS:
                logger.warning(
                    "error_localizer_span_trigger_retrying",
                    **log_context,
                    attempt=attempt,
                    error_type=type(e).__name__,
                )
                time.sleep(SPAN_LOCALIZATION_RETRY_DELAY_SECONDS * attempt)
                continue
            # A sustained outage also fails run_entry's terminal write, which
            # Temporal retries with the whole entry. Reaching this means a
            # transient outlasted every attempt while the entry still completed.
            logger.error(
                "error_localizer_span_trigger_db_unavailable",
                **log_context,
                attempts=attempt,
                error_type=type(e).__name__,
            )
        except Exception as e:
            logger.error(
                "error_localizer_span_trigger_failed",
                **log_context,
                error_type=type(e).__name__,
            )
        return


def _resolve_span_localization_workspace(
    *,
    eval_template: EvalTemplate,
    eval_logger: EvalLogger,
    observation_span: "ObservationSpan",
) -> Workspace | None:
    """Return the workspace that owns this span's localization.

    Uses the evaluator's project-scoped span, which may exist only in CH.
    Returns None after logging a WARNING when the span's context refuses
    localization. A repeat call reads only the owning task, and a fallback
    default workspace, again: the span's project, the config and their
    workspaces come from relations cached on the instances.
    """
    from tracer.models.eval_task import EvalTask

    project = observation_span.project
    config = eval_logger.custom_eval_config
    config_project = config.project
    # The owning task's project is the target. Task create and update accept
    # only configs from the task's own project, but an existing task may still
    # reference a config from another project; that pairing is localized only
    # within the same organization and workspace (checked below). Legacy
    # entries without a task use the config project as their owner.
    target_project_id = config.project_id
    if eval_logger.eval_task_id:
        target_project_id = (
            EvalTask.objects.filter(id=eval_logger.eval_task_id)
            .values_list("project_id", flat=True)
            .first()
        )
        if target_project_id is None:
            # A missing or soft-deleted task owns nothing left to localize.
            logger.warning(
                "error_localizer_span_context_mismatch",
                eval_logger_id=str(eval_logger.id),
                eval_task_id=str(eval_logger.eval_task_id),
                reason="owning_task_missing",
            )
            return None
    if (
        str(eval_logger.observation_span_id) != str(observation_span.id)
        or str(eval_logger.trace_id) != str(observation_span.trace_id)
        or str(target_project_id) != str(project.id)
        or config_project.organization_id != project.organization_id
        or str(config.eval_template_id) != str(eval_template.id)
    ):
        logger.warning(
            "error_localizer_span_context_mismatch",
            eval_logger_id=str(eval_logger.id),
            reason="span_context",
        )
        return None

    target_workspace = project.workspace
    if not target_workspace:
        target_workspace = Workspace.objects.get(
            organization=project.organization,
            is_default=True,
            is_active=True,
        )
    # A null author workspace denotes this tenant's default workspace,
    # not permission to borrow a config into an arbitrary workspace.
    config_workspace_matches = config_project.workspace_id == target_workspace.id or (
        config_project.workspace_id is None
        and target_workspace.is_default
        and target_workspace.is_active
    )
    if target_workspace.organization_id != project.organization_id:
        logger.warning(
            "error_localizer_workspace_mismatch",
            eval_logger_id=str(eval_logger.id),
            reason="target_workspace_organization",
        )
        return None
    if not config_workspace_matches:
        # A config whose project lies in another workspace is refused; one in
        # another organization was refused by the span-context check above.
        logger.warning(
            "error_localizer_workspace_mismatch",
            eval_logger_id=str(eval_logger.id),
            reason="cross_workspace_config",
        )
        return None
    return target_workspace


def _create_or_refresh_span_localization(
    *,
    eval_template: EvalTemplate,
    eval_logger: EvalLogger,
    project: "Project",
    target_workspace: Workspace,
    value: Any,
    mapping: dict,
    input_types: dict,
    eval_explanation: str,
    log_id: str | None,
    eval_config: dict | None,
) -> None:
    """Write the localization for a span whose context was just resolved."""
    input_data_dict = mapping
    input_keys = list(input_data_dict.keys())

    task_exists = ErrorLocalizerTask.objects.filter(source_id=eval_logger.id).exists()

    rule_prompt = (
        eval_template.config.get("rule_prompt")
        or eval_template.criteria
        or eval_template.description
    )

    # Validate required fields before creating/updating task
    initial_status, error_message = _validate_error_localizer_fields(
        rule_prompt, input_data_dict, value
    )

    pass_threshold = resolve_pass_threshold(eval_template, eval_config)

    if task_exists:
        workspace_scope = Q(workspace=target_workspace)
        if target_workspace.is_default and target_workspace.is_active:
            # The workspace migration did not backfill historical tasks.
            # Adopt only this organization's legacy rows into its default.
            workspace_scope |= Q(workspace__isnull=True)
        try:
            task = ErrorLocalizerTask.objects.get(
                workspace_scope,
                source_id=eval_logger.id,
                source=ErrorLocalizerSource.OBSERVE,
                organization=project.organization,
            )
        except ErrorLocalizerTask.DoesNotExist:
            # This source's localization belongs to another tenant, workspace
            # or source; leave it untouched rather than raising into the crash
            # handler. ``unique_source_id`` rules out creating a second row.
            logger.warning(
                "error_localizer_span_existing_task_out_of_scope",
                eval_logger_id=str(eval_logger.id),
            )
            return
        task.workspace = target_workspace
        metadata = task.metadata or {}
        metadata.update({"log_id": str(log_id), "pass_threshold": pass_threshold})
        task.eval_result = value
        task.eval_explanation = eval_explanation
        task.input_data = input_data_dict
        task.input_keys = input_keys
        task.input_types = input_types
        task.status = initial_status
        task.rule_prompt = rule_prompt
        task.error_message = error_message
        task.metadata = metadata
        task.save()

    else:
        task = ErrorLocalizerTask(
            eval_template=eval_template,
            source=ErrorLocalizerSource.OBSERVE,
            source_id=eval_logger.id,
            input_data=input_data_dict,
            input_keys=input_keys,
            input_types=input_types,
            eval_result=value,
            eval_explanation=eval_explanation,
            rule_prompt=rule_prompt,
            organization=project.organization,
            metadata={"log_id": log_id, "pass_threshold": pass_threshold},
            workspace=target_workspace,
            status=initial_status,
            error_message=error_message,
        )
        task.save()

    logger.info(f"Created ErrorLocalizerTask for Eval Logger {eval_logger.id}")


def _get_input_keys(input_data):
    """
    Returns input keys for standalone evaluations.
    """
    if isinstance(input_data, dict):
        return list(input_data.keys())
    else:
        return []


def trigger_error_localization_for_standalone(evaluation: Evaluation):
    try:
        input_keys = _get_input_keys(evaluation.input_data)
        # Type detection fetches URL inputs, so the SDK request leaves it to
        # the localizer worker (empty = not detected yet). Non-dict input
        # fails here as before.
        input_types = (
            {}
            if isinstance(evaluation.input_data, dict)
            else _get_input_type(evaluation.input_data)
        )

        workspace = evaluation.workspace
        if not workspace:
            workspace = Workspace.objects.get(
                organization=evaluation.organization, is_default=True, is_active=True
            )

        rule_prompt = (
            evaluation.eval_template.config.get("rule_prompt")
            or evaluation.eval_template.criteria
            or evaluation.eval_template.description
        )

        # Validate required fields before creating task
        initial_status, error_message = _validate_error_localizer_fields(
            rule_prompt, evaluation.input_data, evaluation.data
        )

        error_localizer_task = ErrorLocalizerTask.objects.create(
            eval_template=evaluation.eval_template,
            source=ErrorLocalizerSource.STANDALONE,
            source_id=evaluation.id,
            input_data=evaluation.input_data,
            input_keys=input_keys,
            input_types=input_types,
            eval_result=evaluation.data,
            eval_explanation=evaluation.reason,
            rule_prompt=rule_prompt,
            organization=evaluation.organization,
            workspace=workspace,
            status=initial_status,
            error_message=error_message,
            metadata={
                "pass_threshold": resolve_pass_threshold(
                    evaluation.eval_template, evaluation.eval_config
                )
            },
        )

        logger.info(
            f"Created ErrorLocalizerTask for Standalone Evaluation {evaluation.id}"
        )
        return error_localizer_task
    except Exception as e:  # noqa: BLE001 - best-effort trigger, omit exception text
        logger.error(
            "error_localizer_standalone_trigger_failed",
            evaluation_id=str(getattr(evaluation, "id", "")),
            error_type=type(e).__name__,
        )


# The task metadata key that holds the usage event id of the task's
# localization.
_USAGE_EVENT_ID = "usage_event_id"


def _usage_event_metadata(usage_event_id: str | None) -> dict:
    """The task's metadata entry for ``usage_event_id``, the id the evaluation
    step that made the task keyed its localization to; nothing when it has
    none, so the localization gets a fresh event id and is billed."""
    return {_USAGE_EVENT_ID: usage_event_id} if usage_event_id else {}


def _stored_usage_event_id(task: ErrorLocalizerTask) -> str | None:
    """The usage event id the task's localization emits under: the one stored
    when the task was made. A localization of the task that runs again in the
    same evaluation run (a retry of the evaluation or of the localization)
    emits the same id and is billed once. None when the task holds none; the
    localization then gets a fresh event id and is billed."""
    metadata = task.metadata if isinstance(task.metadata, dict) else {}
    value = metadata.get(_USAGE_EVENT_ID)
    return value if isinstance(value, str) and value else None


def trigger_error_localization_for_playground(
    eval_template: EvalTemplate,
    log: "APICallLog",
    value: Any,
    mapping: dict,
    eval_explanation: str,
    eval_config: dict | None = None,
    usage_event_id: str | None = None,
) -> None:
    try:
        """
        Helper function to create ErrorLocalizerTask records for playground.
        """
        input_data_dict = mapping
        input_keys = list(input_data_dict.keys())
        input_type_dict = _get_input_type(input_data_dict)

        workspace = log.workspace
        if not workspace:
            workspace = Workspace.objects.get(
                organization=log.organization, is_default=True, is_active=True
            )

        rule_prompt = (
            eval_template.config.get("rule_prompt")
            or eval_template.criteria
            or eval_template.description
        )

        # Validate required fields before creating/updating task
        initial_status, error_message = _validate_error_localizer_fields(
            rule_prompt, input_data_dict, value
        )

        pass_threshold = resolve_pass_threshold(eval_template, eval_config)

        try:
            task = ErrorLocalizerTask.objects.get(source_id=log.log_id)
            task.eval_result = value
            task.eval_explanation = eval_explanation
            task.input_data = input_data_dict
            task.input_keys = input_keys
            task.input_types = input_type_dict
            task.status = initial_status
            task.rule_prompt = rule_prompt
            task.error_message = error_message
            metadata = task.metadata or {}
            metadata.update({"pass_threshold": pass_threshold})
            metadata.pop(_USAGE_EVENT_ID, None)
            metadata.update(_usage_event_metadata(usage_event_id))
            task.metadata = metadata
        except ErrorLocalizerTask.DoesNotExist:
            task = ErrorLocalizerTask(
                eval_template=eval_template,
                source=ErrorLocalizerSource.PLAYGROUND,
                source_id=log.log_id,
                input_data=input_data_dict,
                input_keys=input_keys,
                input_types=input_type_dict,
                eval_result=value,
                eval_explanation=eval_explanation,
                rule_prompt=rule_prompt,
                organization=log.organization,
                workspace=workspace,
                status=initial_status,
                error_message=error_message,
                metadata={
                    "pass_threshold": pass_threshold,
                    **_usage_event_metadata(usage_event_id),
                },
            )

        task.save()
        logger.info(f"Created ErrorLocalizerTask for Eval Logger {log.log_id}")
    except Exception as e:  # noqa: BLE001 - best-effort trigger, omit exception text
        logger.error(
            "error_localizer_playground_trigger_failed",
            log_id=str(getattr(log, "log_id", "")),
            eval_template_id=str(getattr(eval_template, "id", "")),
            error_type=type(e).__name__,
        )


def trigger_error_localization_for_simulate(
    eval_template: EvalTemplate,
    call_execution: "CallExecution",
    eval_config: "SimulateEvalConfig",
    value: Any,
    mapping: dict,
    eval_explanation: str,
    log_id: str | None = None,
    usage_event_id: str | None = None,
) -> None:
    try:
        """
        Helper function to create ErrorLocalizerTask records for simulate evaluations.
        """
        input_data_dict = mapping
        input_keys = list(input_data_dict.keys())
        input_type_dict = _get_input_type(input_data_dict)

        # # Create a unique source_id combining call_execution and eval_config

        workspace = call_execution.test_execution.run_test.workspace
        if not workspace:
            workspace = Workspace.objects.get(
                organization=call_execution.test_execution.run_test.organization,
                is_default=True,
                is_active=True,
            )

        # task_exists = ErrorLocalizerTask.objects.filter(source_id=source_id).exists()

        # if task_exists:
        #     task = ErrorLocalizerTask.objects.get(source_id=source_id)
        #     metadata = task.metadata
        #     metadata.update({"log_id": log_id, "call_execution_id": str(call_execution.id), "eval_config_id": str(eval_config.id)})
        #     task.eval_result = value
        #     task.eval_explanation = eval_explanation
        #     task.input_data = input_data_dict
        #     task.input_keys = input_keys
        #     task.input_types = input_type_dict
        #     task.status = ErrorLocalizerStatus.PENDING
        #     task.error_message = ""
        #     task.metadata = metadata
        #     task.save()
        # else:
        config = eval_config.config or {}
        rule_prompt = (
            config.get("rule_prompt")
            or eval_template.criteria
            or eval_template.description
        )

        # Validate required fields before creating task
        initial_status, error_message = _validate_error_localizer_fields(
            rule_prompt, input_data_dict, value
        )

        # Partition per (call_execution, eval_config) so multiple evals on the
        # same call coexist; update_or_create keeps Temporal retries idempotent
        # against the workspace-agnostic source_id unique index.
        source_id = uuid.uuid5(
            uuid.NAMESPACE_OID,
            f"simulate:{call_execution.id}:{eval_config.id}",
        )
        from ee.evals.localizer.conversation_audio import simulation_audio_snapshot

        simulation_audio = simulation_audio_snapshot(
            call_execution, eval_config, input_type_dict
        )
        task, _created = ErrorLocalizerTask.no_workspace_objects.update_or_create(
            source_id=source_id,
            deleted=False,
            defaults={
                "eval_template": eval_template,
                "source": ErrorLocalizerSource.SIMULATE,
                "input_data": input_data_dict,
                "input_keys": input_keys,
                "input_types": input_type_dict,
                "eval_result": value,
                "eval_explanation": eval_explanation,
                "rule_prompt": rule_prompt,
                "organization": call_execution.test_execution.run_test.organization,
                "workspace": workspace,
                "metadata": {
                    "log_id": log_id,
                    "call_execution_id": str(call_execution.id),
                    "eval_config_id": str(eval_config.id),
                    "simulation_audio": simulation_audio,
                    "pass_threshold": resolve_pass_threshold(eval_template, config),
                    # Each evaluation replaces the metadata: a rerun stores
                    # its own run's key, and an unknown run stores none.
                    **_usage_event_metadata(usage_event_id),
                },
                "status": initial_status,
                "error_message": error_message,
            },
        )

        logger.info(
            f"Created ErrorLocalizerTask for Simulate Eval - Call: {call_execution.id}, Config: {eval_config.id}"
        )
    except Exception as e:  # noqa: BLE001 - best-effort trigger, omit exception text
        logger.error(
            "error_localizer_simulate_trigger_failed",
            call_execution_id=str(getattr(call_execution, "id", "")),
            eval_config_id=str(getattr(eval_config, "id", "")),
            error_type=type(e).__name__,
        )


def _emit_localization_usage(task: ErrorLocalizerTask, localizer) -> None:
    """Report a localization whose result the customer has."""
    # Dual-write: emit usage event for new billing system (cost-based)
    try:
        try:
            from ee.usage.schemas.event_types import BillingEventType
        except ImportError:
            BillingEventType = None
        try:
            from ee.usage.schemas.events import UsageEvent
        except ImportError:
            UsageEvent = None
        try:
            from ee.usage.services.config import BillingConfig
        except ImportError:
            BillingConfig = None
        try:
            from ee.usage.services.emitter import emit
        except ImportError:
            emit = None
        try:
            from ee.usage.utils.event_properties import llm_usage_properties
        except ImportError:
            llm_usage_properties = lambda obj: {}

        # An unknown model price bills a model cost of 0 and flags the event.
        actual_cost, cost_flag = usage_cost(
            getattr(localizer, "cost", None), source="error_localizer"
        )
        if BillingConfig is not None:
            credits = BillingConfig.get().calculate_ai_credits(actual_cost)

        if emit is not None and UsageEvent is not None and BillingEventType is not None:
            from evaluations.usage_step import (
                activity_event_id,
                scheduled_activity,
                usage_event_id_kwargs,
            )

            _event_id = _stored_usage_event_id(task) or activity_event_id(
                scheduled_activity(), "error_localizer", task.id
            )
            emit(
                UsageEvent(
                    **usage_event_id_kwargs(_event_id),
                    org_id=str(task.organization.id),
                    event_type=BillingEventType.ERROR_LOCALIZER,
                    amount=credits,
                    properties={
                        "source": "error_localizer",
                        "source_id": str(task.id),
                        "workspace_id": str(getattr(task, "workspace_id", None) or ""),
                        "raw_cost_usd": str(actual_cost),
                        **cost_flag,
                        **llm_usage_properties(getattr(localizer, "error_agent", None)),
                    },
                )
            )
    except Exception:
        pass  # Metering failure must not break the action


# Error localization launches a Claude Agent SDK subprocess and can make several
# model/tool turns.  Treat it as XL work so a burst of failed evals cannot launch
# hundreds of SDK sessions on the high-concurrency ``tasks_s`` worker.
@temporal_activity(time_limit=3600, queue="tasks_xl", rate_limit="100/s")
def process_single_error_localization(task_id):
    """
    Process a single error localization task.
    """
    try:
        close_old_connections()
        task = ErrorLocalizerTask.objects.get(id=task_id)

        should_run, reason = should_run_error_localizer(
            task.eval_result,
            task.eval_template,
            runtime_threshold=(task.metadata or {}).get("pass_threshold"),
        )
        if not should_run:
            logger.info(
                "error_localizer_skipped",
                task_id=str(task.id),
                source=str(task.source),
                source_id=str(task.source_id),
                eval_template_id=(
                    str(task.eval_template_id) if task.eval_template_id else None
                ),
                reason=reason,
            )
            task.mark_as_skipped(reason)
            return

        # Make sure the task is marked as running
        if task.status != ErrorLocalizerStatus.RUNNING:
            task.mark_as_running()

        if not task.workspace:
            task.workspace = Workspace.objects.get(
                organization=task.organization, is_default=True, is_active=True
            )
        if (
            task.source == ErrorLocalizerSource.STANDALONE
            and not task.input_types
            and isinstance(task.input_data, dict)
            and task.input_data
        ):
            # Standalone evaluations leave type detection to this worker.
            task.input_types = _get_input_type(task.input_data)
            task.save(update_fields=["input_types"])
        # Pre-check: enforce free tier limits
        try:
            from ee.usage.services.metering import check_usage
        except ImportError:
            check_usage = None

        if check_usage is not None:
            usage_check = check_usage(
                str(task.organization.id), APICallTypeChoices.ERROR_LOCALIZER.value
            )
            if not usage_check.allowed:
                if task:
                    task.mark_as_failed(usage_check.reason or "Usage limit exceeded")
                raise UsageRefused.from_check(usage_check)

        # Log and deduct cost for error localization
        if log_and_deduct_cost_for_api_request is not None:
            api_call_log_row = log_and_deduct_cost_for_api_request(
                organization=task.organization,
                api_call_type=APICallTypeChoices.ERROR_LOCALIZER.value,
                workspace=task.workspace,
                source="error_localizer",
                source_id=str(task.id),
                config={
                    "reference_id": str(task.source_id),
                    "error_localizer_task_id": str(task.id),
                },
            )

            if not api_call_log_row:
                logger.error("API call not allowed : Error validating the api call.")
                task.mark_as_failed(
                    "API call not allowed : Error validating the api call."
                )
                raise ValueError(
                    "API call not allowed : Error validating the api call."
                )

            if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
                error_message = get_error_for_api_status(api_call_log_row.status)
                task.mark_as_failed(error_message)
                return

        try:
            localizer = ErrorLocalizer(
                eval_name=task.eval_template.name,
                choices=task.eval_template.choices or [],
                rule_prompt=task.rule_prompt,
                input=task.input_data,
                input_type=task.input_types,
                evaluation_result=task.eval_result,
                evaluation_explanation=task.eval_explanation,
                simulation_audio=(
                    (task.metadata or {}).get("simulation_audio") or {}
                    if task.source == ErrorLocalizerSource.SIMULATE
                    and "audio" in (task.input_types or {}).values()
                    else None
                ),
            )
            localizer.gateway_metadata = {
                "organization_id": str(task.organization_id),
                "workspace_id": str(task.workspace_id),
                "error_localizer_task_id": str(task.id),
            }

            result = localizer.localize_errors()
        except Exception as e:
            # SDK exceptions can contain prompts or provider bodies. Persist only
            # our typed reason, and never attach the raw exception to diagnostics.
            failure_code = (
                e.code.value
                if isinstance(e, LocalizationFailure)
                else e.code
                if isinstance(e, MediaToolUnavailable)
                else "unexpected_error"
            )
            logger.error(
                "error_localizer_failed",
                task_id=str(task.id),
                source_id=str(task.source_id),
                failure_code=failure_code,
                error_type=type(e).__name__,
            )
            reason = f"Error localization failed ({failure_code})."
            if isinstance(e, MediaToolUnavailable):
                # Our own text (tool, feature, image to use); no case content.
                reason = f"{reason} {e}"
            task.mark_as_failed(reason)
            if refund_cost_for_api_call is not None:
                refund_cost_for_api_call(api_call_log_row)
            return

        error_analysis = result.analysis
        selected_input_key = result.selected_key

        if not error_analysis:
            skip_reason = (
                result.skip_reason or "Error localization did not produce any results."
            )
            logger.warning(
                "error_localizer_empty_results",
                source_id=str(task.source_id),
                reason=skip_reason,
            )
            task.mark_as_skipped(skip_reason)
            if refund_cost_for_api_call is not None:
                refund_cost_for_api_call(api_call_log_row)
            return

        # Update the task with the results
        task.mark_as_completed(error_analysis, selected_input_key)
        if not _has_localized_segments(error_analysis):
            task.error_message = (
                "No part of the input could be pinned as the cause of this failure."
            )
            task.save(update_fields=["error_message"])
        api_call_log_row.status = APICallStatusChoices.SUCCESS.value
        api_call_log_row.save(update_fields=["status", "updated_at"])

        logger.info(f"Error Localization task {task.id} completed")

        saved = True
        if task.source == ErrorLocalizerSource.DATASET:
            try:
                cell = Cell.objects.get(id=task.source_id)

                value_infos = json.loads(cell.value_infos)
                value_infos.update(
                    {
                        "error_analysis": error_analysis,
                        "selected_input_key": selected_input_key,
                        "input_types": task.input_types,
                        "input_data": task.input_data,
                    }
                )

                cell.value_infos = json.dumps(value_infos)
                cell.save(update_fields=["value_infos"])

                metadata = task.metadata
                if metadata.get("log_id", None) and APICallLog is not None:
                    try:
                        log = APICallLog.objects.get(log_id=metadata.get("log_id"))
                        # Historical rows can be double-encoded JSON strings
                        # or plain dicts (see parse_api_log_config). Write
                        # the dict back — config is a JSONField; json.dumps
                        # here would re-create the double encoding the 0115
                        # migration unwraps.
                        config = parse_api_log_config(log.config)
                        config["error_localizer"] = {
                            "error_analysis": error_analysis,
                            "selected_input_key": selected_input_key,
                            "input_types": task.input_types,
                            "input_data": task.input_data,
                        }
                        log.config = config
                        log.save(update_fields=["config"])
                    except APICallLog.DoesNotExist:
                        logger.info("Log doesn't exist.")
            except Exception as e:
                logger.error(f"Error in updating cell metadata: {str(e)}")
                saved = False
                if refund_cost_for_api_call is not None:
                    refund_cost_for_api_call(api_call_log_row)
                task.mark_as_failed(str(e))

        elif task.source == ErrorLocalizerSource.OBSERVE:
            try:
                # Primary: the result may have been written or re-scored a
                # moment ago, and this merge saves its metadata back whole.
                eval_logger = EvalLogger.objects.using("default").get(id=task.source_id)
                output_metadata = eval_logger.output_metadata or {}
                output_metadata.update(
                    {
                        "error_analysis": error_analysis,
                        "selected_input_key": selected_input_key,
                        "input_types": task.input_types,
                        "input_data": task.input_data,
                    }
                )

                eval_logger.output_metadata = output_metadata
                # Primary: save() validates the result's config (full_clean),
                # which a lagging replica may not have when the eval is new.
                from tfc.routers import force_primary

                with force_primary():
                    eval_logger.save(update_fields=["output_metadata"])

                metadata = task.metadata
                if metadata.get("log_id", None) and APICallLog is not None:
                    try:
                        log = APICallLog.objects.get(log_id=metadata.get("log_id"))
                        config = parse_api_log_config(log.config)
                        config["error_localizer"] = {
                            "error_analysis": error_analysis,
                            "selected_input_key": selected_input_key,
                            "input_types": task.input_types,
                            "input_data": task.input_data,
                        }
                        log.config = config
                        log.save(update_fields=["config"])
                    except APICallLog.DoesNotExist:
                        logger.info("Log doesn't exist.")

            except Exception as e:
                logger.error(f"Error in updating span metadata: {str(e)}")
                saved = False
                if refund_cost_for_api_call is not None:
                    refund_cost_for_api_call(api_call_log_row)
                # Observe shows this reason to users; keep driver/DB text in logs.
                task.mark_as_failed(
                    "Error localization finished but its result could not be saved."
                )

        elif task.source == ErrorLocalizerSource.PLAYGROUND:
            try:
                if APICallLog is None:
                    return  # OSS build — no APICallLog model to update
                eval_logger = APICallLog.objects.get(log_id=task.source_id)
                config = parse_api_log_config(eval_logger.config)
                config["error_localizer"] = {
                    "error_analysis": error_analysis,
                    "selected_input_key": selected_input_key,
                    "input_types": task.input_types,
                    "input_data": task.input_data,
                }
                eval_logger.config = config
                eval_logger.save(update_fields=["config"])
            except Exception as e:
                logger.exception(f"Error in updating log config: {str(e)}")
                saved = False
                if refund_cost_for_api_call is not None:
                    refund_cost_for_api_call(api_call_log_row)
                task.mark_as_failed(str(e))

        # A result that could not be saved was refunded.
        if saved:
            _emit_localization_usage(task, localizer)
    finally:
        close_old_connections()
