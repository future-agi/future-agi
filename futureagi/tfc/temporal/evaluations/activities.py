"""
Temporal activities for SDK evaluations (on-demand execution).

These activities process individual Evaluation objects immediately when
triggered, rather than being polled by a scheduled job.
"""

from django.db import close_old_connections
from temporalio import activity

from tfc.telemetry import otel_sync_to_async
from tfc.temporal.evaluations.types import (
    RunSingleEvaluationInput,
    RunSingleEvaluationOutput,
)
from tfc.utils.evaluation_denials import EvaluationDenied

# =============================================================================
# Synchronous Helper Functions
# =============================================================================


def _failure_message(error: BaseException) -> str:
    """The reason a failed run records and returns, never the judge's text.

    The SDK wraps the run's error as its first argument; a setup error or a
    missing input inside it keeps its own text, anything else the fixed reason.
    """
    from model_hub.views.utils.evals import failed_evaluation_reason

    cause = error.args[0] if error.args else None
    return failed_evaluation_reason(
        cause if isinstance(cause, BaseException) else error
    )


def _run_single_evaluation_sync(evaluation_id: str) -> dict:
    """
    Synchronous implementation of running a single Evaluation.

    This is the core logic from _run_and_update_evaluation in async_evaluations.py,
    refactored to work as a Temporal activity.
    """
    close_old_connections()
    evaluation = None

    try:
        from model_hub.models.evaluation import Evaluation, StatusChoices
        from model_hub.tasks.user_evaluation import (
            trigger_error_localization_for_standalone,
        )
        from sdk.utils.evaluations import _run_eval, evaluation_status_for_result
        from tracer.utils.inline_evals import trigger_inline_eval

        evaluation = Evaluation.objects.select_related(
            "user", "eval_template", "workspace", "organization"
        ).get(id=evaluation_id)

        # Mark as processing, unless the row was already settled (a retry after
        # the result was saved) or failed (start-failure handling or the
        # PENDING reconciler): a conditional update keeps us from resurrecting
        # a row that pollers have treated as final.
        moved = Evaluation.no_workspace_objects.filter(
            id=evaluation_id,
            status__in=[StatusChoices.PENDING, StatusChoices.PROCESSING],
        ).update(status=StatusChoices.PROCESSING)
        if not moved:
            # Leave the row untouched (no save in finally).
            settled, evaluation = evaluation.status, None
            if settled in (StatusChoices.COMPLETED, StatusChoices.FAILED):
                return {"evaluation_id": evaluation_id, "status": settled}
            return {
                "evaluation_id": evaluation_id,
                "status": "skipped",
                "error": "evaluation is no longer pending",
            }
        evaluation.status = StatusChoices.PROCESSING

        # Run the actual evaluation
        eval_result = _run_eval(
            eval_template=evaluation.eval_template,
            inputs=evaluation.input_data,
            model=evaluation.model_name,
            user=evaluation.user,
            workspace=evaluation.workspace,
            eval_config=evaluation.eval_config,
            # The organization stored with the evaluation, the request's when
            # it was queued: a worker has no request to resolve one from.
            organization=evaluation.organization,
            evaluation_id=str(evaluation.id),
        )

        # Update evaluation with results
        evaluation.data = eval_result.get("data")
        evaluation.reason = eval_result.get("reason")
        evaluation.runtime = eval_result.get("runtime")
        evaluation.model = eval_result.get("model")
        evaluation.metrics = eval_result.get("metrics")
        result_meta = eval_result.get("metadata")
        if isinstance(result_meta, dict):
            evaluation.metadata = {**result_meta, "_charged": True}
        else:
            evaluation.metadata = result_meta
        evaluation.output_type = eval_result.get("output")
        evaluation.value = eval_result.get("value")
        evaluation.status, evaluation.error_message = evaluation_status_for_result(
            eval_result
        )

        # NB: the engine's `failure` flag is a verdict indicator
        # (e.g. "this eval returned a Fail choice"), not an execution
        # failure. A run that produced a valid value/reason is always
        # COMPLETED from the API status perspective — the verdict is
        # carried in `value`/`output_type`. Real execution errors are
        # caught by the except branch below; a composite whose children
        # all failed (`execution_error`) is the one returned result stored FAILED.

        # Trigger error localization if enabled
        if evaluation.error_localizer_enabled:
            error_localize = trigger_error_localization_for_standalone(evaluation)
            evaluation.error_localizer = error_localize

        evaluation.save()

        # Trigger inline eval (for trace integration)
        trigger_inline_eval(evaluation)

        return {
            "evaluation_id": str(evaluation.id),
            "status": evaluation.status,
        }

    except EvaluationDenied as denial:
        if evaluation is None:
            raise
        evaluation.status = StatusChoices.FAILED
        evaluation.error_message = str(denial)
        evaluation.value = None
        evaluation.reason = str(denial)
        evaluation.metadata = {"denial": denial.as_dict()}
        evaluation.runtime = 0  # No evaluator executed; SDK runtime is non-nullable.
        return {
            "evaluation_id": evaluation_id,
            "status": "failed",
            "error": str(denial),
        }

    except Exception as e:
        if evaluation is None:
            raise  # Let the activity report the original lookup failure.
        from evaluations.engine.refusals import (
            INPUT_TOO_LARGE_NOT_SENT,
            input_too_large_refusal,
        )
        from tfc.ee_gates import describe_jev_error

        # The same typed code and text the sync response gives, so a poll can
        # tell a refused input or a Jev failure from any other error.
        refusal = input_too_large_refusal(e)
        described = None if refusal is not None else describe_jev_error(e)
        if refusal is not None:
            code, message = INPUT_TOO_LARGE_NOT_SENT, str(refusal)
        elif described:
            code, message = described["code"], described["message"]
        else:
            code, message = None, _failure_message(e)
        evaluation.status = StatusChoices.FAILED
        evaluation.error_message = message
        if code and isinstance(evaluation.metadata, (dict, type(None))):
            evaluation.metadata = {**(evaluation.metadata or {}), "error_code": code}

        return {
            "evaluation_id": evaluation_id,
            "status": "FAILED",
            "error": message,
        }

    finally:
        if evaluation is not None:
            try:
                evaluation.save()
            except Exception:
                pass
        close_old_connections()


# =============================================================================
# Activities
# =============================================================================


@activity.defn
async def run_single_evaluation_activity(
    input: RunSingleEvaluationInput,
) -> RunSingleEvaluationOutput:
    """
    Process a single Evaluation object.

    This activity is triggered immediately when an async evaluation is requested,
    rather than waiting for a polling job to pick it up.
    Uses Heartbeater for automatic heartbeats during long-running LLM calls.
    """
    from tfc.temporal.common.heartbeat import Heartbeater

    activity.logger.info(f"Running evaluation {input.evaluation_id}")

    try:
        async with Heartbeater():
            # Use otel_sync_to_async to propagate OTel context to the sync thread.
            # LLM spans will appear as children of the activity span.
            result = await otel_sync_to_async(
                _run_single_evaluation_sync, thread_sensitive=False
            )(input.evaluation_id)

        activity.logger.info(
            f"Evaluation {input.evaluation_id} completed with status: {result['status']}"
        )

        return RunSingleEvaluationOutput(
            evaluation_id=result["evaluation_id"],
            status=result["status"],
            error=result.get("error"),
        )

    except Exception as e:
        # The error class only: the text can quote a judge's reply.
        activity.logger.error(
            "Error running evaluation %s: %s",
            input.evaluation_id,
            type(e).__name__,
        )

        return RunSingleEvaluationOutput(
            evaluation_id=input.evaluation_id,
            status="FAILED",
            error=_failure_message(e),
        )


__all__ = [
    "run_single_evaluation_activity",
]
