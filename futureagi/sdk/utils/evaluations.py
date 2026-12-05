import json
import uuid
from typing import Any

import structlog

from tfc.utils.evaluation_denials import EvaluationDenied, raise_if_rate_limited

logger = structlog.get_logger(__name__)
from agentic_eval.core_evals.fi_evals import *  # noqa: F403

from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from model_hub.tasks.user_evaluation import trigger_error_localization_for_standalone
from sdk.utils.helpers import (
    _emit_jev_usage,
    _get_api_call_type,
    _get_billing_event_type,
)
from tracer.utils.inline_evals import trigger_inline_eval
from tfc.constants.api_calls import APICallStatusChoices

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None


class StandaloneEvaluationError(Exception):
    """Custom exception for errors during standalone evaluation."""

    pass


def _run_organization(user, organization=None):
    """The organization a standalone eval runs and bills in.

    The request's organization (an API key's own) when the caller passes it,
    else the user's home organization.
    """
    return organization if organization is not None else user.organization


def _knowledge_base_ids(value):
    """The knowledge base ids in a ``knowledge_bases`` value: one id, a list of
    ids, or a mapping of id to on/off, as the evaluators accept them."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, dict):
        return [str(key) for key, enabled in value.items() if enabled]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if item]
    return []


def _requested_knowledge_bases(eval_config):
    """Every knowledge base id a request names outside ``kb_id`` and
    ``knowledge_base_id``: the ``knowledge_bases`` lists and the
    ``run_config`` overrides, at the top level and inside ``params``."""
    found = []
    config = eval_config if isinstance(eval_config, dict) else {}
    params = config.get("params")
    for scope in (config, params if isinstance(params, dict) else {}):
        found.extend(_knowledge_base_ids(scope.get("knowledge_bases")))
        run_config = scope.get("run_config")
        if isinstance(run_config, dict):
            single = run_config.get("knowledge_base_id")
            if single:
                found.append(str(single))
            found.extend(_knowledge_base_ids(run_config.get("knowledge_bases")))
    return found


def _resolve_knowledge_base_id(kb_id, organization, workspace):
    """``kb_id`` when it names a knowledge base this request may use.

    Raises ``StandaloneEvaluationError`` otherwise, before anything is billed
    or run.
    """
    from django.core.exceptions import ValidationError

    from model_hub.models.develop_dataset import KnowledgeBaseFile
    from model_hub.utils.workspace_scope import workspace_filter

    try:
        found = KnowledgeBaseFile.no_workspace_objects.filter(
            workspace_filter(workspace), id=kb_id, organization=organization
        ).exists()
    except (ValidationError, ValueError):
        found = False
    if not found:
        raise StandaloneEvaluationError("Knowledge base not found.")
    return kb_id


def _log_and_deduct_cost_for_standalone_eval(
    user,
    eval_template,
    is_futureagi_eval: bool,
    run_params,
    model=None,
    kb_id=None,
    workspace=None,
    organization=None,
):
    organization = _run_organization(user, organization)
    log_config = {
        "reference_id": str(user.id),
        "is_futureagi_eval": is_futureagi_eval,
        "mappings": run_params,
        "required_keys": list(run_params.keys()),
        "source": "standalone_v2",
        "error_localizer": False,
    }

    api_call_type = _get_api_call_type(model, template=eval_template)

    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        check_usage = None

    if check_usage is not None:
        usage_check = check_usage(str(organization.id), api_call_type)
        if not usage_check.allowed:
            from ee.usage.exceptions import UsageLimitExceeded

            raise UsageLimitExceeded(usage_check)

    if model:
        log_config.update({"model": str(model)})
    if kb_id:
        log_config.update({"kb_id": str(kb_id)})

    api_call_log_row = None
    if log_and_deduct_cost_for_api_request is not None:
        api_call_log_row = log_and_deduct_cost_for_api_request(
            organization=organization,
            api_call_type=api_call_type,
            source="standalone_v2",
            source_id=eval_template.id,
            config=log_config,
            workspace=workspace,
        )

        if not api_call_log_row:
            raise ValueError("API call not allowed : Error validating the api call.")

        raise_if_rate_limited(api_call_log_row)

        if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
            raise ValueError(f"API call not allowed: {api_call_log_row.status}")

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


def _run_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    eval_config=None,
    organization=None,
):
    logger.info(
        f"Standalone Eval | Start: user: {user.id}, template: {eval_template.name}"
    )
    from evaluations.constants import FUTUREAGI_EVAL_TYPES
    from evaluations.engine import EvalRequest, run_eval

    # The eval runs, bills and is checked in the request's organization, the
    # one its template was looked up in, not the user's home organization.
    organization = _run_organization(user, organization)

    eval_type_id = eval_template.config.get("eval_type_id")
    if not eval_type_id:
        raise ValueError(
            f"eval_type_id not found in EvalTemplate config for {eval_template.name}"
        )
    # The SDK wraps user eval_config in {"params": {...}} (see
    # ConfigureEvaluationsSerializer / normalize_eval_runtime_config), so look
    # in both the top level (legacy/internal callers) and inside ``params``
    # (SDK callers).
    _params = (eval_config or {}).get("params") or {}
    kb_candidates = [
        (eval_config or {}).get("kb_id"),
        (eval_config or {}).get("knowledge_base_id"),
        _params.get("kb_id") if isinstance(_params, dict) else None,
        _params.get("knowledge_base_id") if isinstance(_params, dict) else None,
    ]
    kb_id = next((candidate for candidate in kb_candidates if candidate), None)
    # Every knowledge base the request names must be one this request may
    # use; all of them reach the engine through the runtime config, including
    # the knowledge_bases lists and the run_config overrides.
    for candidate in [*kb_candidates, *_requested_knowledge_bases(eval_config)]:
        if candidate:
            _resolve_knowledge_base_id(candidate, organization, workspace)

    # Build the runtime_config that is forwarded to the engine. Downstream
    # consumers (``create_eval_instance``) look at top-level keys like
    # ``run_config`` for AgentEvaluator overrides, but the SDK wraps user
    # input in ``params``. Lift any non-schema keys from ``params`` to the
    # top level so multi-KB (``knowledge_bases``) and other runtime overrides
    # work over the SDK as well.
    if isinstance(_params, dict) and _params:
        _engine_runtime_config = {
            **(eval_config or {}),
            **{k: v for k, v in _params.items() if k not in ("params",)},
        }
    else:
        _engine_runtime_config = eval_config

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
        organization_id=organization.id if organization else None,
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
        organization=organization,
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
                organization_id=str(organization.id),
                workspace_id=str(workspace.id) if workspace else None,
            )
        )
    except Exception as e:
        from tfc.ee_gates import jev_error_message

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
        "metadata": result.metadata,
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
            token_usage_properties = lambda token_usage: {}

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

            api_call_type = _get_api_call_type(model)
            evaluator = getattr(result, "evaluator", None)
            if (
                emit is not None
                and UsageEvent is not None
                and not _emit_jev_usage(
                    evaluator,
                    org_id=str(organization.id),
                    run_id=(
                        str(api_call_log_row.log_id)
                        if api_call_log_row
                        else str(uuid.uuid4())
                    ),
                )
            ):
                emit(
                    UsageEvent(
                        org_id=str(organization.id),
                        event_type=_get_billing_event_type(
                            api_call_type,
                            model,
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


def _format_standalone_eval_result(eval_template, eval_result, eval_id):
    result = {
        "name": eval_result.get("name", eval_template.name),
        "reason": eval_result.get("reason", ""),
        "runtime": eval_result.get("runtime", 0),
        "output": eval_result.get("value", ""),
        "output_type": eval_result.get("output", ""),
        "eval_id": eval_id,
    }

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
    organization=None,
    *,
    workspace=None,
):
    """
    Create an evaluation object in the database to store the result of the evaluation.
    This result can be retrieved later for analysis.
    """
    from tfc.middleware.workspace_context import get_current_organization

    status = (
        StatusChoices.COMPLETED if not result.get("failure") else StatusChoices.FAILED
    )

    # The request's organization and workspace, as the async path stores: the
    # span check, result lookup and inline eval all use them.
    evaluation = Evaluation.objects.create(
        user=user,
        organization=_run_organization(
            user,
            organization if organization is not None else get_current_organization(),
        ),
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
            if trace_eval
            else None
        ),
    )

    if error_localizer_enabled:
        error_localize = trigger_error_localization_for_standalone(evaluation)
        evaluation.error_localizer = error_localize
        evaluation.save()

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
    organization=None,
):
    result = _run_eval(
        eval_template,
        inputs,
        model,
        user,
        workspace,
        eval_config,
        organization=organization,
    )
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
        organization=organization,
        workspace=workspace,
    )
    formatted_result = _format_standalone_eval_result(
        eval_template, result, evaluation.id
    )
    trigger_inline_eval(evaluation)

    return formatted_result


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
    organization=None,
):
    results: list[Any] = []
    if not inputs or not isinstance(list(inputs.values())[0], list):
        raise ValueError("Inputs must be a list")

    keys = list(inputs.keys())
    num_items = len(inputs[keys[0]])

    for i in range(num_items):
        input_item = {key: inputs[key][i] for key in keys}
        try:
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
            )
        except EvaluationDenied as denial:
            denial.completed_results = results
            denial.failed_index = i
            raise
        results.append(result)

    return results


def _run_protect(
    inputs,
    config,
    protect_flash,
    eval_id,
    user,
    sdk_uuid,
    workspace=None,
    organization=None,
):
    try:
        from evaluations.engine import EvalRequest, run_eval

        # Runs and bills in the request's organization, as the standalone eval does.
        organization = _run_organization(user, organization)
        eval_template = EvalTemplate.no_workspace_objects.get(eval_id=eval_id)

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
            organization=organization,
        )

        try:
            result = run_eval(
                EvalRequest(
                    eval_template=eval_template,
                    inputs=protect_inputs,
                    config_overrides=config or {},
                    model="protect_flash" if protect_flash else None,
                    # SDK v1 is also the gateway's runtime guardrail API.
                    # Preserve its verdict defaults, not evaluation errors.
                    protect_runtime=True,
                    organization_id=str(organization.id),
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
                token_usage_properties = lambda token_usage: {}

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
                    emit(
                        UsageEvent(
                            org_id=str(organization.id),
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
