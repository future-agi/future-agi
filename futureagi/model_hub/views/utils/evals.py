import copy
import json
import time
import traceback
import uuid
from decimal import Decimal

import structlog
from django.db import OperationalError, close_old_connections

from accounts.models.organization import Organization
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_evals.grounded.wrapper import AnswerSimilarity
from agentic_eval.core_evals.run_prompt.litellm_models import (
    MissingProviderKeyError,
    UnavailableModelError,
)
from evaluations.charge_boundary import on_paid_call_failure, run_evaluator
from evaluations.constants import FUTUREAGI_EVAL_TYPES
from evaluations.run_settings import run_settings, usage_record_settings
from evaluations.usage_step import (
    UsageStep,
    activity_workflow_run,
    error_localizer_step,
    step_event_id,
)
from model_hub.models.choices import ModelChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.services.ground_truth_service import GroundTruthService
from model_hub.services.model_route import ModelRouteUnavailable
from model_hub.utils.eval_input_validation import (
    EvalConfigError,
    validate_eval_configuration,
)
from model_hub.utils.eval_metadata import (
    EvaluationMetadataUnavailable,
    read_evaluation_column_types,
    read_evaluation_workspace,
)
from model_hub.utils.eval_usage_log_config import merge_under_server_fields
from model_hub.views.eval_runner import (
    EvaluationRunner,
    _extract_column_id_and_path,
    process_mapping,
)
from sdk.utils.helpers import (
    _emit_jev_usage_billed,
    _get_api_call_type,
    _get_billing_event_type,
)
from tfc.constants.api_calls import APICallStatusChoices
from tfc.middleware.workspace_context import get_current_organization
from tfc.temporal import temporal_activity
from tfc.utils.error_codes import get_specific_error_message
from tfc.utils.evaluation_denials import EvaluationDenied, raise_if_rate_limited

logger = structlog.get_logger(__name__)

# The key of an eval playground log's config naming the simulation call the
# run was checked against (``run_eval_func``'s ``playground_call_id``).
PLAYGROUND_CALL_ID_LOG_KEY = "playground_call_id"

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None


def _canonical_playground_output(
    value, response, template, api_call_log_row, *, ran_working_copy=False
):
    from model_hub.types import PlaygroundEvalResponse

    payload = PlaygroundEvalResponse(
        output=value,
        reason=response.get("reason"),
        model=response.get("model"),
        metadata=response.get("metadata"),
        output_type=template.config.get("output"),
        log_id=(str(api_call_log_row.log_id) if api_call_log_row is not None else None),
        ground_truth_examples=response.get("ground_truth_examples"),
        warnings=response.get("warnings") or None,
        ran_working_copy=bool(ran_working_copy),
    ).model_dump()
    if payload.get("warnings") is None:
        payload.pop("warnings", None)
    if payload.get("ground_truth_examples") is None:
        payload.pop("ground_truth_examples", None)
    return payload


def run_eval_func(
    config,
    mappings,
    template,
    org,
    model=ModelChoices.TURING_LARGE.value,
    *args,
    # The step this run evaluates, when the caller knows it (a composite's
    # child on a cell or an Observe entry): its usage events are keyed to it,
    # so a step a worker runs again is billed once.
    usage_step: UsageStep | None = None,
    **kwargs,
):
    use_working_copy = bool(kwargs.get("use_working_copy", False))
    if use_working_copy and kwargs.get("resolved_version") is not None:
        raise ValueError("Cannot specify resolved_version when use_working_copy=True.")

    from evaluations.engine import instance as eval_instance_module
    from evaluations.engine.version_switch import (
        build_from_version_enabled,
        resolve_version_for_tracking,
    )
    from model_hub.services.eval_template_as_of import (
        is_template_version_copy,
        template_as_of_version,
        validate_pinned_version_template,
    )

    build_from_version = build_from_version_enabled()
    tracked_version = None
    if not use_working_copy:
        passed_version = kwargs.get("resolved_version")
        if passed_version is not None and (
            not build_from_version or not getattr(passed_version, "deleted", False)
        ):
            if build_from_version:
                validate_pinned_version_template(
                    passed_version, getattr(template, "pk", None)
                )
            tracked_version = passed_version
        elif not is_template_version_copy(template):
            tracked_version = resolve_version_for_tracking(
                lambda: eval_instance_module.resolve_version(
                    template, organization=org
                ),
                path="views.utils.evals.run_eval_func",
                template_id=str(getattr(template, "id", "")),
            )
        if build_from_version and not is_template_version_copy(template):
            template = template_as_of_version(template, tracked_version)

    api_call_log_row = None
    try:
        # Agent-type evals need the ee/ AgentEvaluator. Gate via the
        # capability service: self-hosted runs them on any user-keyed model
        # (turing/protect model choice is licensed separately by the turing
        # gates), so only a capability denial — or genuinely absent ee code
        # before the service is configured — blocks here.
        if getattr(template, "eval_type", "") == "agent":
            try:
                from tfc.capabilities import service as capability_service

                if capability_service.is_configured():
                    decision = capability_service.check(
                        "agentic_eval",
                        org_id=str(org.id) if org is not None else None,
                    )
                    denied = not decision.allowed
                else:
                    from tfc.ee_loader import has_ee

                    denied = not has_ee("ee.evals")
            except Exception:
                # A permission check must fail closed. Do not fall back to
                # has_ee() (True on every build shipping ee/) — that would
                # silently allow. Deny and log with the stack trace.
                logger.exception("agentic_eval_capability_check_failed")
                denied = True
            if denied:
                raise ValueError(
                    "Agent evaluations are not available on OSS. "
                    "Use LLM-as-a-Judge or Code evaluations instead."
                )

        # call_type = config["mapping"].get("call_type",None) ## doubt
        call_type = config.get("call_type", None)
        workspace = kwargs.get("workspace", None)
        input_data_types = kwargs.get("input_data_types", {})
        error_localizer = kwargs.get("error_localizer", False)
        # Called with the credits this eval billed, once it billed them.
        on_billed = kwargs.get("on_billed")
        kb_id = kwargs.get("kb_id", None)
        # Auto-context payloads — forwarded untouched to the evaluator's
        # run() so `{{row.X}}` / `{{span.X}}` / `{{trace.X}}` /
        # `{{session.X}}` resolve at render time.
        row_context = kwargs.get("row_context")
        span_context = kwargs.get("span_context")
        trace_context = kwargs.get("trace_context")
        session_context = kwargs.get("session_context")
        call_context = kwargs.get("call_context")
        protect = False
        is_only_eval = True
        if call_type:
            if call_type == "protect":
                protect = True
                is_only_eval = False

        # Run the evaluation and get the result
        # The evaluator set-up writes its settings into the dict it is given.
        data_config = copy.deepcopy(config.get("config")) if config else {}
        if not isinstance(data_config, dict):
            data_config = {}
        eval_id = kwargs.get("eval_id", None) or template.config.get("eval_type_id")

        # Code evals: if the template is explicitly a code eval AND has code,
        # ensure eval_id is set to CustomCodeEval (guards against frontend saving
        # the wrong eval_type_id). Don't override for other eval types even if
        # they happen to have a stale "code" key in their config.
        if (
            template.config.get("code")
            and template.config.get("eval_type_id") == "CustomCodeEval"
            and eval_id != "CustomCodeEval"
        ):
            eval_id = "CustomCodeEval"

        # get eval class from eval_id (use provided eval_id if available, otherwise from template)
        from evaluations.engine.registry import get_eval_class

        eval_class = globals().get(eval_id)
        if not eval_class:
            try:
                eval_class = get_eval_class(eval_id)
            except Exception:
                pass
        futureagi_eval = True if eval_id in FUTUREAGI_EVAL_TYPES else False
        source = kwargs.get("source", "eval_playground")
        # The New experiment wizard's card Test previews the run, so it scores
        # and bills with the model the run uses, not as an editor pick.
        wizard_test = (
            isinstance(row_context, dict)
            and row_context.get("source") == "experiment_create"
        )
        # The evaluator type is resolved above; there is no dataset metric binding.
        runner = EvaluationRunner(
            user_eval_metric_id=None,
            standalone_eval_type_id=eval_id,
            is_only_eval=is_only_eval,
            format_output=True,
            futureagi_eval=futureagi_eval,
            source=source,
            source_id=str(template.id),
            protect=protect,
            organization_id=org.id,
            workspace_id=workspace.id if workspace else None,
            # A pinned composite child or jury seat runs its version.
            version_number=kwargs.get("version_number"),
        )
        # A composite link or jury seat that names its own model keeps it;
        # the pinned version's model does not replace it.
        runner.keep_selected_model = bool(kwargs.get("keep_selected_model"))
        # Ground-truth and feedback examples join the evaluator's message. A caller
        # that measured that message before sending passes ``with_examples=False``,
        # so what it measured is what is sent.
        with_examples = kwargs.get("with_examples", True)
        runner.examples_from_feedback = with_examples

        source_config = {
            "reference_id": str(template.id),
            "is_futureagi_eval": futureagi_eval,
        }
        source_config.update(usage_record_settings(config))
        if input_data_types:
            source_config.update({"input_data_types": input_data_types})
        source_config.update({"mappings": mappings, "source": "eval_playground"})
        # api_call_log_row = log_and_deduct_cost_for_api_request(organization=org,api_call_type=APICallTypeChoices.DATASET_EVALUATION.value, config=source_config, source='eval_playground',source_id=template.id, workspace=workspace)

        # if not api_call_log_row:
        #     raise ValueError("API call not allowed : Error validating the api call.")

        # if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
        #     return get_error_message("INSUFFICIENT_CREDITS") if api_call_log_row.status == 'insufficient_credits' else get_error_message("RATE_LIMIT_REACHED")

        # Only attach the resolved version to the runner when building from saved
        # versions is enabled; otherwise the legacy branch overlays its snapshot.
        runner._resolved_version = tracked_version if build_from_version else None
        runner.eval_template = template
        runner.honour_selected_model = not wizard_test
        # Only the playground request refuses a saved summary template it
        # cannot use. The wizard card Test previews the run, and runs fall
        # back to the concise summary.
        runner.strict_summary = bool(kwargs.get("strict_summary")) and not wizard_test
        if "mapping" in data_config:
            data_config.pop("mapping")

        eval_instance = runner._create_eval_instance(
            config=data_config,
            eval_class=eval_class,
            model=model,
            kb_id=kb_id,
            runtime_config=config,
        )

        # Attribute playground usage to the evaluator we actually constructed,
        # only when the request picked a model. With none picked, the check and
        # the log go by the template and the run's config, as the engine runs it.
        attribute_playground_model = (
            source == "eval_playground"
            and not wizard_test
            and bool(model)
            and eval_id in {"CustomPromptEvaluator", "AgentEvaluator"}
        )
        if attribute_playground_model:
            model = getattr(eval_instance, "model", None) or model

        if not mappings:
            # Inputs taken from the settings are run settings.
            for key, value in run_settings(config).items():
                # Exclude "mapping" to avoid a self-reference cycle: the view
                # passes `mappings` as a reference to `config["mapping"]`
                # when no top-level mapping is provided; copying that key
                # back into itself would create mappings["mapping"] == mappings.
                # The cycle then blows up json.dumps in the usage logger.
                if key not in [
                    "model",
                    "choices",
                    "multi_choice",
                    "params",
                    "config",
                    "mapping",
                ]:
                    mappings[key] = value
                    input_data_types[key] = "text"

        updated_mapping = mappings.copy()
        if mappings is not None:
            param_keys = []
            param_values = []
            for key, value in mappings.items():
                param_keys.append(key)
                if key == "call_type":
                    param_values.append(value)
                    continue
                if isinstance(value, str) and (
                    "https://" in value or "http://" in value
                ):
                    param_values.append(value)
                    updated_mapping[key] = param_values[-1]
                    continue
                if isinstance(value, list):
                    data_list = []
                    for item in value:
                        try:
                            data_list.append(item)
                        except Exception:
                            data_list.append(None)
                    param_values.append(data_list)
                else:
                    try:
                        param_values.append(value)
                    except Exception as e:
                        logger.error(f"e***** {e}")
                        param_values.append(None)

            updated_mapping = runner.map_fields(
                required_field=param_keys,
                mapping=param_values,
                eval_template=template,
                config=config.get("config") if kwargs.get("test", False) else {},
                bypass=kwargs.get("test", False),
            )

        source_config = {
            "reference_id": str(template.id),
            "is_futureagi_eval": futureagi_eval,
            "mappings": mappings,
            "required_keys": list(mappings.keys()),
            "source": source,
            "error_localizer": error_localizer,
        }
        if kb_id:
            source_config.update({"kb_id": str(kb_id)})
        if model:
            source_config.update({"model": str(model)})
        # Keep caller config precedence outside the repaired playground path,
        # but never let caller settings overwrite server-owned reference,
        # location, or token-count fields on the usage record.
        caller_usage_config = (
            usage_record_settings(config) if isinstance(config, dict) else config
        )
        if not attribute_playground_model and isinstance(caller_usage_config, dict):
            caller_model = caller_usage_config.get("model")
            if caller_model:
                source_config["model"] = caller_model
        if input_data_types:
            source_config.update({"input_data_types": input_data_types})
        # The caller's keys are copied first, without the run location keys
        # (trace_id, project_id), which are written by the server on
        # trace-attached runs that do not go through run_eval_func. The keys
        # built above are written over them, so a caller key with the same
        # name (source, reference_id, model, ...) does not replace the value
        # built here. A caller's dataset_id (the eval dataset column) and
        # input_tokens (the row's token count and cost) are not recorded:
        # this function builds neither. Every other caller key is kept. The
        # version stamp below is also written after the caller's keys. The
        # caller's dict is not modified.
        source_config = merge_under_server_fields(
            source_config,
            caller_usage_config,
            server_only_keys=("dataset_id", "input_tokens"),
        )
        # The simulation call the eval playground checked this run against,
        # so a later run from this log (feedback recalculate) is checked
        # against the same call. Set after the caller's config, which can
        # never replace it; a run that names no call carries none.
        source_config.pop(PLAYGROUND_CALL_ID_LOG_KEY, None)
        playground_call_id = kwargs.get("playground_call_id")
        if playground_call_id:
            source_config[PLAYGROUND_CALL_ID_LOG_KEY] = str(playground_call_id)

        if use_working_copy:
            source_config["working_copy"] = True
            source_config["version_id"] = None
            source_config["version_number"] = None
        elif tracked_version:
            source_config["version_id"] = str(tracked_version.id)
            source_config["version_number"] = tracked_version.version_number

        try:
            from ee.usage.schemas.event_types import BillingEventType
        except ImportError:
            BillingEventType = None

        _is_code_eval = getattr(template, "eval_type", "") == "code"
        api_call_type = (
            BillingEventType.CODE_EVALUATOR.value
            if _is_code_eval and BillingEventType is not None
            else (
                _get_api_call_type(model)
                if attribute_playground_model
                else _get_api_call_type(model, template=template, runtime_config=config)
            )
        )

        # Pre-check: enforce free tier limits before running eval
        try:
            from ee.usage.exceptions import UsageLimitExceeded
        except ImportError:
            UsageLimitExceeded = None
        try:
            from ee.usage.services.metering import check_usage
        except ImportError:
            check_usage = None

        if check_usage is not None:
            usage_check = check_usage(str(org.id), api_call_type)
            if not usage_check.allowed:
                if UsageLimitExceeded is not None:
                    raise UsageLimitExceeded(usage_check)
                else:
                    raise ValueError(str(usage_check))

        if log_and_deduct_cost_for_api_request is not None:
            api_call_log_row = log_and_deduct_cost_for_api_request(
                organization=org,
                api_call_type=api_call_type,
                config=source_config,
                source=source,
                source_id=template.id,
                workspace=workspace,
            )

            if not api_call_log_row:
                raise ValueError(
                    "API call not allowed : Error validating the api call."
                )

            raise_if_rate_limited(api_call_log_row)

            if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
                raise ValueError("API call not allowed : ", api_call_log_row.status)
        else:
            api_call_log_row = None

        start_time = time.time()
        # Layer in auto-context kwargs alongside the mapped variables. Any
        # unset context is simply absent from the kwargs dict and the
        # evaluator will substitute "(... data not provided)" placeholders
        # for references it can't resolve.
        _run_kwargs = dict(updated_mapping)
        if row_context is not None:
            _run_kwargs["row_context"] = row_context
        if span_context is not None:
            _run_kwargs["span_context"] = span_context
        if trace_context is not None:
            _run_kwargs["trace_context"] = trace_context
        if session_context is not None:
            _run_kwargs["session_context"] = session_context
        if call_context is not None:
            _run_kwargs["call_context"] = call_context

        # For code evals, inject static user-defined params as kwargs so
        # the user's evaluate() function can receive them via **kwargs.
        if _is_code_eval:
            code_eval_params = config.get("params", {})
            if isinstance(code_eval_params, dict):
                _run_kwargs.update(code_eval_params)

        if with_examples:
            GroundTruthService.inject_context(
                _run_kwargs,
                template,
                organization_id=org.id if org else None,
                workspace_id=workspace.id if workspace else None,
            )

        from model_hub.utils.eval_input_validation import validate_eval_inputs
        from tracer.services.eval_tasks.costs import (
            billable_eval_cost,
            composite_evaluator_cost,
            ledger_fallback_id,
            record_eval_cost,
        )
        from tracer.services.eval_tasks.entries import engine_cost_owner

        step_id = step_event_id(usage_step)
        cost_event_id = (
            step_id or ledger_fallback_id(usage_step) or str(uuid.uuid4())
        )

        def record_unknown():
            if engine_cost_owner() is not None:
                record_eval_cost(None, billable_run_id=cost_event_id)

        with on_paid_call_failure(record_unknown):
            if _is_code_eval:
                from evaluations.engine.preprocessing import preprocess_inputs

                # Some preprocessors dispatch a model before input validation.
                _run_kwargs = preprocess_inputs(template.name, _run_kwargs)
            partial_input_warning, _run_kwargs = validate_eval_inputs(template, _run_kwargs)
            validate_eval_configuration(eval_id, eval_instance)
            eval_result = run_evaluator(eval_instance, _run_kwargs)

        # The child returned: preserve its measured cost before any later
        # formatting/logging error, even if EE did not create a usage log.
        resolved_eval_cost = composite_evaluator_cost(
            eval_instance,
            model or getattr(template, "model", None) or ModelChoices.TURING_LARGE.value,
        )
        if resolved_eval_cost is None and isinstance(eval_instance, AnswerSimilarity):
            # The concrete comparator is local; no provider cost is incurred.
            resolved_eval_cost = {"total_cost": 0}
        billable_cost = billable_eval_cost(resolved_eval_cost, eval_instance)
        if engine_cost_owner() is not None:
            record_eval_cost(billable_cost, billable_run_id=cost_event_id)
        end_time = time.time()

        # Settle billing right after the ledger write, before formatting and
        # the log write, so a failure there cannot skip the usage event.
        # The emit only ever ran with a usage log row, so keep that guard.
        if api_call_log_row is not None:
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
                eval_cost = getattr(eval_instance, "cost", None) or {}
                llm_cost = eval_cost.get("total_cost", 0)
                per_run_fee = billing_config.get_eval_per_run_fee() if billing_config else None
                # A missing provider price leaves the ledger total unknown, but
                # billing can still charge the completed run's known fee.
                actual_cost = billable_cost.get("total_cost") if billable_cost else per_run_fee
                _token_usage = getattr(eval_instance, "token_usage", {})

                # Fallback cost for comparison logging and composite eval billing.
                # Composite children can return token usage with a zero `cost`;
                # in that case, charge model token pricing plus the per-run fee.
                _fallback_cost = 0
                _pricing_source = ""
                try:
                    from agentic_eval.core_evals.fi_utils.token_count_helper import (
                        calculate_total_cost,
                    )

                    pricing_model = (
                        model
                        or getattr(template, "model", None)
                        or ModelChoices.TURING_LARGE.value
                    )
                    _fallback = calculate_total_cost(pricing_model, _token_usage)
                    _fallback_cost = _fallback.get("total_cost", 0)
                    _pricing_source = _fallback.get("pricing_source", "")
                except Exception:
                    pass

                is_composite_source = source in {
                    "composite_eval",
                    "composite_eval_adhoc",
                    "composite_eval_dataset",
                    "tracer_composite",
                }
                cost_properties = {}
                resolved_llm_cost = (resolved_eval_cost or {}).get("total_cost")
                if is_composite_source and not llm_cost and resolved_llm_cost:
                    cost_properties = {
                        "llm_cost_usd": str(resolved_llm_cost),
                        "reported_llm_cost_usd": str(llm_cost),
                        "llm_cost_source": "token_pricing",
                        "pricing_source": _pricing_source,
                    }

                logger.info(
                    "eval_cost_breakdown",
                    template=template.name,
                    model=model,
                    llm_cost=cost_properties.get("llm_cost_usd", llm_cost),
                    per_run_fee=per_run_fee,
                    actual_cost=actual_cost,
                    fallback_calculated_cost=_fallback_cost,
                    llm_cost_source=cost_properties.get("llm_cost_source"),
                    token_usage=getattr(eval_instance, "token_usage", {}),
                )

                credits = (
                    billing_config.calculate_ai_credits(actual_cost)
                    if billing_config and actual_cost is not None
                    else 0
                )

                if (
                    actual_cost is not None
                    and emit is not None
                    and UsageEvent is not None
                    and BillingEventType is not None
                    and not _emit_jev_usage(
                        eval_instance,
                        org_id=str(org.id),
                        run_id=step_id or str(api_call_log_row.log_id),
                    )
                ):
                    emit(
                        UsageEvent(
                            event_id=cost_event_id,
                            org_id=str(org.id),
                            event_type=_get_billing_event_type(
                                api_call_type, model, evaluator=eval_instance
                            ),
                            amount=credits,
                            properties={
                                "source": source,
                                "source_id": str(template.id),
                                "raw_cost_usd": str(actual_cost),
                                **({"model": model} if attribute_playground_model else {}),
                                **cost_properties,
                                **token_usage_properties(_token_usage),
                            },
                        )
                    )
            except Exception:
                pass  # Metering failure must not break the action

        response = {
            "data": eval_result.eval_results[0].get("data"),
            "failure": eval_result.eval_results[0].get("failure"),
            "reason": eval_result.eval_results[0].get("reason"),
            "runtime": eval_result.eval_results[0].get("runtime"),
            "model": eval_result.eval_results[0].get("model"),
            "metrics": eval_result.eval_results[0].get("metrics"),
            "metadata": eval_result.eval_results[0].get("metadata"),
            "start_time": start_time,
            "end_time": end_time,
            "duration": end_time - start_time,
            "output": (
                template.config.get("output", "score")
                if not kwargs.get("test", False)
                else config.get("output", "choices")
            ),
        }
        if partial_input_warning:
            response["warnings"] = [partial_input_warning]

        response["ground_truth_examples"] = GroundTruthService.resolve_preview_examples(
            eval_template=template,
            eval_inputs=_run_kwargs,
            organization_id=org.id if org else None,
            workspace_id=workspace.id if workspace else None,
        )

        metadata = response.get("metadata")
        # Format the result based on output type

        value = runner.format_output(result_data=response, eval_template=template)
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception as e:
                logger.exception(f"Error in parsing metadata: {str(e)}")
                metadata = {}

        if api_call_log_row is None:
            return _canonical_playground_output(
                value, response, template, None, ran_working_copy=use_working_copy
            )
        config_dict = json.loads(api_call_log_row.config)
        output_payload = {"output": value, "reason": response["reason"]}
        # Mirror the dataset path: propagate partial-input warnings into
        # the API call log so the eval usage view (which reads APICallLog)
        # can surface them alongside the eval's output.
        if response.get("warnings"):
            output_payload["warnings"] = response["warnings"]
        config_dict.update(
            {
                "output": output_payload,
                "input": response["data"],
            }
        )
        api_call_log_row.input_token_count = (
            metadata.get("usage", {}).get("prompt_tokens") or 0 if metadata else 0
        )
        # default=str so trace/span values mapped into inputs (Decimal from
        # clickhouse-driver, datetime, UUID) don't blow up the usage logger.
        api_call_log_row.config = json.dumps(config_dict, default=str)
        api_call_log_row.status = APICallStatusChoices.SUCCESS.value
        api_call_log_row.save()

        output = _canonical_playground_output(
            value,
            response,
            template,
            api_call_log_row,
            ran_working_copy=use_working_copy,
        )

        if error_localizer:
            from model_hub.tasks.user_evaluation import (
                trigger_error_localization_for_playground,
            )

            logger.info(
                "error_localizer_dispatch",
                log_id=api_call_log_row.log_id,
                value=value,
                params=param_values,
                reason=response.get("reason"),
            )
            trigger_error_localization_for_playground(
                eval_template=template,
                log=api_call_log_row,
                value=value,
                mapping=mappings,
                eval_explanation=response.get("reason"),
                eval_config=config,
                # Keyed to this run's step, so a retry that makes the task
                # again is billed for its localization once.
                usage_event_id=step_event_id(
                    error_localizer_step(usage_step, "playground")
                ),
            )

        return output

    except EvaluationDenied:
        # The ledger already records RATE_LIMITED with no charge.
        raise
    except Exception as e:
        try:
            if api_call_log_row:
                from tfc.ee_gates import jev_error_message

                api_call_log_row.status = APICallStatusChoices.ERROR.value
                current_config = json.loads(api_call_log_row.config)
                current_config.update(
                    {
                        "output": {
                            "output": None,
                            "reason": jev_error_message(e) or str(e),
                        },
                        "mappings": mappings,
                        "required_keys": list(mappings.keys()),
                    }
                )
                api_call_log_row.config = json.dumps(current_config, default=str)
                api_call_log_row.save()
        except Exception as exc:
            logger.exception(f"Error updating api call log row status: {str(exc)}")
            pass

        if isinstance(e, UnavailableModelError):
            # A saved model retired from the catalog is the user's to replace,
            # not a fault; name it, since nothing else in the log does.
            logger.warning(
                "evaluation_configuration_invalid",
                error_type=type(e).__name__,
                model=e.model_name,
            )
        elif isinstance(
            e, (EvalConfigError, MissingProviderKeyError, ModelRouteUnavailable)
        ):
            # No stored key and no managed route for the model is the same
            # missing key as MissingProviderKeyError: the user's to add.
            logger.warning(
                "evaluation_configuration_invalid", error_type=type(e).__name__
            )
        else:
            logger.exception(f"Error running evaluation: {str(e)}")
        raise e


def process_eval_for_single_row(
    runner,
    user,
    row,
    mappings,
    data_config,
    run_prompt_column,
    eval_class,
    eval_template,
    futureagi_eval,
    source,
    dataset_id,
    model=ModelChoices.TURING_LARGE.value,
    runtime_config=None,
):
    try:
        close_old_connections()
        eval_template = runner._prepare_template(eval_template)
        runner.eval_template = eval_template
        eval_instance = runner._create_eval_instance(
            config=data_config,
            eval_class=eval_class,
            model=model,
            runtime_config=runtime_config,
        )

        # Extract base column IDs from mappings (handle JSON paths like uuid.field)
        mapping_uids = []
        for value in mappings.values():
            if isinstance(value, uuid.UUID):
                mapping_uids.append(value)
            elif isinstance(value, str) and value:
                base_col_id, _ = _extract_column_id_and_path(value)
                if base_col_id:
                    mapping_uids.append(base_col_id)

        col_map = read_evaluation_column_types(mapping_uids)
        # process_mapping reads the row's dataset and workspace. Load them
        # inside the retry boundary first so those checks use the cache.
        read_evaluation_workspace(row)
        required_field, mapping = process_mapping(
            mappings, row, run_prompt_column=run_prompt_column, runner=runner
        )

        api_call_config = {
            "preview": True,
            "dataset_id": str(dataset_id),
            "row_id": str(row.id),
            "required_keys": required_field,
        }
        if isinstance(runtime_config, dict) and runtime_config.get("params"):
            api_call_config["params"] = runtime_config.get("params")

        api_call_log_row = runner._handle_api_call(
            row,
            mappings,
            config=api_call_config,
            eval_template=eval_template,
            org=get_current_organization() or user.organization,
            preview=True,
            req_map={"required_field": required_field, "mapping": mapping},
        )

        eval_inputs = runner.map_fields(
            required_field,
            mapping,
            eval_template,
            config=(
                runtime_config if isinstance(runtime_config, dict) else data_config
            ),
        )
        if (
            getattr(eval_template, "eval_type", "") == "code"
            and isinstance(runtime_config, dict)
            and isinstance(runtime_config.get("params"), dict)
        ):
            eval_inputs.update(runtime_config["params"])

        eval_result = eval_instance.run(**eval_inputs)

        response = {
            "data": eval_result.eval_results[0].get("data"),
            "failure": eval_result.eval_results[0].get("failure"),
            "reason": eval_result.eval_results[0].get("reason"),
            "runtime": eval_result.eval_results[0].get("runtime"),
            "model": eval_result.eval_results[0].get("model"),
            "metrics": eval_result.eval_results[0].get("metrics"),
            "metadata": eval_result.eval_results[0].get("metadata"),
            "output": eval_template.config.get("output"),
        }

        # Format the result based on output type

        value = runner.format_output(response)

        config_dict = json.loads(api_call_log_row.config)

        if (
            eval_template
            and eval_template.config.get("eval_type_id") == "DeterministicEvaluator"
        ):
            metadata_json = eval_result.eval_results[0].get("metadata", "{}")
            json.loads(metadata_json)
            config_dict.update(
                {"output": {"output": value, "reason": response["reason"]}}
            )

        else:
            config_dict.update(
                {"output": {"output": value, "reason": response["reason"]}}
            )

        input_types = {}
        for key, mapping_value in mappings.items():
            # Extract base column ID to look up data type
            if isinstance(mapping_value, uuid.UUID):
                base_col_id = str(mapping_value)
            elif isinstance(mapping_value, str) and mapping_value:
                base_col_id, _ = _extract_column_id_and_path(mapping_value)
            else:
                base_col_id = None
            data_type = col_map.get(str(base_col_id)) if base_col_id else None
            input_types[key] = data_type if data_type in ["image", "audio"] else "text"
        config_dict.update({"input_data_types": input_types})
        api_call_log_row.config = json.dumps(config_dict, default=str)
        api_call_log_row.status = APICallStatusChoices.SUCCESS.value
        api_call_log_row.save()

        output = {}
        for index, key in enumerate(required_field):
            output[key] = mapping[index]
        output["output"] = value
        output["reason"] = response.get("reason")
        # output["model"] = response.get("model")
        output["metadata"] = response.get("metadata")
        output["output_type"] = eval_template.config.get("output")
        output["runtime"] = response.get("runtime")

        output["ground_truth_examples"] = GroundTruthService.resolve_preview_examples(
            eval_template=eval_template,
            eval_inputs=eval_inputs,
            organization_id=runner.organization_id,
            workspace_id=runner.workspace_id,
        )

        # if source == DatasetSourceChoices.SDK.value:
        #     response["output_type"] = eval_template.config.get("output")
        #     response["eval_output"] = value
        #     return response
        # else:
        return output
    except EvaluationMetadataUnavailable as error:
        logger.warning("evaluation_metadata_unavailable", error_code=error.code)
        return {
            "reason": str(error),
            "output_type": "reason",
            "error_code": error.code,
        }
    except Exception as e:
        try:
            api_call_log_row.status = APICallStatusChoices.ERROR.value
            current_config = json.loads(api_call_log_row.config)
            current_config.update({"output": {"output": None, "reason": str(e)}})
            api_call_log_row.config = json.dumps(current_config, default=str)
            api_call_log_row.save()
        except Exception:
            pass
        traceback.print_exc()
        response = {"reason": get_specific_error_message(e), "output_type": "reason"}
        return response
    finally:
        close_old_connections()


def _eval_func_task_step(log_id, template_id, model) -> UsageStep | None:
    """The step a run_eval_func_task runs, as its usage events are keyed: the
    log it evaluates for, the task's workflow run, and the template with its
    model. A retry of the task is billed once, a new task again. None without
    a log id or outside an activity: the run then gets fresh event ids."""
    if not log_id:
        return None
    run = activity_workflow_run()
    if run is None:
        return None
    return {
        "evaluated": ("eval_func_task", str(log_id)),
        "run": run,
        "evaluator": (str(template_id), model),
    }


def _logged_playground_call_id(log_id, org) -> str | None:
    """The simulation call an eval playground log names, if any.

    ``log_id`` is the log a feedback recalculate runs again; it is read in
    ``org`` only. ``None`` when there is no such log, it names no call, or
    the usage log is not available in this build.

    A failed lookup is raised, not read as ``None``: the recalculate then
    stops before it runs or writes a log (``run_eval_func_task``), rather
    than writing one that names no call, whose feedback would never be
    checked against the call.
    """
    if not log_id or org is None:
        return None
    try:
        from ee.usage.models.usage import APICallLog
    except ImportError:
        return None
    from model_hub.utils.api_log_config import parse_api_log_config

    # Scoped by organization only, like the task's other reads: a worker has
    # no workspace context, and the log's workspace is not asked.
    raw = (
        APICallLog.no_workspace_objects.filter(log_id=log_id, organization=org)
        .values_list("config", flat=True)
        .first()
    )
    call_id = parse_api_log_config(raw).get(PLAYGROUND_CALL_ID_LOG_KEY)
    return str(call_id) if call_id else None


@temporal_activity(time_limit=3600, queue="tasks_s")
def run_eval_func_task(
    mappings,
    template_id,
    org_id,
    model=ModelChoices.TURING_LARGE.value,
    kb_id=None,
    log_id=None,
    workspace_id=None,
    input_data_types=None,
):
    # The signature is unchanged on purpose: a run queued by one release can
    # be taken by a worker on another, so no argument is added here. The call
    # a logged run was checked against is read from that log instead
    # (``_logged_playground_call_id``).
    log_lookup_failed = False
    try:
        try:
            template = EvalTemplate.no_workspace_objects.get(id=template_id)
        except EvalTemplate.DoesNotExist:
            logger.exception(f"Evaluation template not found for {template_id}")
            return

        try:
            org = Organization.objects.get(id=org_id)
        except Organization.DoesNotExist:
            logger.exception(f"Organization not found for {org_id}")
            return

        # Re-hydrate workspace from ID (callers pass a string ID for Temporal serialization)
        workspace = None
        if workspace_id:
            from accounts.models.workspace import Workspace

            workspace = Workspace.objects.filter(id=workspace_id).first()

        # The call the logged run was checked against, so the new log names
        # it too and feedback on it is checked the same way. Read before the
        # run: a failed lookup stops the recalculate here, before any log is
        # written. A database error (``OperationalError``) is raised again
        # past the handler below, so the activity is retried; any other
        # failure of the lookup is handled below like any other failure of
        # the run.
        try:
            playground_call_id = _logged_playground_call_id(log_id, org)
        except OperationalError:
            log_lookup_failed = True
            raise
        run_eval_func(
            {},
            mappings,
            template,
            org,
            model=model,
            kb_id=kb_id,
            workspace=workspace,
            input_data_types=input_data_types,
            usage_step=_eval_func_task_step(log_id, template_id, model),
            playground_call_id=playground_call_id,
        )

        logger.info(f"Evaluation for feedback completed for {log_id}")
    except EvaluationDenied as denial:
        logger.warning("feedback_evaluation_denied", code=denial.code)
        return {"status": "denied", "denial": denial.as_dict(), "output": None}
    except Exception as e:
        if log_lookup_failed:
            raise
        logger.exception(f"Error running evaluation for feedback: {str(e)}")


EVALUATION_FAILED_REASON = "Evaluation could not be completed. Please retry."
