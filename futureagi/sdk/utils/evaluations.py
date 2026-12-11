import hashlib
import hmac
import json
import time
import uuid
from typing import Any

import structlog
from django.conf import settings
from django.core.cache import cache

from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.custom_code_pause import (
    refuse_paused_custom_code_template,
)
from agentic_eval.core_evals.fi_utils.exceptions import CustomCodeEvalPausedError
from evaluations.engine.instance import choice_score_override
from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    input_too_large_refusal,
)
from evaluations.usage_step import step_event_id
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from model_hub.tasks.user_evaluation import trigger_error_localization_for_standalone
from model_hub.utils.scoring import (
    ChoiceScoreOverrideError,
    validate_choice_score_override,
)
from sdk.utils.api_errors import SDKAdmissionError
from sdk.utils.helpers import (
    _emit_jev_usage,
    _get_api_call_type,
    _get_billing_event_type,
    _without_unconfigured_jev_label,
)
from tfc.constants.api_calls import APICallStatusChoices
from tfc.utils.evaluation_denials import EvaluationDenied
from tracer.utils.inline_evals import trigger_inline_eval

logger = structlog.get_logger(__name__)

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None


class StandaloneEvaluationError(Exception):
    """Custom exception for errors during standalone evaluation.

    In a batch, the loop sets ``completed_results`` (the earlier items' results,
    already graded and charged) and ``failed_index`` (this item, not charged).
    """

    def __init__(self, *args):
        super().__init__(*args)
        self.completed_results: list[Any] | None = None
        self.failed_index: int | None = None


class SDKUsageDenied(SDKAdmissionError, EvaluationDenied):
    """A usage or billing refusal of an SDK evaluation, before any engine work.

    SDK handlers answer it with SDKAdmissionError's typed envelope (code,
    error_code, retryable and the usage fields). As an EvaluationDenied, a
    refused batch item carries completed_results and failed_index, and an
    async run records it as a denial that polling returns. An outage
    (SDKAdmissionError.unavailable) is not a policy refusal and stays a plain
    SDKAdmissionError.
    """

    def __init__(self, code, reason, *, metadata=None, usage_limit=False):
        super().__init__(code, reason, metadata=metadata, usage_limit=usage_limit)
        self.details = dict(self.metadata)

    def _response(self, general_methods):
        return self.to_response()


def _refuse_paused_custom_code(eval_template):
    """Refuse a paused custom code template before its cost is logged, as a
    failed run: StandaloneEvaluationError carrying the pause message."""
    try:
        refuse_paused_custom_code_template(eval_template)
    except CustomCodeEvalPausedError as e:
        raise StandaloneEvaluationError(e) from e


def _log_and_deduct_cost_for_standalone_eval(
    user,
    eval_template,
    is_futureagi_eval: bool,
    run_params,
    model=None,
    kb_id=None,
    workspace=None,
    runtime_config=None,
):
    log_config = {
        "reference_id": str(user.id),
        "is_futureagi_eval": is_futureagi_eval,
        "mappings": run_params,
        "required_keys": list(run_params.keys()),
        "source": "standalone_v2",
        "error_localizer": False,
    }

    api_call_type = _get_api_call_type(model, template=eval_template)
    if runtime_config is not None:
        # Can only remove the Jev label the run is not configured with.
        api_call_type = _without_unconfigured_jev_label(
            api_call_type, model, eval_template, runtime_config
        )

    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        check_usage = None

    if check_usage is not None:
        try:
            usage_check = check_usage(str(user.organization.id), api_call_type)
        except Exception as exc:
            logger.exception("SDK evaluation usage check failed")
            raise SDKAdmissionError.unavailable() from exc
        if not usage_check.allowed:
            raise SDKUsageDenied.from_usage_check(usage_check)

    if model:
        log_config.update({"model": str(model)})
    if kb_id:
        log_config.update({"kb_id": str(kb_id)})

    api_call_log_row = None
    if log_and_deduct_cost_for_api_request is not None:
        try:
            api_call_log_row = log_and_deduct_cost_for_api_request(
                organization=user.organization,
                api_call_type=api_call_type,
                source="standalone_v2",
                source_id=eval_template.id,
                config=log_config,
                workspace=workspace,
            )
        except Exception as exc:
            logger.exception("SDK evaluation cost admission failed")
            raise SDKAdmissionError.unavailable() from exc

        if not api_call_log_row:
            logger.warning(
                "sdk_evaluation_ledger_row_missing",
                organization_id=str(user.organization.id),
            )
            raise SDKAdmissionError.unavailable()

        if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
            refusal = {
                APICallStatusChoices.RATE_LIMITED.value: (
                    "RATE_LIMITED",
                    "API rate limit reached. Retry after the rate-limit window resets.",
                ),
                APICallStatusChoices.INSUFFICIENT_CREDITS.value: (
                    "INSUFFICIENT_CREDITS",
                    "Insufficient credits. Add credits in Settings > Billing.",
                ),
                APICallStatusChoices.RESOURCE_LIMIT.value: (
                    "RESOURCE_LIMIT",
                    "Usage limit reached. Review your allowance in Billing/Usage.",
                ),
            }.get(api_call_log_row.status)
            if refusal is not None:
                raise SDKUsageDenied(*refusal)
            logger.warning(
                "sdk_evaluation_ledger_status_unexpected",
                organization_id=str(user.organization.id),
                ledger_status=str(api_call_log_row.status),
            )
            raise SDKAdmissionError.unavailable()

    # NOTE: No pre-eval UsageEvent emission. The cost isn't known until the
    # eval finishes, and UsageEvent.amount defaults to 1 — emitting here
    # would charge a flat 1 credit on every call (and double-bill on success
    # alongside the post-eval cost-based emit in `_run_eval`). The UI path
    # in `model_hub/views/utils/evals.py` follows the same pattern: only the
    # post-eval cost-based event is emitted to the new billing system.
    return api_call_log_row


def _run_evaluation(run_params, eval_model, eval_instance, runner):
    """
    This is a simplified version of _execute_evaluation from tracer/utils/eval.py
    It runs the evaluation and returns the result.
    """
    # Apply the shared empty-input rules so the SDK path is consistent
    # with dataset/playground/tracing. For custom evals the validator
    # also fills any missing required_keys with "" so the engine's
    # "Missing required key" check passes; the eval still runs with a
    # partial_input warning attached to the response.
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    partial_input_warning, run_params = validate_eval_inputs(eval_model, run_params)

    result = eval_instance.run(**run_params)
    output_type = eval_model.config.get("output", "score")

    response = {
        "data": result.eval_results[0].get("data"),
        "failure": result.eval_results[0].get("failure"),
        "reason": result.eval_results[0].get("reason"),
        "runtime": result.eval_results[0].get("runtime"),
        "model": result.eval_results[0].get("model"),
        "metrics": result.eval_results[0].get("metrics"),
        "metadata": result.eval_results[0].get("metadata"),
        "output": output_type,
    }
    if partial_input_warning:
        response["warnings"] = [partial_input_warning]

    value = runner.format_output(result_data=response, eval_template=eval_model)
    response["value"] = value

    return response


def engine_runtime_config(eval_config):
    """The runtime_config the engine runs an SDK evaluation with.

    Downstream consumers (``create_eval_instance``) look at top-level keys
    like ``run_config`` for AgentEvaluator overrides, but the SDK wraps user
    input in ``params``. Every key in ``params`` (but a nested ``params``) is
    lifted to the top level, over the outer keys, so multi-KB
    (``knowledge_bases``), choice score and other runtime overrides work over
    the SDK as well. ConfigureEvaluationsSerializer validates this same config.
    """
    params = (eval_config or {}).get("params") or {}
    if isinstance(params, dict) and params:
        return {
            **(eval_config or {}),
            **{k: v for k, v in params.items() if k not in ("params",)},
        }
    return eval_config


def validate_sdk_choice_score_override(eval_template, eval_config) -> None:
    """Refuse an invalid Choices score override in an SDK eval config.

    The one save/request-time check of every SDK endpoint that takes an eval
    config (configure-evaluations, evaluate, the CI/CD pipeline). The config
    is checked as stored and as the engine runs it, ``engine_runtime_config``
    with the keys in ``params`` lifted over it.

    Raises:
        ChoiceScoreOverrideError: a ValueError; an error found only in the
            lifted config is prefixed "params: ".
    """
    validate_choice_score_override(eval_template, eval_config)
    try:
        validate_choice_score_override(
            eval_template, engine_runtime_config(eval_config)
        )
    except ChoiceScoreOverrideError as e:
        raise ChoiceScoreOverrideError(f"params: {e}") from e


def external_platform_runtime_config(eval_config):
    """The runtime_config an external-platform evaluation runs with.

    The stored SDK config as is, except for its Choices score override: that
    is the one of ``engine_runtime_config(eval_config)``, which SDK evaluate
    applies and ``validate_sdk_choice_score_override`` checked, so an override
    nested in ``params`` applies here too. No other key is lifted. When the
    two overrides agree (every config without one included), the stored
    config is returned unchanged (the same object).
    """
    override = choice_score_override(engine_runtime_config(eval_config))
    if override == choice_score_override(eval_config):
        return eval_config
    run_config = eval_config.get("run_config")
    return {
        **{k: v for k, v in eval_config.items() if k != "choice_scores"},
        "run_config": {
            **(run_config if isinstance(run_config, dict) else {}),
            "choice_scores": override,
        },
    }


def _metadata_with_ran_on_model(result):
    """The evaluator's metadata for the stored evaluation, with the model an
    agent evaluator's client ran on added under ``ran_on_model``.

    An agent evaluator's metadata is a JSON object string, and no SDK response
    returns the stored metadata. Any other evaluator's metadata is kept as is.
    """
    ran_on_model = getattr(getattr(result, "evaluator", None), "ran_on_model", None)
    if not isinstance(ran_on_model, str) or not ran_on_model:
        return result.metadata
    return json.dumps({**json.loads(result.metadata), "ran_on_model": ran_on_model})


def stored_ran_on_model(metadata: object) -> str | None:
    """The model a stored evaluation's metadata says its agent ran on, or None.

    The metadata is a JSON object string, a dict, or anything else an older
    evaluator stored; whatever it is, reading it never raises, and only a
    model name comes back.
    """
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    value = metadata.get("ran_on_model") if isinstance(metadata, dict) else None
    return value if isinstance(value, str) else None


def _run_composite_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    eval_config=None,
    *,
    evaluation_id: str | uuid.UUID | None = None,
):
    """Execute a composite EvalTemplate via the shared composite runner.

    Children are metered and billed individually inside ``run_eval_func`` while
    the parent writes a zero-cost composite usage row via
    ``execute_composite_children_sync``. Returns the same dict shape as
    ``_run_eval`` so both sync and async SDK evaluation paths work uniformly.
    """
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import (
        execute_composite_children_sync,
        prepare_composite_child,
    )

    user_org = getattr(user, "organization", None)
    child_links = list(
        CompositeEvalChild.objects.filter(parent_id=eval_template.id, deleted=False)
        .select_related("child", "pinned_version")
        .order_by("order")
    )
    if not child_links:
        raise StandaloneEvaluationError("Composite eval has no children.")

    prepared_children = {
        str(link.child_id): prepare_composite_child(link, org=user_org)
        for link in child_links
    }
    usage_step = (
        {
            "evaluated": evaluation_id,
            "run": evaluation_id,
            "evaluator": getattr(eval_template, "id", None),
        }
        if evaluation_id is not None
        else None
    )
    _engine_runtime_config = engine_runtime_config(eval_config) or {}

    start_time = time.time()
    try:
        outcome = execute_composite_children_sync(
            parent=eval_template,
            child_links=child_links,
            mapping=dict(inputs) if inputs else {},
            config=_engine_runtime_config,
            org=user_org,
            workspace=workspace,
            model=model,
            source="standalone_v2",
            usage_step=usage_step,
            prepared_children=prepared_children,
        )
    except (EvaluationDenied, SDKAdmissionError):
        raise
    except Exception as e:
        logger.exception(
            f"Standalone Composite Eval | Failed: user: {user.id}, error: {e}"
        )
        raise StandaloneEvaluationError(e) from e

    runtime_ms = int((time.time() - start_time) * 1000)
    if (
        getattr(eval_template, "aggregation_enabled", True)
        and outcome.aggregate_score is not None
    ):
        value: Any = outcome.aggregate_score
        output_type = "score"
        failure = outcome.aggregate_pass is False
    else:
        value = outcome.summary or ""
        output_type = (eval_template.config or {}).get("output", "text")
        failure = bool(outcome.child_results) and all(
            cr.status == "failed" for cr in outcome.child_results
        )

    data: dict[str, Any] = {
        "aggregate_score": outcome.aggregate_score,
        "aggregate_pass": outcome.aggregate_pass,
        "summary": outcome.summary,
        "children": [cr.model_dump() for cr in outcome.child_results],
    }
    if outcome.jury_report is not None:
        data["jury"] = outcome.jury_report

    logger.info(f"Standalone Composite Eval | Completed: user: {user.id}")
    return {
        "data": data,
        "failure": failure,
        "reason": outcome.summary or "",
        "runtime": runtime_ms,
        "model": model,
        "metrics": None,
        "metadata": None,
        "output": output_type,
        "value": value,
    }


def _run_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    eval_config=None,
    *,
    evaluation_id: str | uuid.UUID | None = None,
):
    """Run one standalone evaluation and bill it.

    ``evaluation_id`` is the async evaluation the worker runs. Its usage
    events are keyed to it, so a run the worker repeats after a restart or a
    retry emits the events it emitted before and is billed once. A call
    without one is its own event.
    """
    logger.info(
        f"Standalone Eval | Start: user: {user.id}, template: {eval_template.name}"
    )
    from evaluations.constants import FUTUREAGI_EVAL_TYPES
    from evaluations.engine import EvalRequest, run_eval
    from evaluations.engine import instance as eval_instance_module
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.services.eval_template_as_of import template_as_of_version
    from tfc.constants.api_calls import APICallTypeChoices

    user_org = getattr(user, "organization", None)
    if getattr(eval_template, "template_type", None) == "composite":
        return _run_composite_eval(
            eval_template,
            inputs,
            model,
            user,
            workspace,
            eval_config=eval_config,
            evaluation_id=evaluation_id,
        )
    if build_from_version_enabled():
        resolved_version = eval_instance_module.resolve_version(
            eval_template, organization=user_org
        )
        eval_template = template_as_of_version(eval_template, resolved_version)

    eval_type_id = (eval_template.config or {}).get("eval_type_id")
    if not eval_type_id:
        raise ValueError(
            f"eval_type_id not found in EvalTemplate config for {eval_template.name}"
        )
    _refuse_paused_custom_code(eval_template)
    # The SDK wraps user eval_config in {"params": {...}} (see
    # ConfigureEvaluationsSerializer / normalize_eval_runtime_config), so look
    # in both the top level (legacy/internal callers) and inside ``params``
    # (SDK callers).
    _params = (eval_config or {}).get("params") or {}
    kb_id = (
        (eval_config or {}).get("kb_id")
        or (eval_config or {}).get("knowledge_base_id")
        or _params.get("kb_id")
        or _params.get("knowledge_base_id")
    )

    _engine_runtime_config = engine_runtime_config(eval_config)

    futureagi_eval = eval_type_id in FUTUREAGI_EVAL_TYPES

    # --- Shared empty-input validation (must happen before cost
    # deduction so an invalid request never charges). For custom evals
    # the validator backfills missing required_keys with "" and may
    # return a partial_input warning. For system evals it keeps the
    # historical per-key strict behaviour.
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    try:
        partial_input_warning, inputs = validate_eval_inputs(
            eval_template,
            dict(inputs) if inputs else {},
            mapped_keys=(inputs or {}).keys(),
        )
    except ValueError as exc:
        # Validation runs before metering/engine execution; expose the same
        # typed 400 as other invalid standalone inputs, not a retryable 500.
        raise StandaloneEvaluationError(str(exc)) from exc

    gt_inputs = dict(inputs) if inputs else {}
    from model_hub.services.ground_truth_service import GroundTruthService

    GroundTruthService.inject_context(
        gt_inputs,
        eval_template,
        organization_id=user_org.id if user_org else None,
        workspace_id=workspace.id if workspace else None,
    )

    # --- Cost tracking (caller-side, before engine call) ---
    api_call_log_row = _log_and_deduct_cost_for_standalone_eval(
        user,
        eval_template,
        futureagi_eval,
        gt_inputs,
        model=model,
        kb_id=kb_id,
        workspace=workspace,
        runtime_config=_engine_runtime_config,
    )

    # --- Run eval via unified engine ---
    try:
        result = run_eval(
            EvalRequest(
                eval_template=eval_template,
                inputs=gt_inputs,
                model=model,
                kb_id=kb_id,
                runtime_config=_engine_runtime_config,
                organization_id=str(user.organization.id),
                workspace_id=str(workspace.id) if workspace else None,
            )
        )
    except Exception as e:
        from tfc.ee_gates import jev_error_message

        if input_too_large_refusal(e) is not None:
            logger.warning(
                "Standalone Eval | Refused: input too large to grade",
                user_id=str(user.id),
                error_code=INPUT_TOO_LARGE_NOT_SENT,
            )
        else:
            logger.exception(f"Standalone Eval | Failed: user: {user.id}, error: {e}")

        if api_call_log_row is not None:
            api_call_log_row.status = APICallStatusChoices.ERROR.value
            config_dict = json.loads(api_call_log_row.config)
            config_dict.update(
                {
                    "output": {
                        "output": None,
                        "reason": jev_error_message(e) or str(e),
                    },
                }
            )
            api_call_log_row.config = json.dumps(config_dict)
            api_call_log_row.save()

        raise StandaloneEvaluationError(e)  # noqa: B904

    # --- Update cost log with result (caller-side) ---
    eval_result = {
        "data": result.data,
        "failure": result.failure,
        "reason": result.reason,
        "runtime": result.runtime,
        "model": result.model_used,
        "metrics": result.metrics,
        "metadata": _metadata_with_ran_on_model(result),
        "output": result.output_type,
        "value": result.value,
    }

    output_payload = {
        "output": eval_result.get("value", ""),
        "reason": eval_result.get("reason", ""),
    }
    if partial_input_warning:
        output_payload["warnings"] = [partial_input_warning]
        eval_result["warnings"] = [partial_input_warning]

    if api_call_log_row is not None:
        config_dict = json.loads(api_call_log_row.config)
        config_dict.update(
            {
                "input": eval_result.get("data", {}),
                "output": output_payload,
            }
        )
        api_call_log_row.config = json.dumps(config_dict)
        api_call_log_row.status = APICallStatusChoices.SUCCESS.value
        api_call_log_row.save()

    # Dual-write: emit cost-based usage event for new billing system.
    # The pre-eval emit in _log_and_deduct_cost_for_standalone_eval has no
    # amount (cost is unknown until the eval runs), so without this post-eval
    # emit SDK/API-key evals never produce a billable UsageEvent. (TH-3402)
    try:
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
            from ee.usage.utils.event_properties import token_usage_properties
        except ImportError:

            def token_usage_properties(token_usage):
                return {}

        billing_config = None
        if BillingConfig is not None:
            billing_config = BillingConfig.get()
        if billing_config is not None:
            eval_cost = result.cost or {}
            token_usage = result.token_usage or {}
            llm_cost = eval_cost.get("total_cost", 0)
            per_run_fee = billing_config.get_eval_per_run_fee()
            actual_cost = llm_cost + per_run_fee
            credits = billing_config.calculate_ai_credits(actual_cost)

            # Can only remove the Jev label from what the caller's model gives.
            api_call_type = _without_unconfigured_jev_label(
                _get_api_call_type(model), model, eval_template, _engine_runtime_config
            )
            evaluator = getattr(result, "evaluator", None)
            # Keyed to the async evaluation the worker runs, when there is one.
            step_id = step_event_id(
                {
                    "evaluated": evaluation_id,
                    "run": evaluation_id,
                    "evaluator": getattr(eval_template, "id", None),
                }
            )
            if (
                emit is not None
                and UsageEvent is not None
                and not _emit_jev_usage(
                    evaluator,
                    org_id=str(user.organization.id),
                    run_id=step_id
                    or (
                        str(api_call_log_row.log_id)
                        if api_call_log_row
                        else str(uuid.uuid4())
                    ),
                )
            ):
                emit(
                    UsageEvent(
                        **({"event_id": step_id} if step_id else {}),
                        org_id=str(user.organization.id),
                        event_type=_get_billing_event_type(
                            api_call_type,
                            # The caller's model counts only while the run
                            # keeps its Jev label.
                            model
                            if api_call_type == APICallTypeChoices.JEV_EVALUATOR.value
                            else None,
                            getattr(result, "model_used", None),
                            evaluator=evaluator,
                        ),
                        amount=credits,
                        properties={
                            "source": "standalone_v2",
                            "source_id": str(eval_template.id),
                            "raw_cost_usd": str(actual_cost),
                            "log_id": str(api_call_log_row.log_id)
                            if api_call_log_row
                            else None,
                            **token_usage_properties(token_usage),
                        },
                    )
                )

    except Exception:
        pass  # Metering failure must not break the action

    logger.info(f"Standalone Eval | Completed: user: {user.id}")

    return eval_result


SKIPPED_STEP_KEY = "skipped_step"
SKIPPED_STEP_NOT_STORED = "not_stored"
SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED = "error_localization_not_started"
SKIPPED_STEP_NOT_ATTACHED_TO_SPAN = "not_attached_to_span"
SKIPPED_STEP_VALUES = (
    SKIPPED_STEP_NOT_STORED,
    SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED,
    SKIPPED_STEP_NOT_ATTACHED_TO_SPAN,
)


def _format_standalone_eval_result(
    eval_template, eval_result, eval_id, *, skipped_step=None
):
    result = {
        "name": eval_result.get("name", eval_template.name),
        "reason": eval_result.get("reason", ""),
        "runtime": eval_result.get("runtime", 0),
        "output": eval_result.get("value", ""),
        "output_type": eval_result.get("output", ""),
        "eval_id": eval_id,
    }
    if skipped_step is not None:
        result[SKIPPED_STEP_KEY] = skipped_step

    return result


def _create_evaluation(
    eval_template,
    inputs,
    user,
    eval_config,
    result,
    error_localizer_enabled,
    trace_eval,
    custom_eval_name,
    span_id,
    *,
    workspace=None,
    organization=None,
    on_created=None,
):
    """
    Create an evaluation object in the database to store the result of the evaluation.
    This result can be retrieved later for analysis.

    Persist the access-checked caller organization and workspace explicitly,
    without request-context fallback. Legacy callers retain their user organization.
    Missing or inconsistent workspace bindings retain only the standalone result,
    never replayable inline intent.
    """
    if organization is None:
        organization = user.organization
    inline_scope_bound = (
        organization is not None
        and workspace is not None
        and workspace.organization_id == organization.pk
    )
    # A returned verdict, including "Failed", means execution completed.
    status = StatusChoices.COMPLETED

    # The request's organization and workspace, as the async path stores: the
    # span check, result lookup and inline eval all use them.
    evaluation = Evaluation.objects.create(
        user=user,
        organization=organization,
        workspace=workspace,
        eval_template=eval_template,
        input_data=inputs,
        eval_config=eval_config,
        data=result.get("data"),
        reason=result.get("reason"),
        runtime=result.get("runtime"),
        model=result.get("model"),
        metrics=result.get("metrics"),
        metadata=result.get("metadata"),
        output_type=result.get("output"),
        value=result.get("value"),
        status=status,
        error_localizer_enabled=error_localizer_enabled,
        trace_data=(
            {"span_id": span_id, "custom_eval_name": custom_eval_name}
            if trace_eval and inline_scope_bound
            else None
        ),
    )
    if on_created is not None:
        on_created(evaluation)

    if error_localizer_enabled:
        try:
            error_localize = trigger_error_localization_for_standalone(evaluation)
            if error_localize is None:
                logger.warning(
                    "standalone_eval_error_localization_not_started",
                    evaluation_id=str(evaluation.id),
                )
            else:
                evaluation.error_localizer = error_localize
                evaluation.save()
        except Exception:
            logger.exception(
                "standalone_eval_error_localization_failed",
                evaluation_id=str(evaluation.id),
            )
            evaluation.error_localizer = None

    return evaluation


def _run_standalone_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    eval_config,
    error_localizer_enabled,
    trace_eval,
    custom_eval_name,
    span_id,
    *,
    organization=None,
    on_evaluation_created=None,
    on_charged=None,
):
    result = _run_eval(eval_template, inputs, model, user, workspace, eval_config)
    if on_charged is not None:
        # The run is logged as a success and its usage emitted; the
        # Idempotency-Key claim must not be freed after this point.
        on_charged()
    skipped_step = None
    eval_id = None
    try:
        evaluation = _create_evaluation(
            eval_template,
            inputs,
            user,
            eval_config,
            result,
            error_localizer_enabled,
            trace_eval,
            custom_eval_name,
            span_id,
            workspace=workspace,
            organization=organization,
            on_created=on_evaluation_created,
        )
    except Exception:
        logger.exception(
            "standalone_eval_save_failed",
            eval_template_id=str(eval_template.id),
            user_id=str(user.id),
        )
        skipped_step = SKIPPED_STEP_NOT_STORED
    else:
        eval_id = evaluation.id
        if error_localizer_enabled and evaluation.error_localizer is None:
            skipped_step = SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED
        try:
            trigger_inline_eval(evaluation)
        except Exception:
            logger.exception(
                "standalone_eval_inline_trigger_failed",
                evaluation_id=str(eval_id),
            )
            if skipped_step is None:
                skipped_step = SKIPPED_STEP_NOT_ATTACHED_TO_SPAN

    return _format_standalone_eval_result(
        eval_template, result, eval_id, skipped_step=skipped_step
    )


NOT_GRADED = "not_graded"
REFUSED_IN_BATCH_NOTE = (
    "This item was not charged and will be refused again as it is; the batch's "
    "other items were handled on their own."
)


def _refused_batch_entry(eval_template, refusal):
    """A batch item the agent evaluator refused as too large to grade.

    It has a graded entry's keys, with no output, no runtime and no stored
    evaluation, plus ``status`` (``not_graded``; a graded entry has no status)
    and the refusal's code under ``error_code``. Callers read each entry's
    status inside the 200.
    """
    return {
        "status": NOT_GRADED,
        "name": eval_template.name,
        "reason": f"{refusal} {REFUSED_IN_BATCH_NOTE}",
        "runtime": 0,
        "output": None,
        "output_type": eval_template.config.get("output", "score"),
        "eval_id": None,
        "error_code": INPUT_TOO_LARGE_NOT_SENT,
    }


def _run_batched_standalone_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    eval_config,
    error_localizer_enabled,
    trace_eval,
    custom_eval_name,
    span_id,
    *,
    organization=None,
    on_evaluation_created=None,
    on_charged=None,
):
    results: list[Any] = []
    if not inputs or not isinstance(list(inputs.values())[0], list):
        raise ValueError("Inputs must be a list")

    keys = list(inputs.keys())
    num_items = len(inputs[keys[0]])
    # Only passed when set, so callers without an Idempotency-Key see the
    # same call as before.
    hook = {
        name: callback
        for name, callback in (
            ("on_evaluation_created", on_evaluation_created),
            ("on_charged", on_charged),
        )
        if callback is not None
    }

    for i in range(num_items):
        try:
            input_item = {key: inputs[key][i] for key in keys}
            result = _run_standalone_eval(
                eval_template,
                input_item,
                model,
                user,
                workspace,
                eval_config,
                error_localizer_enabled,
                trace_eval,
                custom_eval_name,
                span_id,
                organization=organization,
                **hook,
            )
        except StandaloneEvaluationError as failure:
            refusal = input_too_large_refusal(failure)
            if refusal is None:
                # The batch stops here: earlier items were graded and charged,
                # this one was not charged, and later ones are not run.
                failure.completed_results = results
                failure.failed_index = i
                raise
            # Refused before any model call and not charged: the item is its own
            # entry and the batch goes on. A 400 would be resent by the SDK
            # client, grading and charging the earlier items again.
            results.append(_refused_batch_entry(eval_template, refusal))
            continue
        except Exception as failure:
            try:
                failure.completed_results = results  # type: ignore[attr-defined]
                failure.failed_index = i  # type: ignore[attr-defined]
            except (AttributeError, TypeError):
                pass
            raise
        results.append(result)

    return results


_PROTECT_HINT_TTL_SECONDS = 900


def _protect_payload_digest(payload):
    canonical_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical_json.encode()).hexdigest()


def _protect_hmac(key: bytes, *fields: str) -> str:
    mac = hmac.new(key, digestmod="sha256")
    for field in fields:
        encoded = field.encode()
        mac.update(len(encoded).to_bytes(8, "big"))
        mac.update(encoded)
    return mac.hexdigest()


def _mint_protect_usage_identity(
    principal, hint, eval_template, protect_inputs, config_overrides, protect_flash
):
    digest = _protect_payload_digest(
        {
            "template_id": str(eval_template.id),
            "template_updated_at": str(getattr(eval_template, "updated_at", None)),
            "template_config_digest": _protect_payload_digest(eval_template.config),
            "inputs": protect_inputs,
            "config_overrides": config_overrides,
            "protect_flash": protect_flash,
        }
    )
    key = hmac.digest(settings.SECRET_KEY.encode(), b"sdk-protect-usage-id:v1", "sha256")
    # Changed content is new work, even with the same hint: it gets its own id,
    # not a conflict. A retry never extends the first accepted request's window.
    fingerprint = _protect_hmac(key, "hint", *principal, hint, digest)
    cache_key = f"protect-hint:{fingerprint}"
    new_nonce = uuid.uuid4().hex
    try:
        cache.add(cache_key, new_nonce, timeout=_PROTECT_HINT_TTL_SECONDS)
        nonce = cache.get(cache_key)
    except Exception:
        logger.warning("protect_usage_hint_ignored", reason="hint_cache_unavailable")
        raise
    if not isinstance(nonce, str) or not nonce:
        logger.warning("protect_usage_hint_ignored", reason="hint_cache_unavailable")
        return None
    return _protect_hmac(key, "event", fingerprint, nonce)


def _run_protect(
    inputs,
    config,
    protect_flash,
    eval_id,
    user,
    sdk_uuid,
    workspace=None,
    *,
    usage_principal=None,
    check_hint=None,
):
    try:
        from evaluations.engine import EvalRequest, run_eval

        eval_template = EvalTemplate.no_workspace_objects.get(eval_id=eval_id)
        _refuse_paused_custom_code(eval_template)

        # Prepare inputs: fill missing required keys with the "input" text
        protect_inputs = dict(inputs) if inputs else {}
        template_required_keys = eval_template.config.get("required_keys") or []
        input_text = inputs.get("input", "")
        for rk in template_required_keys:
            if rk not in protect_inputs:
                protect_inputs[rk] = input_text
        protect_inputs["call_type"] = "protect_flash" if protect_flash else "protect"

        api_call_log_row = _log_and_deduct_cost_for_standalone_eval(
            user,
            eval_template,
            True,
            protect_inputs,
            model="protect_flash" if protect_flash else "protect",
            workspace=workspace,
        )

        config_overrides = config or {}
        usage_identity = sdk_uuid
        if check_hint and usage_principal:
            try:
                usage_identity = (
                    _mint_protect_usage_identity(
                        usage_principal,
                        check_hint,
                        eval_template,
                        protect_inputs,
                        config_overrides,
                        protect_flash,
                    )
                    or sdk_uuid
                )
            except Exception:
                logger.warning("protect_usage_hint_ignored", reason="hint_mint_failed")

        try:
            result = run_eval(
                EvalRequest(
                    eval_template=eval_template,
                    inputs=protect_inputs,
                    config_overrides=config_overrides,
                    model="protect_flash" if protect_flash else None,
                    # SDK v1 is also the gateway's runtime guardrail API.
                    # Preserve its verdict defaults, not evaluation errors.
                    protect_runtime=True,
                    organization_id=str(user.organization.id),
                    workspace_id=str(workspace.id) if workspace else None,
                )
            )
        except Exception as e:
            logger.exception(f"Protect Eval | Failed: user: {user.id}, error: {e}")

            if api_call_log_row is not None:
                api_call_log_row.status = APICallStatusChoices.ERROR.value
                config_dict = json.loads(api_call_log_row.config)
                config_dict.update(
                    {
                        "output": {"output": None, "reason": str(e)},
                    }
                )
                api_call_log_row.config = json.dumps(config_dict)
                api_call_log_row.save()

            raise StandaloneEvaluationError(e)  # noqa: B904

        formatted = {
            "name": eval_template.name,
            "reason": result.reason or "",
            "runtime": result.runtime or 0,
            # A missing verdict stays None: "" would read as a value, not
            # as "no verdict". Other falsy values keep the old "" shape.
            "output": None if result.value is None else (result.value or ""),
            "output_type": result.output_type or "",
            "eval_id": sdk_uuid,
        }

        if api_call_log_row is not None:
            config_dict = json.loads(api_call_log_row.config)
            config_dict.update(
                {
                    "input": result.data or {},
                    "output": {
                        "output": formatted["output"],
                        "reason": formatted["reason"],
                    },
                }
            )
            api_call_log_row.config = json.dumps(config_dict)
            api_call_log_row.status = APICallStatusChoices.SUCCESS.value
            api_call_log_row.save()

        # Emit usage event with actual cost after eval completion
        try:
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
                from ee.usage.utils.event_properties import token_usage_properties
            except ImportError:

                def token_usage_properties(token_usage):
                    return {}

            billing_config = None
            if BillingConfig is not None:
                billing_config = BillingConfig.get()

            if billing_config is not None:
                token_usage = (result.metadata or {}).get("token_usage", {})
                from agentic_eval.core_evals.fi_utils.token_count_helper import (
                    calculate_total_cost,
                )

                # Resolve model alias for pricing lookup
                if protect_flash:
                    protect_model = "protect_flash"
                else:
                    try:
                        from ee.protect.helper import ProtectHelper

                        protect_model = ProtectHelper.resolve_alias(
                            eval_template.name, is_flash=False
                        )
                    except ImportError:
                        protect_model = f"protect_{eval_template.name}"
                cost_info = calculate_total_cost(protect_model, token_usage)
                llm_cost = cost_info.get("total_cost", 0)
                per_run_fee = billing_config.get_eval_per_run_fee()
                actual_cost = llm_cost + per_run_fee
                credits = billing_config.calculate_ai_credits(actual_cost)

                if emit is not None and UsageEvent is not None:
                    # HTTP retries can share a usage identity without sharing an eval_id.
                    request_event_id = step_event_id(
                        {
                            "evaluated": usage_identity,
                            "run": usage_identity,
                            "evaluator": getattr(eval_template, "id", None),
                        }
                    )
                    usage_event = UsageEvent(
                        **({"event_id": request_event_id} if request_event_id else {}),
                        org_id=str(user.organization.id),
                        event_type=_get_api_call_type(
                            "protect_flash" if protect_flash else "protect"
                        ),
                        amount=credits,
                        properties={
                            "source": "standalone_v2",
                            "source_id": str(eval_template.id),
                            "raw_cost_usd": str(actual_cost),
                            **token_usage_properties(token_usage),
                        },
                    )
                    # A failure may follow acceptance. Reuse the event and its ID.
                    for _ in range(2):
                        try:
                            emit(usage_event)
                        except Exception:
                            continue
                        break
                    else:
                        logger.warning(
                            "protect_usage_emit_failed", reason="publish_failed"
                        )

        except Exception:
            pass

        logger.info(f"Protect Eval | Completed: user: {user.id}")
        return formatted
    except EvaluationDenied:
        raise
    except Exception as e:
        logger.exception(f"Protect Eval | Failed: user: {user.id}, error: {e}")
        raise e
