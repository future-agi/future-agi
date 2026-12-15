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

from accounts.models.workspace import Workspace
from agentic_eval.core.utils.functions import detect_input_type
from analytics.utils import (
    MixpanelEvents,
    MixpanelSources,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from evaluations.engine.instance import resolve_pass_threshold

try:
    from evaluations.engine.instance import charged_model_for_metric
except ImportError:
    from model_hub._compat.ext_symbols import charged_model_for_metric
from model_hub.models.choices import CellStatus, ModelChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.error_localizer_model import (
    ErrorLocalizerSource,
    ErrorLocalizerStatus,
    ErrorLocalizerTask,
)
from model_hub.models.evals_metric import (
    EXTERNAL_EVAL_TYPE,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.evaluation import Evaluation
from model_hub.models.run_prompt import RunPrompter
from model_hub.services.error_localizer_service import should_run_error_localizer
from model_hub.services.localization_errors import LocalizationFailure
from model_hub.utils.api_log_config import parse_api_log_config
from model_hub.views.develop_optimiser import DevelopOptimizer
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.experiment_runner import ExperimentRunner
from sdk.utils.helpers import _get_api_call_type, _without_unconfigured_jev_label
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.temporal import temporal_activity

# Not used in this module, but imported from it (test_user_evaluation_tasks.py
# TestDistributedTrackerUsage); kept as part of the module's surface.
from tfc.utils.distributed_locks import distributed_lock_manager  # noqa: F401

# Distributed state management for tracking running evaluations across instances
from tfc.utils.distributed_state import evaluation_tracker
from tfc.utils.error_codes import get_error_for_api_status
from tfc.utils.media_tools import MediaToolUnavailable
from tfc.utils.safe_traceback import sanitized_exception_traceback
from tracer.models.observation_span import EvalLogger

logger = structlog.get_logger(__name__)
try:
    from ee.evals.localizer.claude_harness import create_localizer as ErrorLocalizer
except ImportError:
    # Activity-aware stub: runs inside Temporal evaluation activities.
    from tfc.ee_stub import _ee_activity_stub

    ErrorLocalizer = _ee_activity_stub("ErrorLocalizer")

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


def _mark_cells_usage_limit_error(
    user_eval_metric,
    usage_check,
    row_ids=None,
    *,
    prepare_result_columns=False,
    result_column_ids=None,
):
    """Write ERROR cells for this eval when a pre-check fails.

    Used for credit/usage denials and OSS agent-eval entitlement blocks.
    Pre-checks often fail *before* EvaluationRunner creates RUNNING cells, so
    we must upsert ERROR cells, not only flip RUNNING. An explicit row scope
    limits the write; omitted row_ids retains the dataset-wide behavior.
    Only ordinary selected dataset runs opt into preparing result columns.
    Explicit result_column_ids retain the caller's identities (including
    optimization feedback), without creating columns or changing grid order.
    Otherwise the UI shows empty columns instead of the same error treatment
    as other eval failures.

    Structured `value_infos` lets the frontend render a credit/entitlement
    message + upgrade CTA (see ErrorCellRenderer).
    """
    try:
        from django.db.models import Q

        from model_hub.views.eval_runner import bulk_update_or_create_cells

        dataset_id = user_eval_metric.dataset_id
        if not dataset_id:
            return
        preserve_completed = row_ids is None
        rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
        if row_ids is not None:
            rows = rows.filter(id__in=row_ids)
        row_ids = list(rows.values_list("id", flat=True))
        if not row_ids:
            return

        if (
            prepare_result_columns
            and not preserve_completed
            and result_column_ids is None
        ):
            # A selected first run can be refused before any result columns exist.
            # Prepare identities only; never reset another row's evidence.
            from model_hub.models.develop_dataset import Dataset
            from model_hub.utils.eval_result_columns import (
                infer_eval_result_column_data_type,
            )

            with transaction.atomic():
                dataset = Dataset.no_workspace_objects.select_for_update().get(
                    id=dataset_id,
                    organization_id=user_eval_metric.organization_id,
                    deleted=False,
                )
                score = (
                    Column.objects.filter(
                        dataset=dataset,
                        source=SourceChoices.EVALUATION.value,
                        source_id=str(user_eval_metric.id),
                        deleted=False,
                    )
                    .order_by("created_at", "id")
                    .first()
                )
                if score is None:
                    score = Column.objects.create(
                        dataset=dataset,
                        source=SourceChoices.EVALUATION.value,
                        source_id=str(user_eval_metric.id),
                        name=user_eval_metric.name,
                        data_type=infer_eval_result_column_data_type(
                            user_eval_metric.template
                        ),
                    )
                result_columns = [score]
                if (user_eval_metric.config or {}).get("reason_column"):
                    reasons = Column.objects.filter(
                        dataset=dataset,
                        source=SourceChoices.EVALUATION_REASON.value,
                        source_id=f"{score.id}-sourceid-{user_eval_metric.id}",
                        deleted=False,
                    )
                    reason = reasons.order_by("created_at", "id").first()
                    if reason is None:
                        reason = Column.objects.create(
                            dataset=dataset,
                            source=SourceChoices.EVALUATION_REASON.value,
                            source_id=f"{score.id}-sourceid-{user_eval_metric.id}",
                            name=f"{score.name}-reason",
                            data_type="text",
                        )
                    result_columns.append(reason)
                order = list(dataset.column_order or [])
                for column in result_columns:
                    if str(column.id) not in order:
                        order.append(str(column.id))
                dataset.column_order = order
                dataset.save(update_fields=["column_order"])

        # Dataset evals: Column.source_id == uem.id, source = 'evaluation'.
        # Experiment evals: one column per (prompt_config, dataset snapshot,
        # uem) with source = 'experiment_evaluation' and
        # source_id like '{...}-sourceid-{uem.id}'. We need to catch both.
        column_scope = Q(
            source=SourceChoices.EVALUATION.value, source_id=str(user_eval_metric.id)
        ) | Q(
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id__endswith=f"-sourceid-{user_eval_metric.id}",
        )
        if result_column_ids is not None:
            column_scope |= Q(
                source=SourceChoices.OPTIMISATION_EVALUATION.value,
                source_id__endswith=f"-sourceid-{user_eval_metric.id}",
            )
        eval_columns = Column.objects.filter(
            column_scope,
            dataset_id=user_eval_metric.dataset_id,
            dataset__organization_id=user_eval_metric.organization_id,
            deleted=False,
        )
        if result_column_ids is not None:
            eval_columns = eval_columns.filter(id__in=result_column_ids)
        eval_column_ids = list(eval_columns.values_list("id", flat=True))
        if not eval_column_ids:
            return

        # Reason columns only exist for dataset evals. Experiments render
        # reason inline inside the eval cell's value_infos, so there is no
        # separate experiment_evaluation_reason column source.
        reason_columns = Column.objects.filter(
            source=SourceChoices.EVALUATION_REASON.value,
            source_id__endswith=f"-sourceid-{user_eval_metric.id}",
            dataset_id=user_eval_metric.dataset_id,
            dataset__organization_id=user_eval_metric.organization_id,
            deleted=False,
        )
        if result_column_ids is not None:
            reason_columns = reason_columns.filter(
                source_id__in=[
                    f"{column_id}-sourceid-{user_eval_metric.id}"
                    for column_id in eval_column_ids
                ]
            )
        reason_column_ids = list(reason_columns.values_list("id", flat=True))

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
                skip_completed=preserve_completed,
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
        try:
            from tfc.capabilities import service as capability_service

            if capability_service.is_configured():
                _decision = capability_service.check(
                    "agentic_eval",
                    org_id=str(user_eval_metric.organization.id),
                )
                _agent_denied = not _decision.allowed
            else:
                from tfc.ee_loader import has_ee

                _agent_denied = not has_ee("ee.evals")
        except Exception:
            # Permission checks fail closed. Do not fall back to has_ee()
            # (True on every build shipping ee/) — deny and log the trace.
            logger.exception("agentic_eval_capability_check_failed")
            _agent_denied = True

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
            raise ValueError(_err_msg)

    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        check_usage = None

    # Limit-checked as the model that runs (a live pin's model, else the
    # metric's own model as before).
    column_model = (
        charged_model_for_metric(user_eval_metric) or ModelChoices.TURING_LARGE.value
    )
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
            raise ValueError(usage_check.reason or "Usage limit exceeded")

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
        skip_process = False
        for column in columns_used:
            if column.source == SourceChoices.RUN_PROMPT.value:
                if RunPrompter.objects.filter(
                    id=column.source_id,
                    status__in=[
                        StatusType.RUNNING.value,
                        StatusType.EDITING.value,
                        StatusType.PARTIAL_RUN.value,
                    ],
                ).exists():
                    logger.info(f"{user_eval_metric.id} depends on a running prompt")
                    skip_process = True
                    break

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

    # Limit-checked as the model that runs (a live pin's model, else the
    # metric's own model as before).
    column_model = (
        charged_model_for_metric(user_eval_metric) or ModelChoices.TURING_LARGE.value
    )
    if user_eval_metric.template.template_type == "composite":
        # A composite's children choose their own models and are each checked when they run.
        api_call_type = _get_api_call_type(column_model)
    else:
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
            raise ValueError(usage_check.reason or "Usage limit exceeded")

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

        runner.run_additional_evaluations([user_eval_metric.id])

        # Check if all evaluations for this experiment are completed
        experiment = runner.experiment
        all_evals_completed = all(
            eval.status == StatusType.COMPLETED.value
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
        raise
    finally:
        # Always mark as completed and clear any cancel flags
        evaluation_tracker.mark_completed(tracking_key)
        evaluation_tracker.clear_cancel_flag(tracking_key)
        logger.debug(
            "process_experiment_evaluation_cleanup_done",
            experiment_id=str(experiment_id),
        )


@temporal_activity(time_limit=3600, queue="default")
def execute_evaluation():
    close_old_connections()
    try:
        # Get evaluations that need to be processed - single ORM call.
        # External metrics are scored by the caller and never run here,
        # even if some bulk .update() set an executing status on one.
        # Experiment evaluations are left to their experiment's run; only an
        # experiment without a snapshot (which has no such run) is run here.
        all_evaluations = list(
            UserEvalMetric.objects.filter(
                ~Q(template__eval_type=EXTERNAL_EVAL_TYPE),
                Q(
                    status__in=[
                        StatusType.NOT_STARTED.value,
                        StatusType.OPTIMIZATION_EVALUATION.value,
                    ]
                )
                | (
                    Q(status=StatusType.EXPERIMENT_EVALUATION.value)
                    & ~Q(experiments_evaluation_ids__snapshot_dataset__isnull=False)
                ),
            ).all()[:30]
        )

        if not all_evaluations:
            logger.info("No evaluations to process")
            return

        # Claim each evaluation only while it still has the status it was read
        # with: a stop that lands between the read and the claim keeps it.
        all_evaluations = [
            eval
            for eval in all_evaluations
            if UserEvalMetric.objects.filter(id=eval.id, status=eval.status).update(
                status=StatusType.RUNNING.value
            )
        ]

        # Prepare data for processing - check status directly
        evaluations_to_process = []
        for eval in all_evaluations:
            eval_id = str(eval.id)

            if eval.status == StatusType.NOT_STARTED.value:
                evaluations_to_process.append({"type": "single", "eval_id": eval_id})
            elif eval.status == StatusType.EXPERIMENT_EVALUATION.value:
                evaluations_to_process.append(
                    {"type": "experiment", "eval_id": eval_id}
                )
            elif eval.status == StatusType.OPTIMIZATION_EVALUATION.value:
                evaluations_to_process.append(
                    {"type": "optimization", "eval_id": eval_id}
                )

        for eval in evaluations_to_process:
            process_evaluation_single_task.apply_async(args=(eval,))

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
    """Dispatch a batch of pending localizations and retry unacknowledged charges."""
    logger.info("Starting error localization task")
    try:
        try:
            _task_localizer_drain_outbox()
        except Exception:
            # A delayed receipt must not hold up unrelated pending work.
            logger.exception("error_localizer_outbox_retry_failed")
        # Capture the generation with the pending row. Never re-read its UUID
        # after claiming by id: a refresh reuses the row with different inputs.
        pending_tasks = (
            ErrorLocalizerTask.objects.using("default")
            .filter(
                status=ErrorLocalizerStatus.PENDING,
            )
            .only("id", "source", "metadata")[:50]
        )
        for task in pending_tasks:
            execution_id = _stored_usage_event_id(task)
            claim = _task_localizer_row(task).filter(
                status=ErrorLocalizerStatus.PENDING
            )
            if not claim.update(status=ErrorLocalizerStatus.RUNNING):
                continue
            args = (task.id,)
            if task.source == ErrorLocalizerSource.OBSERVE:
                args = (task.id, execution_id)
            process_single_error_localization.apply_async(args=args)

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


def _task_localizer_metadata(entry):
    """Persist the owning execution, not the primary run's transient log id."""
    if not entry.eval_task_id:
        return {}
    from tracer.services.eval_tasks.entries import writing_onto_entry

    try:
        from tracer.services.eval_tasks.entries import engine_entry_run
    except ImportError:
        from model_hub._compat.ext_symbols import engine_entry_run

    run = engine_entry_run()
    if run is None or run[0] != str(entry.id):
        with writing_onto_entry(
            str(entry.id),
            output_metadata=entry.output_metadata,
        ):
            run = engine_entry_run()
    run_entry_id = run[0] if run is not None else str(entry.id)
    run_config_hash = (
        run[1] if run is not None else str(getattr(entry, "config_hash", "") or "")
    )
    event_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"eval-task-localizer:{entry.eval_task_id}:{run_entry_id}:{run_config_hash}",
        )
    )
    return {
        "eval_task_id": str(entry.eval_task_id),
        "eval_entry_id": str(entry.id),
        _USAGE_EVENT_ID: event_id,
    }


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
    cost_metadata = _task_localizer_metadata(eval_logger)
    if cost_metadata:
        # Input-type detection deliberately runs outside the transaction. While
        # it was in flight the primary may have advanced and queued new inputs.
        # Compare persisted snapshots, not the ambient run's final config hash:
        # mark_terminal writes that hash after this trigger returns.
        current = (
            EvalLogger.objects.using("default")
            .select_for_update(of=("self",))
            .filter(
                pk=eval_logger.pk,
                updated_at=eval_logger.updated_at,
            )
            .first()
        )
        if current is None or _task_localizer_current_metadata(
            current
        ) != _task_localizer_current_metadata(eval_logger):
            return

    if task_exists:
        workspace_scope = Q(workspace=target_workspace)
        if target_workspace.is_default and target_workspace.is_active:
            # The workspace migration did not backfill historical tasks.
            # Adopt only this organization's legacy rows into its default.
            workspace_scope |= Q(workspace__isnull=True)
        try:
            task = ErrorLocalizerTask.objects.select_for_update(of=("self",)).get(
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
        if (
            cost_metadata
            and metadata.get(_USAGE_EVENT_ID) == cost_metadata[_USAGE_EVENT_ID]
            and task.status == ErrorLocalizerStatus.RUNNING
        ):
            return  # An activity already owns this execution's paid call.
        if (
            cost_metadata
            and metadata.get(_USAGE_EVENT_ID) != cost_metadata[_USAGE_EVENT_ID]
        ):
            task.error_analysis = {}
            task.selected_input_key = None
            metadata.pop("_localizer_settlement", None)
        metadata.update(
            {
                "log_id": str(log_id) if log_id else None,
                "pass_threshold": pass_threshold,
                **cost_metadata,
            }
        )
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
            metadata={
                "log_id": log_id,
                "pass_threshold": pass_threshold,
                **cost_metadata,
            },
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
        input_types = _get_input_type(evaluation.input_data)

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

        # A Choices result's resolved value ({"score", "choice"}) carries the
        # score the binding's choice score override gave the label; the raw
        # data holds only the label, which the worker's gate would re-score
        # with the template's map. The other triggers store the value too.
        eval_result = (
            evaluation.value if isinstance(evaluation.value, dict) else evaluation.data
        )

        # Validate required fields before creating task
        initial_status, error_message = _validate_error_localizer_fields(
            rule_prompt, evaluation.input_data, eval_result
        )

        error_localizer_task = ErrorLocalizerTask.objects.create(
            eval_template=evaluation.eval_template,
            source=ErrorLocalizerSource.STANDALONE,
            source_id=evaluation.id,
            input_data=evaluation.input_data,
            input_keys=input_keys,
            input_types=input_types,
            eval_result=eval_result,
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
    except Exception as e:
        logger.exception(
            f"Error in trigger_error_localization_for_standalone: {str(e)}"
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
    except Exception as e:
        logger.error(f"Error in trigger_error_localization_for_span: {str(e)}")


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
    except Exception as e:
        logger.error(f"Error in trigger_error_localization_for_simulate: {str(e)}")


def _task_localizer_row(task):
    """Select only the observed generation, including an unstamped legacy row."""
    row = ErrorLocalizerTask.objects.using("default").filter(pk=task.pk)
    if task.source == ErrorLocalizerSource.OBSERVE:
        execution_id = _stored_usage_event_id(task)
        if execution_id:
            row = row.filter(metadata__usage_event_id=execution_id)
        else:
            # Never let a legacy worker update a row that has since been stamped.
            row = row.filter(metadata=task.metadata)
    return row


def _task_localizer_write(task, method, *args, **kwargs):
    """Fence model state transitions without holding locks during paid work."""
    if task.source == ErrorLocalizerSource.OBSERVE:
        with transaction.atomic(using="default"):
            # exists() selects a constant, dropping the table from Django's
            # FOR UPDATE OF clause. Select the PK to lock only this row.
            row = _task_localizer_row(task).select_for_update(of=("self",))
            if row.values_list("pk", flat=True).first() is None:
                return False
            method(*args, **kwargs)
    else:
        method(*args, **kwargs)
    return True


def _task_localizer_current_metadata(entry):
    # Admission/publication compare against the current primary, not a matching
    # entry id in an ambient engine context left by a synchronous caller.
    from tracer.services.eval_tasks.entries import writing_onto_entry

    with writing_onto_entry(
        str(entry.id),
        output_metadata=entry.output_metadata,
    ):
        return _task_localizer_metadata(entry)


def _task_localizer_gate(task, expected_execution_id):
    """Recheck the owning task immediately before this asynchronous paid step."""
    if task.source != ErrorLocalizerSource.OBSERVE:
        return None, None
    from tracer.models.eval_task import EvalTask

    try:
        from tracer.services.eval_tasks.gates import spend_gate, upstream_gate
    except ImportError:
        from model_hub._compat.eval_tasks_gates import spend_gate, upstream_gate

    try:
        entry = EvalLogger.objects.using("default").get(id=task.source_id)
    except EvalLogger.DoesNotExist:
        return None, "localization entry missing"
    metadata = task.metadata or {}
    if not entry.eval_task_id and not metadata.get("eval_task_id"):
        return None, None
    owner = (metadata.get("eval_task_id"), metadata.get("eval_entry_id"))
    if owner != (str(entry.eval_task_id), str(task.source_id)):
        return None, "localization ownership mismatch"
    if (
        not expected_execution_id
        or _stored_usage_event_id(task) != expected_execution_id
        or not _task_localizer_row(task).exists()
    ):
        return None, "localization execution mismatch"
    if (
        _task_localizer_current_metadata(entry).get(_USAGE_EVENT_ID)
        != expected_execution_id
    ):
        # The primary publishes the new config_hash in mark_terminal, *after*
        # scheduling localization. Defer until the comparison is conclusive.
        if entry.status == "running":
            return None, "primary execution not finalized"
        return None, "localization execution mismatch"
    try:
        owning_task = (
            EvalTask.objects.using("default").select_related("project").get(id=owner[0])
        )
    except EvalTask.DoesNotExist:
        return None, "localization owning task missing"
    if str(owning_task.project.organization_id) != str(task.organization_id):
        return None, "localization ownership mismatch"
    workspace_id = owning_task.project.workspace_id
    if task.workspace_id is None:
        # Historical localizations had no workspace. Only the same org's
        # active default can adopt them, never a different task workspace.
        try:
            workspace = Workspace.objects.using("default").get(
                organization_id=task.organization_id,
                is_default=True,
                is_active=True,
            )
        except Workspace.DoesNotExist:
            return None, "localization ownership mismatch"
        if workspace_id is not None and str(workspace_id) != str(workspace.id):
            return None, "localization ownership mismatch"
        task.workspace = workspace
        if not _task_localizer_write(task, task.save, update_fields=["workspace"]):
            return None, "localization execution mismatch"
    if workspace_id is not None and str(workspace_id) != str(task.workspace_id):
        return None, "localization ownership mismatch"
    if owning_task.status in {"paused", "failed", "deleted"}:
        return None, "owning task is not active"
    from temporalio import activity

    try:
        from tracer.services.eval_tasks.gates import MAX_UPSTREAM_ATTEMPTS
    except ImportError:
        from model_hub._compat.eval_tasks_gates import MAX_UPSTREAM_ATTEMPTS

    # Direct callers have no retry scheduler; finish the wait as a skip there.
    attempt = (
        activity.info().attempt if activity.in_activity() else MAX_UPSTREAM_ATTEMPTS
    )
    reason = upstream_gate(owning_task, entry, attempt=attempt) or spend_gate(
        owning_task
    )
    return owner, reason


def _task_localizer_publish_results(task, error_analysis, selected_input_key):
    """Merge result keys on the primary only while this execution is current."""
    from django.db.models import F, Func, JSONField, Value
    from django.db.models.functions import Coalesce

    with transaction.atomic(using="default"):
        try:
            entry = (
                EvalLogger.objects.using("default")
                .select_for_update(of=("self",))
                .get(id=task.source_id)
            )
        except EvalLogger.DoesNotExist:
            return False
        if entry.eval_task_id or (task.metadata or {}).get("eval_task_id"):
            if _task_localizer_current_metadata(entry).get(
                _USAGE_EVENT_ID
            ) != _stored_usage_event_id(task):
                return False
        EvalLogger.objects.using("default").filter(id=entry.id).update(
            output_metadata=Func(
                Coalesce(F("output_metadata"), Value({}, output_field=JSONField())),
                Value(
                    {
                        "error_analysis": error_analysis,
                        "selected_input_key": selected_input_key,
                        "input_types": task.input_types,
                        "input_data": task.input_data,
                    },
                    output_field=JSONField(),
                ),
                function="",
                template="(%(expressions)s)",
                arg_joiner=" || ",
                output_field=JSONField(),
            ),
        )
    return True


def _task_localizer_cost(localizer):
    """Use the same reported cost fallback for billing and the task ledger."""
    reported = None
    for obj in (
        localizer,
        getattr(localizer, "llm", None),
        getattr(getattr(localizer, "error_agent", None), "llm", None),
    ):
        cost = getattr(obj, "cost", None)
        if isinstance(cost, dict) and cost.get("total_cost") is not None:
            reported = cost
            if cost["total_cost"]:
                return cost
    return reported


def _task_localizer_saved_outcome(task):
    if task.source == ErrorLocalizerSource.OBSERVE:
        receipt = (task.metadata or {}).get("_localizer_settlement")
        if receipt and receipt["event_id"] == _stored_usage_event_id(task):
            return receipt["outcome"]
    return None


def _task_localizer_amount(localizer, *, task_owned=True):
    from decimal import Decimal, InvalidOperation

    cost = _task_localizer_cost(localizer) or {}
    if task_owned and "requests" in cost:
        if "usage_complete" in cost:
            if cost["usage_complete"] is not True:
                return None
        else:
            # Older SDK reports zero-filled missing counters. Only one request
            # with both counters positive is unambiguous without the new flag.
            usage = cost.get("token_usage") or {}
            if cost["requests"] != 1 or not all(
                type(usage.get(key)) is int and usage[key] > 0
                for key in ("prompt_tokens", "completion_tokens")
            ):
                return None
    try:
        amount = Decimal(str(cost["total_cost"]))
        if amount.is_finite() and 0 <= amount < Decimal("1e12"):
            return amount
    except (KeyError, ValueError, InvalidOperation):
        pass
    return None


def _task_localizer_event(task, localizer, amount):
    """Snapshot the event ID, occurrence time, raw USD and optional telemetry.

    Absence of `amount` means this intent has *not* yet been priced in credits.
    Previously persisted (priced) payloads need no conversion.
    """
    try:
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.utils.event_properties import llm_usage_properties
    except ImportError:
        return None  # OSS has no billing event, but still keeps task USD.
    try:
        tokens = llm_usage_properties(getattr(localizer, "error_agent", None))
    except Exception:  # noqa: BLE001
        tokens = {}  # Optional telemetry cannot invalidate the raw charge.
    event_id = _stored_usage_event_id(task)
    return UsageEvent(
        **({"event_id": event_id} if event_id else {}),
        org_id=str(task.organization_id),
        event_type=BillingEventType.ERROR_LOCALIZER,
        properties={
            "source": "error_localizer",
            "source_id": str(task.id),
            "raw_cost_usd": str(amount),
            **tokens,
        },
    ).model_dump(mode="json", exclude={"amount"})


def _task_localizer_price(payload):
    from decimal import Decimal

    from ee.usage.services.config import BillingConfig

    raw = Decimal(payload["properties"]["raw_cost_usd"])
    return {**payload, "amount": BillingConfig.get().calculate_ai_credits(raw)}


def _task_localizer_legacy_log(api_call_log_row, refund, failed):
    if refund:
        if refund_cost_for_api_call is not None:
            return refund_cost_for_api_call(api_call_log_row)
    elif api_call_log_row is not None:
        api_call_log_row.status = (
            APICallStatusChoices.ERROR if failed else APICallStatusChoices.SUCCESS
        ).value
        api_call_log_row.save(update_fields=["status", "updated_at"])


def _task_localizer_deliver(task_id):
    """Acknowledge each legacy write atomically, and freeze credits before emit.

    emit() swallows stream failures. Only a consumer receipt retires an event;
    replay uses the exact priced payload, independently of generation/status.
    """
    from django.conf import settings

    rows = ErrorLocalizerTask.all_objects.using("default")
    due = rows.filter(pk=task_id, metadata___localizer_retry_at__lte=int(time.time()))
    sending = []
    with transaction.atomic(using="default"):
        task = due.select_for_update(of=("self",)).first()
        if task is None:
            return
        metadata = dict(task.metadata)
        legacy = metadata.pop("_localizer_legacy", {})
        for event_id, intent in list(legacy.items()):
            try:
                with transaction.atomic(using="default"):
                    log = APICallLog.objects.using("default").get(
                        pk=intent["pk"], organization_id=task.organization_id
                    )
                    result = _task_localizer_legacy_log(
                        log, intent["refund"], intent["failed"]
                    )
                    if intent["refund"] and log.deducted_cost > 0 and result is None:
                        # The legacy refunder swallows exceptions and returns None.
                        raise RuntimeError("localizer refund not written")
                del legacy[event_id]
            except Exception:
                logger.exception(
                    "error_localizer_legacy_delivery_failed", event_id=event_id
                )

        pending = metadata.pop("_localizer_outbox", {})
        if pending and settings.USAGE_EVENTS_ENABLED:
            from ee.usage.models.usage import UsageEventLog

            confirmed = (
                UsageEventLog.objects.using("default")
                .filter(
                    organization_id=task.organization_id,
                    event_id__in=pending,
                )
                .values_list("event_id", flat=True)
            )
            for event_id in confirmed:
                pending.pop(str(event_id), None)
            for event_id, payload in pending.items():
                if "amount" not in payload:
                    try:
                        with transaction.atomic(using="default"):
                            payload = _task_localizer_price(payload)
                    except Exception:
                        logger.exception(
                            "error_localizer_pricing_failed", event_id=event_id
                        )
                        continue
                    pending[event_id] = payload
                sending.append(payload)
        if legacy:
            metadata["_localizer_legacy"] = legacy
        if pending:
            metadata["_localizer_outbox"] = pending
        if pending or legacy:
            metadata["_localizer_retry_at"] = int(time.time()) + 300
        else:
            del metadata["_localizer_retry_at"]
        rows.filter(pk=task_id).update(metadata=metadata)

    if sending:
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit

        for payload in sending:
            emit(UsageEvent(**payload))


def _task_localizer_drain_outbox():
    due = ErrorLocalizerTask.all_objects.using("default").filter(
        metadata___localizer_retry_at__lte=int(time.time())
    )
    for task_id in due.order_by("metadata___localizer_retry_at", "id").values_list(
        "id", flat=True
    )[:50]:
        _task_localizer_deliver(task_id)


def _task_localizer_deliver_ownerless(
    task, api_call_log_row, localizer, amount, refund
):
    """Non-task actions keep their historical status-before-billing ordering."""
    _task_localizer_legacy_log(api_call_log_row, refund, failed=False)
    if not refund:
        try:
            from ee.usage.schemas.events import UsageEvent
            from ee.usage.services.emitter import emit

            payload = _task_localizer_event(task, localizer, amount or 0)
            if payload is not None:
                emit(UsageEvent(**_task_localizer_price(payload)))
        except Exception:
            logger.warning("error_localizer_metering_failed", task_id=str(task.id))


def _task_localizer_queue_refund(task, api_call_log_row):
    """Durably queue the refund of a debit whose paid work never dispatched."""
    if api_call_log_row is None:
        return
    try:
        with transaction.atomic(using="default"):
            rows = ErrorLocalizerTask.all_objects.using("default")
            locked = rows.select_for_update(of=("self",)).get(pk=task.pk)
            metadata = dict(locked.metadata or {})
            # Keyed per debit: never collides with a settlement intent.
            metadata.setdefault("_localizer_legacy", {})[
                f"refund:{api_call_log_row.pk}"
            ] = {
                "pk": str(api_call_log_row.pk),
                "refund": True,
                "failed": False,
            }
            metadata["_localizer_retry_at"] = int(time.time())
            rows.filter(pk=task.pk).update(metadata=metadata)
    except Exception:
        logger.exception("error_localizer_refund_intent_failed", task_id=str(task.pk))
        # Without a durable intent, at least attempt the refund now.
        _task_localizer_legacy_log(api_call_log_row, refund=True, failed=False)
        return
    try:
        _task_localizer_deliver(task.pk)
    except Exception:
        logger.exception("error_localizer_refund_delivery_failed", task_id=str(task.pk))


def _task_localizer_settle(
    task, owner, localizer, outcome, amount, refund, api_call_log_row
):
    """Commit the terminal decision, USD and delivery intents together, before
    doing anything that would require replaying the provider if it failed.
    """
    if owner is None:
        # Transient worker data, never stored as a settlement receipt.
        return {**outcome, "_ownerless_delivery": (localizer, amount, refund)}

    from django.conf import settings

    try:
        from tracer.models.eval_task import EvalTaskCost
    except ImportError:
        from model_hub._compat.ext_symbols import EvalTaskCost
    try:
        from tracer.services.eval_tasks.costs import record_eval_cost
    except ImportError:
        from model_hub._compat.eval_tasks_costs import record_eval_cost

    event_id = _stored_usage_event_id(task)
    with transaction.atomic(using="default", durable=True):
        locked = (
            ErrorLocalizerTask.all_objects.using("default")
            .select_for_update(of=("self",))
            .get(pk=task.pk)
        )
        current = _stored_usage_event_id(locked) == event_id
        receipt = _task_localizer_saved_outcome(locked) if current else None
        if receipt is not None:
            return receipt
        # A late duplicate must not bill its differing amount, even after a
        # newer generation has replaced the result receipt on this shared row.
        if (
            EvalTaskCost.objects.using("default")
            .filter(billable_run_id=event_id)
            .exists()
        ):
            return {
                "status": "failed",
                "reason": "Localization already accounted; result unavailable.",
            }
        record_eval_cost({"total_cost": amount}, billable_run_id=event_id, owner=owner)
        metadata = dict(locked.metadata or {})
        event = None
        if settings.USAGE_EVENTS_ENABLED and not refund and amount is not None:
            event = _task_localizer_event(task, localizer, amount)
            if event is not None:
                metadata.setdefault("_localizer_outbox", {})[event_id] = event
        if api_call_log_row is not None:
            metadata.setdefault("_localizer_legacy", {})[event_id] = {
                "pk": str(api_call_log_row.pk),
                "refund": refund,
                "failed": outcome["status"] == "failed",
            }
        if api_call_log_row is not None or event is not None:
            metadata["_localizer_retry_at"] = int(time.time())
        if current:
            metadata["_localizer_settlement"] = {
                "event_id": event_id,
                "outcome": outcome,
            }
        ErrorLocalizerTask.all_objects.using("default").filter(pk=task.pk).update(
            metadata=metadata
        )

    if api_call_log_row is not None or event is not None:
        try:
            _task_localizer_deliver(task.pk)
        except Exception:
            logger.exception(
                "error_localizer_outbox_delivery_failed", event_id=event_id
            )
    return outcome


def _task_localizer_run(task, cost_owner, api_call_log_row):
    localizer = None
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

    except Exception as exc:  # noqa: BLE001
        return _task_localizer_failure(
            task, cost_owner, localizer, exc, api_call_log_row
        )

    if cost_owner is not None:
        # Usage checks, the legacy debit, and evaluator setup can all take
        # time. Recheck both generations at the last point before paid work.
        entry = EvalLogger.objects.using("default").filter(pk=task.source_id).first()
        if (
            entry is None
            or _task_localizer_current_metadata(entry).get(_USAGE_EVENT_ID)
            != _stored_usage_event_id(task)
            or not _task_localizer_row(task).exists()
        ):
            _task_localizer_queue_refund(task, api_call_log_row)
            return {"status": "skipped", "reason": "localization execution mismatch"}

    try:
        result = localizer.localize_errors()
    except Exception as exc:  # noqa: BLE001
        return _task_localizer_failure(
            task, cost_owner, localizer, exc, api_call_log_row
        )

    if not result.analysis:
        outcome = {
            "status": "skipped",
            "reason": result.skip_reason
            or "Error localization did not produce any results.",
        }
        return _task_localizer_settle(
            task, cost_owner, localizer, outcome, 0, True, api_call_log_row
        )
    outcome = {
        "status": "completed",
        "analysis": result.analysis,
        "key": result.selected_key,
    }
    return _task_localizer_settle(
        task,
        cost_owner,
        localizer,
        outcome,
        _task_localizer_amount(localizer, task_owned=cost_owner is not None),
        False,
        api_call_log_row,
    )


def _task_localizer_failure(task, cost_owner, localizer, exc, api_call_log_row):
    failure_code = (
        exc.code.value
        if isinstance(exc, LocalizationFailure)
        else exc.code
        if isinstance(exc, MediaToolUnavailable)
        else "unexpected_error"
    )
    logger.error(
        "error_localizer_failed",
        task_id=str(task.id),
        source_id=str(task.source_id),
        failure_code=failure_code,
        error_type=type(exc).__name__,
    )
    reason = f"Error localization failed ({failure_code})."
    if isinstance(exc, MediaToolUnavailable):
        # Our own text (tool, feature, image to use); no case content.
        reason = f"{reason} {exc}"
    outcome = {"status": "failed", "reason": reason}
    # A turn or budget cap terminates paid work. Other failed/refunded
    # actions, including construction errors, incur no customer charge.
    refund = cost_owner is None or failure_code not in {"max_turns", "budget_exhausted"}
    amount = 0 if refund else _task_localizer_amount(localizer)
    return _task_localizer_settle(
        task, cost_owner, localizer, outcome, amount, refund, api_call_log_row
    )


@temporal_activity(time_limit=3600, queue="tasks_xl", rate_limit="100/s")
def process_single_error_localization(task_id, expected_execution_id=None):
    """Process only the execution carried by the dispatched Observe activity."""
    from tfc.routers import force_primary

    try:
        close_old_connections()
        with force_primary():
            task = ErrorLocalizerTask.objects.get(id=task_id)
        if (
            task.source == ErrorLocalizerSource.OBSERVE
            and _stored_usage_event_id(task) != expected_execution_id
        ):
            # A queued (possibly unversioned) activity cannot adopt a refresh.
            return

        def write(method, *args, **kwargs):
            return _task_localizer_write(task, method, *args, **kwargs)

        api_call_log_row = None

        outcome = _task_localizer_saved_outcome(task)
        if outcome is None:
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
                write(task.mark_as_skipped, reason)
                return

            cost_owner, gate_reason = _task_localizer_gate(task, expected_execution_id)
            if gate_reason:
                if gate_reason == "primary execution not finalized":
                    _task_localizer_row(task).filter(
                        status=ErrorLocalizerStatus.RUNNING
                    ).update(
                        status=ErrorLocalizerStatus.PENDING,
                    )
                else:
                    write(task.mark_as_skipped, gate_reason)
                return

            # Make sure the task is marked as running
            if task.status != ErrorLocalizerStatus.RUNNING:
                if not write(task.mark_as_running):
                    return

            if not task.workspace:
                task.workspace = Workspace.objects.get(
                    organization=task.organization, is_default=True, is_active=True
                )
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
                        write(
                            task.mark_as_failed,
                            usage_check.reason or "Usage limit exceeded",
                        )
                    raise ValueError(usage_check.reason or "Usage limit exceeded")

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
                    logger.error(
                        "API call not allowed : Error validating the api call."
                    )
                    write(
                        task.mark_as_failed,
                        "API call not allowed : Error validating the api call.",
                    )
                    raise ValueError(
                        "API call not allowed : Error validating the api call."
                    )

                if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
                    error_message = get_error_for_api_status(api_call_log_row.status)
                    write(task.mark_as_failed, error_message)
                    return

            outcome = _task_localizer_run(task, cost_owner, api_call_log_row)

        if outcome["status"] == "completed":
            error_analysis = outcome["analysis"]
            selected_input_key = outcome["key"]
            fenced = write(task.mark_as_completed, error_analysis, selected_input_key)
            if fenced and not _has_localized_segments(error_analysis):
                task.error_message = (
                    "No part of the input could be pinned as the cause of this failure."
                )
                fenced = write(task.save, update_fields=["error_message"])
        else:
            mark = (
                task.mark_as_failed
                if outcome["status"] == "failed"
                else task.mark_as_skipped
            )
            fenced = write(mark, outcome["reason"])

        # Ownerless intents are never persisted and a lost fence is not retried,
        # so deliver the decided debit/refund and usage event now.
        if "_ownerless_delivery" in outcome:
            _task_localizer_deliver_ownerless(
                task, api_call_log_row, *outcome["_ownerless_delivery"]
            )
        if not fenced or outcome["status"] != "completed":
            return

        logger.info(f"Error Localization task {task.id} completed")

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
                if refund_cost_for_api_call is not None:
                    refund_cost_for_api_call(api_call_log_row)
                write(task.mark_as_failed, str(e))

        elif task.source == ErrorLocalizerSource.OBSERVE:
            try:
                if not _task_localizer_publish_results(
                    task, error_analysis, selected_input_key
                ):
                    # The charge still belongs to the originating run, but its
                    # analysis must not be published onto a newer source run.
                    return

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
                if _task_localizer_saved_outcome(task) is not None or (
                    task.metadata or {}
                ).get("eval_task_id"):
                    # Retry result delivery, not payment or the provider call.
                    raise
                if refund_cost_for_api_call is not None:
                    refund_cost_for_api_call(api_call_log_row)
                write(task.mark_as_failed, str(e))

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
                if refund_cost_for_api_call is not None:
                    refund_cost_for_api_call(api_call_log_row)
                write(task.mark_as_failed, str(e))
    finally:
        close_old_connections()
