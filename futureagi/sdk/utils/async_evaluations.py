"""
SDK async evaluations - on-demand execution via Temporal workflows.

This module handles async evaluation requests from the SDK. When an async
evaluation is requested, it creates an Evaluation object and immediately
starts a Temporal workflow to process it (replacing the old polling-based
Celery approach).
"""

from functools import partial

import structlog
from django.db import transaction
from django.utils import timezone

from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.utils.evaluation_workflow_state import (
    ABSENT,
    workflow_id_state,
    workflow_state,
)
from tfc.middleware.workspace_context import get_current_organization

logger = structlog.get_logger(__name__)

START_FAILURE_MESSAGE = "The evaluation could not be started. Please retry."

# Bounded concurrency for batched CI/CD evaluation runs: keeps in-flight
# provider calls well below the per-org evaluation rate limit (avoids
# self-rate-limiting on 100-row evaluate-pipeline runs).
EVAL_BATCH_MAX_CONCURRENT = 5


def _start_evaluation_batch_workflow_safely(
    evaluation_ids: list[str], *, max_concurrent: int = EVAL_BATCH_MAX_CONCURRENT
) -> None:
    """Start one RunEvaluationBatchWorkflow for a batch.

    Runs as an on_commit callback, so it must never raise. On start failure,
    mark the batch's rows FAILED only when its workflow is confirmed absent,
    matching ``_start_evaluation_workflow_safely``: a start that raised after
    Temporal accepted it still runs, and failing the rows would let a client
    retry a paid duplicate.
    """
    if not evaluation_ids:
        return
    workflow_id: str | None = None
    try:
        from tfc.temporal.evaluations import start_evaluation_batch_workflow
        from tfc.temporal.evaluations.client import _get_batch_evaluation_workflow_id

        workflow_id = _get_batch_evaluation_workflow_id("sdk")
        workflow_id = start_evaluation_batch_workflow(
            evaluation_ids=evaluation_ids,
            max_concurrent=max_concurrent,
            workflow_id=workflow_id,
        )
        logger.info(
            "evaluation_batch_workflow_started",
            workflow_id=workflow_id,
            count=len(evaluation_ids),
            max_concurrent=max_concurrent,
        )
    except Exception as e:
        logger.exception(
            "evaluation_batch_workflow_start_failed",
            workflow_id=workflow_id,
            count=len(evaluation_ids),
            error=str(e),
        )
        try:
            if workflow_id is not None:
                state = workflow_id_state(workflow_id)
                if state != ABSENT:
                    logger.warning(
                        "evaluation_batch_start_failed_workflow_not_confirmed_absent",
                        workflow_id=workflow_id,
                        workflow_state=state,
                        count=len(evaluation_ids),
                    )
                    return
            Evaluation.no_workspace_objects.filter(
                id__in=evaluation_ids,
                status=StatusChoices.PENDING.value,
            ).update(
                status=StatusChoices.FAILED.value,
                error_message=START_FAILURE_MESSAGE,
                updated_at=timezone.now(),
            )
        except Exception:
            logger.exception(
                "evaluation_batch_start_failure_mark_failed",
                count=len(evaluation_ids),
            )


def _start_evaluation_workflow_safely(evaluation_id: str) -> None:
    """Start the evaluation workflow; on failure mark the row FAILED.

    Runs as an on_commit callback, so it must never raise: an exception here
    would propagate out of the caller's atomic block or the request.
    """
    try:
        from tfc.temporal.evaluations import start_evaluation_workflow

        start_evaluation_workflow(evaluation_id=evaluation_id)
        logger.info("evaluation_workflow_started", evaluation_id=evaluation_id)
    except Exception as e:
        logger.exception(
            "evaluation_workflow_start_failed",
            evaluation_id=evaluation_id,
            error=str(e),
        )
        # Don't fail the API call. The start may have raised after Temporal
        # accepted it (e.g. a timeout), in which case the workflow will still
        # run: failing the row would let a client retry a paid duplicate. Fail
        # the row only when the workflow is confirmed absent; otherwise leave
        # it PENDING and let the reconciler decide later.
        # Only touch the row if it is still PENDING, so we never overwrite
        # progress from a worker that did start. The exception text stays in
        # the server log; the stored message is client-visible (returned by
        # GET new-eval/?eval_id=).
        try:
            state = workflow_state(evaluation_id)
            if state != ABSENT:
                logger.warning(
                    "evaluation_start_failed_workflow_not_confirmed_absent",
                    evaluation_id=evaluation_id,
                    workflow_state=state,
                )
                return
            # Unscoped manager: this runs outside the row's workspace context.
            Evaluation.no_workspace_objects.filter(
                id=evaluation_id, status=StatusChoices.PENDING
            ).update(
                status=StatusChoices.FAILED,
                error_message=START_FAILURE_MESSAGE,
                updated_at=timezone.now(),
            )
        except Exception:
            logger.exception(
                "evaluation_mark_failed_after_start_error", evaluation_id=evaluation_id
            )


def _handle_async_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    span_id,
    custom_eval_name,
    trace_eval,
    is_batched,
    eval_config=None,
    error_localizer_enabled: bool = False,
    on_evaluation_created=None,
    organization=None,
    *,
    workspace_unpinned: bool = False,
):
    try:
        if is_batched:
            result = _handle_batched_async_eval(
                eval_template,
                inputs,
                model,
                user,
                workspace,
                span_id,
                custom_eval_name,
                trace_eval,
                eval_config,
                error_localizer_enabled,
                on_evaluation_created=on_evaluation_created,
                organization=organization,
                workspace_unpinned=workspace_unpinned,
            )
        else:
            result = _handle_single_async_eval(
                eval_template,
                inputs,
                model,
                user,
                workspace,
                span_id,
                custom_eval_name,
                trace_eval,
                eval_config,
                error_localizer_enabled,
                on_evaluation_created=on_evaluation_created,
                organization=organization,
                workspace_unpinned=workspace_unpinned,
            )
            result = [result]

        return [{"evaluations": result}]

    except Exception as e:
        raise e


def _handle_batched_async_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    span_id,
    custom_eval_name,
    trace_eval,
    eval_config,
    error_localizer_enabled: bool = False,
    on_evaluation_created=None,
    organization=None,
    *,
    workspace_unpinned: bool = False,
):
    results = []
    if not inputs or not isinstance(list(inputs.values())[0], list):
        raise ValueError("Inputs must be a list")

    keys = list(inputs.keys())
    num_items = len(inputs[keys[0]])
    evaluation_ids: list[str] = []

    for i in range(num_items):
        input_item = {key: inputs[key][i] for key in keys}
        result, eval_id = _create_async_eval_row(
            eval_template,
            input_item,
            model,
            user,
            workspace,
            span_id,
            custom_eval_name,
            trace_eval,
            eval_config,
            error_localizer_enabled,
            on_evaluation_created=on_evaluation_created,
            organization=organization,
            workspace_unpinned=workspace_unpinned,
        )
        results.append(result)
        evaluation_ids.append(eval_id)

    if evaluation_ids:
        transaction.on_commit(
            partial(
                _start_evaluation_batch_workflow_safely,
                evaluation_ids,
                max_concurrent=EVAL_BATCH_MAX_CONCURRENT,
            )
        )

    return results


def _create_async_eval_row(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    span_id,
    custom_eval_name,
    trace_eval,
    eval_config,
    error_localizer_enabled: bool = False,
    on_evaluation_created=None,
    organization=None,
    *,
    workspace_unpinned: bool = False,
):
    trace_data: dict[str, object] | None = None
    if trace_eval:
        trace_data = {"span_id": span_id, "custom_eval_name": custom_eval_name}
        if workspace_unpinned:
            trace_data["workspace_unpinned"] = True

    _org = organization or get_current_organization()
    if _org is None:
        raise ValueError("A request organization is required for async evaluation.")
    evaluation = Evaluation.objects.create(
        user=user,
        organization=_org,
        workspace=workspace,
        eval_template=eval_template,
        model_name=model,
        input_data=inputs,
        eval_config=eval_config or {},
        trace_data=trace_data,
        error_localizer_enabled=error_localizer_enabled,
    )
    if on_evaluation_created is not None:
        # Recorded before the workflow starts, so an in-flight
        # Idempotency-Key replay can return this eval id.
        on_evaluation_created(evaluation)
    return _format_async_eval_result(eval_template, evaluation.id), str(evaluation.id)


def _handle_single_async_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    span_id,
    custom_eval_name,
    trace_eval,
    eval_config,
    error_localizer_enabled: bool = False,
    on_evaluation_created=None,
    organization=None,
    *,
    workspace_unpinned: bool = False,
):
    result, eval_id = _create_async_eval_row(
        eval_template,
        inputs,
        model,
        user,
        workspace,
        span_id,
        custom_eval_name,
        trace_eval,
        eval_config,
        error_localizer_enabled,
        on_evaluation_created=on_evaluation_created,
        organization=organization,
        workspace_unpinned=workspace_unpinned,
    )

    # Start the workflow only once the row is committed: callers such as the
    # CI/CD pipeline create rows inside transaction.atomic, and a worker that
    # runs before the commit cannot see the row. With no open transaction
    # Django runs the callback immediately.
    transaction.on_commit(partial(_start_evaluation_workflow_safely, eval_id))

    return result


def _format_async_eval_result(eval_template, evaluation_id):
    """The per-item async response; an Idempotency-Key replay rebuilds it too."""
    return {
        "name": eval_template.name,
        "output_type": eval_template.config.get("output", "score"),
        "eval_id": str(evaluation_id),
    }


# =============================================================================
# Legacy Celery task removed - replaced by Temporal on-demand workflows
# =============================================================================
# The _run_async_evals Celery task that polled for PENDING evaluations every 30s
# has been replaced by Temporal workflows that execute immediately when an
# evaluation is requested. See: tfc/temporal/evaluations/
#
# The evaluation logic is now in: tfc/temporal/evaluations/activities.py
# =============================================================================
