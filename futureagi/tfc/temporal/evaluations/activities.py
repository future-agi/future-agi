"""
Temporal activities for SDK evaluations (on-demand execution).

These activities process individual Evaluation objects immediately when
triggered, rather than being polled by a scheduled job.
"""

from datetime import timedelta

from django.core.exceptions import ObjectDoesNotExist
from django.db import (
    DatabaseError,
    InterfaceError,
    OperationalError,
    close_old_connections,
    connection,
    transaction,
)
from django.utils import timezone
from temporalio import activity
from temporalio.exceptions import ApplicationError

from tfc.telemetry import otel_sync_to_async
from tfc.temporal.evaluations.types import (
    RunSingleEvaluationInput,
    RunSingleEvaluationOutput,
)
from tfc.utils.evaluation_denials import EvaluationDenied

# Errors of the database connection or server, not of the values being saved.
# A transaction can also be left unusable when its connection is lost.
_RETRYABLE_SAVE_ERRORS = (
    OperationalError,
    InterfaceError,
    transaction.TransactionManagementError,
)

# Each attempt runs the evaluator again, so leave the database time to recover.
_SETTLE_RETRY_DELAY = timedelta(minutes=2)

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


def _settled_outcome(evaluation_id: str) -> dict:
    """The outcome of a run whose row is not this run's to write."""
    from model_hub.models.evaluation import Evaluation, StatusChoices

    status = (
        Evaluation.no_workspace_objects.filter(id=evaluation_id)
        .values_list("status", flat=True)
        .first()
    )
    if status in (StatusChoices.COMPLETED, StatusChoices.FAILED):
        return {"evaluation_id": evaluation_id, "status": status}
    return {
        "evaluation_id": evaluation_id,
        "status": "skipped",
        "error": "evaluation is no longer pending",
    }


def _start_error_localizer(evaluation):
    """Create the error localizer task, or raise the database error that stopped it.

    The trigger logs its errors and returns None, which hides a failed query.
    Raising it rolls back the caller's transaction, so the result is not stored
    without its task. Any other error still leaves the result without a task.
    """
    from model_hub.tasks.user_evaluation import (
        trigger_error_localization_for_standalone,
    )

    query_errors: list[Exception] = []

    def watch(execute, sql, params, many, context):
        try:
            return execute(sql, params, many, context)
        except (DatabaseError, InterfaceError) as error:
            query_errors.append(error)
            raise

    with connection.execute_wrapper(watch):
        task = trigger_error_localization_for_standalone(evaluation)
    if query_errors:
        raise query_errors[0]
    return task


def _save_result(evaluation, evaluation_id: str) -> dict:
    """Store the result while the row is still PROCESSING.

    The row, its error localizer task and its inline eval commit together, so
    a retry after a database error finds all of them or none.
    """
    from model_hub.models.evaluation import Evaluation, StatusChoices
    from tracer.utils.inline_evals import trigger_inline_eval

    # The connection may have been idle for the whole evaluator run.
    close_old_connections()
    with transaction.atomic():
        owned = (
            Evaluation.no_workspace_objects.select_for_update()
            .filter(id=evaluation_id, status=StatusChoices.PROCESSING)
            .values_list("id", flat=True)
            .first()
        )
        if owned is not None:
            if evaluation.error_localizer_enabled:
                evaluation.error_localizer = _start_error_localizer(evaluation)
            evaluation.save()
            # Trigger inline eval (for trace integration)
            trigger_inline_eval(evaluation)
    if owned is None:
        return _settled_outcome(evaluation_id)
    return {"evaluation_id": evaluation_id, "status": evaluation.status}


def _save_failure(
    evaluation, evaluation_id: str, outcome_status: str, **fields
) -> dict:
    """Store FAILED while the row is still PROCESSING.

    Only the failure fields are written, so a result that cannot be stored
    does not also block its failure. A database error is raised to the caller.
    """
    from model_hub.models.evaluation import Evaluation, StatusChoices

    fields["status"] = StatusChoices.FAILED
    for name, value in fields.items():
        setattr(evaluation, name, value)

    close_old_connections()
    saved = Evaluation.no_workspace_objects.filter(
        id=evaluation_id, status=StatusChoices.PROCESSING
    ).update(updated_at=timezone.now(), **fields)
    if not saved:
        return _settled_outcome(evaluation_id)
    return {
        "evaluation_id": evaluation_id,
        "status": outcome_status,
        "error": fields["error_message"],
    }


def _run_failure_fields(evaluation, error: Exception) -> dict:
    """The fields a failed evaluator run stores."""
    from evaluations.engine.refusals import (
        INPUT_TOO_LARGE_NOT_SENT,
        input_too_large_refusal,
    )
    from tfc.ee_gates import describe_jev_error

    # The same typed code and text the sync response gives, so a poll can
    # tell a refused input or a Jev failure from any other error.
    refusal = input_too_large_refusal(error)
    described = None if refusal is not None else describe_jev_error(error)
    if refusal is not None:
        code, message = INPUT_TOO_LARGE_NOT_SENT, str(refusal)
    elif described:
        code, message = described["code"], described["message"]
    else:
        code, message = None, _failure_message(error)
    fields: dict = {"error_message": message}
    if code and isinstance(evaluation.metadata, (dict, type(None))):
        fields["metadata"] = {**(evaluation.metadata or {}), "error_code": code}
    return fields


def _run_single_evaluation_sync(evaluation_id: str) -> dict:
    """
    Synchronous implementation of running a single Evaluation.

    An evaluator failure is an outcome: it is stored on the row and returned.
    A database error while loading, claiming or settling the row is raised, so
    Temporal retries the activity instead of closing over an unsettled row.
    """
    close_old_connections()

    try:
        from model_hub.models.evaluation import Evaluation, StatusChoices
        from sdk.utils.evaluations import _run_eval, evaluation_status_for_result

        evaluation = Evaluation.objects.select_related(
            "user", "eval_template", "workspace", "organization"
        ).get(id=evaluation_id)

        # Mark as processing, unless the row was already settled (a retry after
        # the result was saved) or failed (start-failure handling or the
        # reconciler): a conditional update keeps us from resurrecting a row
        # that pollers have treated as final. A retry claims its own PROCESSING
        # row again. The reconciler measures a claim's age by updated_at.
        claimed = Evaluation.no_workspace_objects.filter(
            id=evaluation_id,
            status__in=[StatusChoices.PENDING, StatusChoices.PROCESSING],
        ).update(status=StatusChoices.PROCESSING, updated_at=timezone.now())
        if not claimed:
            return _settled_outcome(evaluation_id)
        evaluation.status = StatusChoices.PROCESSING

        try:
            # Run the actual evaluation
            eval_result = _run_eval(
                eval_template=evaluation.eval_template,
                inputs=evaluation.input_data,
                model=evaluation.model_name,
                user=evaluation.user,
                workspace=evaluation.workspace,
                eval_config=evaluation.eval_config,
                # The organization stored with the evaluation: a worker has no
                # request to resolve one from.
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
            # NB: the engine's `failure` flag is a verdict indicator
            # (e.g. "this eval returned a Fail choice"), not an execution
            # failure. A run that produced a valid value/reason is always
            # COMPLETED from the API status perspective — the verdict is
            # carried in `value`/`output_type`. Real execution errors are
            # caught by the except branches below; a composite whose children
            # all failed (`execution_error`) is the one returned result stored
            # FAILED.
            evaluation.status, evaluation.error_message = evaluation_status_for_result(
                eval_result
            )
        except EvaluationDenied as denial:
            return _save_failure(
                evaluation,
                evaluation_id,
                "failed",
                error_message=str(denial),
                value=None,
                reason=str(denial),
                metadata={"denial": denial.as_dict()},
                runtime=0,  # No evaluator executed; SDK runtime is non-nullable.
            )
        except Exception as e:  # noqa: BLE001 - evaluator errors become stored failures
            return _save_failure(
                evaluation,
                evaluation_id,
                "FAILED",
                **_run_failure_fields(evaluation, e),
            )

        try:
            return _save_result(evaluation, evaluation_id)
        except _RETRYABLE_SAVE_ERRORS:
            raise
        except Exception as e:
            # The database is reachable but this result cannot be stored, and
            # another attempt would not change that.
            return _save_failure(
                evaluation,
                evaluation_id,
                "FAILED",
                error_message=_failure_message(e),
            )

    finally:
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

    Raises when the row could not be settled, so the workflow's retry policy
    applies.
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

    except ObjectDoesNotExist as e:
        # No row to settle, and a retry would not find one.
        activity.logger.error(
            "Evaluation %s was not found: %s",
            input.evaluation_id,
            type(e).__name__,
        )

        return RunSingleEvaluationOutput(
            evaluation_id=input.evaluation_id,
            status="FAILED",
            error=_failure_message(e),
        )

    except Exception as e:  # noqa: BLE001 - activity failures must remain retryable
        # The error class only: the text can quote a judge's reply.
        activity.logger.error(
            "Error running evaluation %s: %s",
            input.evaluation_id,
            type(e).__name__,
        )

        raise ApplicationError(
            "The evaluation could not be settled.",
            type=type(e).__name__,
            next_retry_delay=_SETTLE_RETRY_DELAY,
        ) from None


__all__ = [
    "run_single_evaluation_activity",
]
