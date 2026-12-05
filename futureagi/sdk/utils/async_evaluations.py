"""
SDK async evaluations - on-demand execution via Temporal workflows.

This module handles async evaluation requests from the SDK. When an async
evaluation is requested, it creates an Evaluation object and immediately
starts a Temporal workflow to process it (replacing the old polling-based
Celery approach).
"""

import structlog
from django.utils import timezone

from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.utils.evaluation_workflow_state import ABSENT, workflow_state
from tfc.middleware.workspace_context import get_current_organization

logger = structlog.get_logger(__name__)

START_FAILURE_MESSAGE = "The evaluation could not be started. Please retry."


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
):
    results = []
    if not inputs or not isinstance(list(inputs.values())[0], list):
        raise ValueError("Inputs must be a list")

    keys = list(inputs.keys())
    num_items = len(inputs[keys[0]])

    for i in range(num_items):
        input_item = {key: inputs[key][i] for key in keys}
        result = _handle_single_async_eval(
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
        )
        results.append(result)

    return results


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
):
    if trace_eval:
        trace_data = {"span_id": span_id, "custom_eval_name": custom_eval_name}
    else:
        trace_data = None

    _org = get_current_organization() or user.organization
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

    # Start workflow immediately instead of waiting for polling
    try:
        from tfc.temporal.evaluations import start_evaluation_workflow

        start_evaluation_workflow(evaluation_id=str(evaluation.id))
        logger.info(f"Started evaluation workflow for {evaluation.id}")
    except Exception as e:
        logger.exception(
            f"Failed to start evaluation workflow for {evaluation.id}: {e}"
        )
        # Don't fail the API call. The start may have raised after Temporal
        # accepted it (e.g. a timeout), in which case the workflow will still
        # run: failing the row would let a client retry a paid duplicate. Fail
        # the row only when the workflow is confirmed absent; otherwise leave
        # it PENDING.
        # Only touch the row if it is still PENDING, so we never overwrite
        # progress from a worker that did start. The exception text stays in
        # the server log; the stored message is client-visible (returned by
        # GET new-eval/?eval_id=).
        try:
            state = workflow_state(str(evaluation.id))
            if state != ABSENT:
                logger.warning(
                    "evaluation_start_failed_workflow_not_confirmed_absent",
                    evaluation_id=str(evaluation.id),
                    workflow_state=state,
                )
                return {
                    "name": eval_template.name,
                    "output_type": eval_template.config.get("output", "score"),
                    "eval_id": str(evaluation.id),
                }
            # Unscoped manager: this runs outside the row's workspace context.
            Evaluation.no_workspace_objects.filter(
                id=evaluation.id, status=StatusChoices.PENDING
            ).update(
                status=StatusChoices.FAILED,
                error_message=START_FAILURE_MESSAGE,
                updated_at=timezone.now(),
            )
        except Exception:
            logger.exception(
                f"Failed to mark evaluation {evaluation.id} as failed after start error"
            )

    return {
        "name": eval_template.name,
        "output_type": eval_template.config.get("output", "score"),
        "eval_id": str(evaluation.id),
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
