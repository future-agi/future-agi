import copy

import httpx
import structlog

from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from evaluations.constants import FUTUREAGI_EVAL_TYPES
from evaluations.engine.billing import own_key_fee_event
from evaluations.usage_step import (
    activity_event_id,
    activity_step,
    scheduled_activity,
    usage_event_id_kwargs,
)
from model_hub.utils.custom_model_credentials import model_endpoint_proxy
from model_hub.utils.eval_usage_log_config import merge_under_server_fields
from model_hub.views.eval_runner import EvaluationRunner
from sdk.utils.helpers import (
    _emit_jev_usage,
    _get_api_call_type,
    _is_jev_evaluator,
    _reconcile_turing_api_call_type,
    _template_required_keys,
    _without_unconfigured_jev_label,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.temporal import temporal_activity
from tfc.utils.evaluation_denials import record_usage_limit_denial
from tfc.utils.ssrf_httpx import pinned_client, tls_verify
from tracer.models.external_eval_config import (
    ExternalEvalConfig,
    PlatformChoices,
    StatusChoices,
)
from tracer.utils.external_eval_destination import validate_langfuse_host

logger = structlog.get_logger(__name__)

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None


def _run_external_platform_evaluation(
    run_params, eval_model, eval_instance, external_eval_config, runner
):
    """
    This is a simplified version of _execute_evaluation from tracer/utils/eval.py
    It runs the evaluation and returns the result.
    """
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

    from evaluations.engine.runner import _resolve_effective_multi_choice

    effective_multi_choice = _resolve_effective_multi_choice(
        eval_instance,
        eval_model,
        runtime_config=getattr(external_eval_config, "config", None),
    )
    value = runner.format_output(
        result_data=response,
        eval_template=eval_model,
        multi_choice=effective_multi_choice,
    )
    response["value"] = value

    return response


def _is_code_check(eval_template) -> bool:
    """Whether the evaluator of ``eval_template`` runs code and asks no model.

    Read from what the template runs, never from its name: a judge can carry the
    name of a code check. A composite runs nothing itself, and is typed "code"
    also when only some of its children are.
    """
    if getattr(eval_template, "template_type", None) == "composite":
        return False
    from sdk.utils.helpers import template_runs_code

    return template_runs_code(eval_template)


def _log_and_deduct_cost_for_external_eval(
    config: ExternalEvalConfig,
    is_futureagi_eval: bool,
    emit_usage: bool = True,
    eval_template=None,
):
    # The row's settings come from the SDK caller. They are copied without the
    # run location keys (trace_id, project_id), which are written by the
    # server; the keys built here are written over them, so a setting with the
    # same name does not replace the value built here. Settings named like
    # keys the usage log reads (dataset_id for the eval dataset column,
    # reference_id for the row's reference, input_tokens for its token count
    # and cost, mappings for its audio check) are not recorded: this run
    # builds none of them. Every other setting is kept.
    log_config = merge_under_server_fields(
        {"is_futureagi_eval": is_futureagi_eval, "source": "tracer"},
        config.config,
        server_only_keys=("dataset_id", "reference_id", "input_tokens", "mappings"),
    )

    template_for_billing = (
        eval_template if eval_template is not None else config.eval_template
    )
    # The limit is checked, and the row logged, under the type the run is billed as.
    if _is_code_check(template_for_billing):
        api_call_type = APICallTypeChoices.CODE_EVALUATOR.value
    else:
        api_call_type = _get_api_call_type(
            config.model,
            template=template_for_billing,
            runtime_config=config.config,
            mappings=config.mapping,
        )

    # Pre-check: enforce free tier limits
    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        check_usage = None

    if check_usage is not None:
        usage_check = check_usage(str(config.organization.id), api_call_type)
        if not usage_check.allowed:
            record_usage_limit_denial(config.organization.id, usage_check)
            raise ValueError(usage_check.reason or "Usage limit exceeded")

    api_call_log_row = None
    if log_and_deduct_cost_for_api_request is not None:
        api_call_log_row = log_and_deduct_cost_for_api_request(
            organization=config.organization,
            api_call_type=api_call_type,
            source="tracer",
            source_id=config.id,
            config=log_config,
            workspace=config.workspace,
        )
        if not api_call_log_row:
            raise ValueError("API call not allowed : Error validating the api call.")

        if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
            raise ValueError("API call not allowed : ", api_call_log_row.status)

    # A Jev run is billed only after it succeeds, at the flat Jev fee.
    if emit_usage:
        _emit_external_eval_usage(config, eval_template=template_for_billing)

    return api_call_log_row


def _mark_refused(api_call_log_row, reason):
    """The row of a run the engine refused to build, marked as an error with
    the reason, as the other evaluation paths mark theirs."""
    if api_call_log_row is None:
        return
    import json

    try:
        log_config = json.loads(api_call_log_row.config or "{}")
    except (TypeError, ValueError):
        log_config = {}
    log_config["output"] = {"output": None, "reason": reason}
    api_call_log_row.config = json.dumps(log_config, default=str)
    api_call_log_row.status = APICallStatusChoices.ERROR.value
    api_call_log_row.save(update_fields=["config", "status"])


def _emit_external_eval_usage(
    config: ExternalEvalConfig,
    *,
    eval_template=None,
    api_call_type: str | None = None,
    evaluator=None,
):
    """Emit the usage event for a non-Jev external eval run."""
    log_config = config.config if config.config else {}
    template_for_keys = (
        eval_template if eval_template is not None else config.eval_template
    )
    resolved_api_call_type = api_call_type or _without_unconfigured_jev_label(
        _get_api_call_type(
            config.model,
            runtime_config=config.config,
            mappings=config.mapping,
            required_keys=_template_required_keys(template_for_keys, config.config),
        ),
        config.model,
        config.eval_template,
        config.config,
    )
    # A code check asks no model, so the model named beside it does not count.
    if _is_code_check(template_for_keys):
        resolved_api_call_type = APICallTypeChoices.CODE_EVALUATOR.value

    # Dual-write: emit usage event for new billing system
    try:
        try:
            from ee.usage.schemas.events import UsageEvent
        except ImportError:
            UsageEvent = None
        try:
            from ee.usage.services.emitter import emit
        except ImportError:
            emit = None
        try:
            from ee.usage.utils.event_properties import token_usage_properties
        except ImportError:

            def token_usage_properties(token_usage):
                return {}

        if emit is not None and UsageEvent is not None:
            emit(
                UsageEvent(
                    org_id=str(config.organization.id),
                    event_type=resolved_api_call_type,
                    **own_key_fee_event(
                        evaluator,
                        {
                            "source": "tracer",
                            "source_id": str(config.id),
                            "workspace_id": str(
                                getattr(config, "workspace_id", None) or ""
                            ),
                            **token_usage_properties(log_config.get("token_usage", {})),
                        },
                    ),
                    **usage_event_id_kwargs(
                        activity_event_id(
                            scheduled_activity(), "external_eval", config.id
                        )
                    ),
                )
            )
    except Exception:
        # Metering failure must not break the action
        logger.warning("external_eval_usage_event_failed", exc_info=True)


def _validate_external_platform_destination(config: ExternalEvalConfig) -> None:
    """Validate outbound destination host before any billing or evaluation work."""
    if config.platform == PlatformChoices.LANGFUSE:
        raw_creds = config.credentials if isinstance(config.credentials, dict) else {}
        validate_langfuse_host(
            raw_creds.get("langfuse_host"),
            allow_unresolvable=True,
        )


def _execute_composite_on_external_platform(config: ExternalEvalConfig):
    """Run a composite eval against an external platform config.

    Mirrors `_execute_evaluation_on_external_platform` but uses the
    shared composite helper instead of instantiating an EvaluationRunner
    per child. Persists the aggregate + per-child result on the config
    and emits the same downstream notification.
    """
    _validate_external_platform_destination(config)

    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import (
        execute_composite_children_sync,
        incomplete_composite_reason,
    )

    parent = config.eval_template
    child_links = list(
        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
        .select_related("child", "pinned_version")
        .order_by("order")
    )
    if not child_links:
        raise ValueError(
            f"Composite {parent.id} has no children — cannot run externally."
        )

    from evaluations.engine.instance import reject_unknown_jev_model
    from model_hub.utils.composite_execution import (
        prepare_composite_child,
        resolve_child_binding,
    )
    from model_hub.utils.jev_templates import binding_model

    # An unknown Jev model on any child fails before anything is logged,
    # billed or run. Carry the prepared copies into execution so each child
    # resolves its version at most once per composite run.
    prepared_children = {}
    for link in child_links:
        effective_child, resolved_version = prepare_composite_child(
            link, org=config.organization
        )
        prepared_children[str(link.child_id)] = (effective_child, resolved_version)
        runtime_config, model = resolve_child_binding(
            link,
            config.config or {},
            config.model,
            child_template=effective_child,
        )
        reject_unknown_jev_model(
            binding_model(effective_child, model=model, runtime_config=runtime_config)
        )
    # Each child bills itself through run_eval_func (a Jev child at the flat Jev
    # fee once it succeeds), so the composite adds no event of its own, as on
    # every other composite path.
    _log_and_deduct_cost_for_external_eval(
        config, is_futureagi_eval=False, emit_usage=False
    )

    outcome = execute_composite_children_sync(
        parent=parent,
        child_links=child_links,
        mapping=config.mapping or {},
        config=config.config or {},
        org=config.organization,
        workspace=config.workspace,
        model=config.model,
        source="external_composite",
        prepared_children=prepared_children,
        usage_step=activity_step(scheduled_activity(), "external_composite", config.id),
    )

    value = (
        outcome.aggregate_score
        if parent.aggregation_enabled
        else (outcome.summary or "")
    )
    reason = outcome.summary or ""

    config.eval_results = {
        "value": value,
        "reason": reason,
        "aggregate_pass": outcome.aggregate_pass,
        "composite": True,
        "children": [cr.model_dump() for cr in outcome.child_results],
    }
    config.save(update_fields=["eval_results", "updated_at"])

    incomplete = incomplete_composite_reason(parent, outcome)
    if incomplete is not None:
        # Fails the run: the score of the other children is never sent.
        raise ValueError(incomplete)
    _send_eval_result(config, value, reason)


def _execute_evaluation_on_external_platform(config: ExternalEvalConfig):
    logger.info(
        f"Executing evaluation for config: {config.id} on platform {config.platform}"
    )

    _validate_external_platform_destination(config)

    eval_template = config.eval_template

    # Composite templates don't have an eval_type_id — fan them out via
    # the shared helper and persist the aggregate result on the config.
    if eval_template.template_type == "composite":
        _execute_composite_on_external_platform(config)
        return

    from evaluations.engine import instance as eval_instance_module
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.services.eval_template_as_of import template_as_of_version

    resolved_version = None
    if build_from_version_enabled():
        resolved_version = eval_instance_module.resolve_version(
            eval_template, organization=config.organization
        )
        eval_template = template_as_of_version(eval_template, resolved_version)

    eval_type_id = (eval_template.config or {}).get("eval_type_id")

    if not eval_type_id:
        raise ValueError(
            f"eval_type_id not found in EvalTemplate config for {eval_template.name}"
        )

    futureagi_eval = True if eval_type_id in FUTUREAGI_EVAL_TYPES else False
    from evaluations.engine.instance import reject_unknown_jev_model
    from model_hub.utils.jev_templates import binding_model
    from tfc.ee_gates import is_jev_model

    model = binding_model(
        eval_template, model=config.model, runtime_config=config.config
    )
    # An unknown Jev model fails before anything is logged, billed or run.
    reject_unknown_jev_model(model)
    api_call_log_row = _log_and_deduct_cost_for_external_eval(
        config, futureagi_eval, emit_usage=False, eval_template=eval_template
    )

    runner = EvaluationRunner(
        eval_type_id,
        format_output=True,
        futureagi_eval=futureagi_eval,
        source="external",
        source_id=str(config.id),
        organization_id=config.organization.id,
        workspace_id=config.workspace.id if config.workspace else None,
    )
    runner._resolved_version = resolved_version
    runner.eval_template = eval_template
    from evaluations.engine.registry import get_eval_class

    eval_class = get_eval_class(eval_type_id)

    try:
        eval_instance = runner._create_eval_instance(
            # Each gets its own copy: the evaluator set-up writes its settings into
            # what it is handed, and none of that may reach the row.
            config=copy.deepcopy(config.config or {}),
            eval_class=eval_class,
            model=config.model,
            runtime_config=copy.deepcopy(config.config),
        )
    except Exception as exc:
        from tfc.ee_gates import jev_error_message

        # Nothing was built to say what would have run. A Jev rejection bills
        # nothing; otherwise a binding that names no Jev model is billed up
        # front, as it always was.
        if not is_jev_model(model) and jev_error_message(exc) is None:
            _emit_external_eval_usage(config, eval_template=eval_template)
        if getattr(exc, "code", None) == "DECISION_MODEL_CONFLICT":
            _mark_refused(api_call_log_row, jev_error_message(exc) or str(exc))
        raise
    # Billed by the evaluator that runs, not by a second copy of the engine's
    # model rule: a Jev run emits nothing until it succeeds, and a non-Jev run
    # reconciles APICallLog and UsageEvent to the evaluator's actual model once
    # execution finishes (falling back to the pre-run type if execution raises).
    jev = _is_jev_evaluator(eval_instance)

    run_model_used: str | None = None
    try:
        param_keys = []
        param_values = []

        if config.mapping is not None:
            for key, value in config.mapping.items():
                param_keys.append(key)
                param_values.append(value)

        run_params = runner.map_fields(required_field=param_keys, mapping=param_values)
        eval_result = _run_external_platform_evaluation(
            run_params=run_params,
            eval_model=eval_template,
            eval_instance=eval_instance,
            external_eval_config=config,
            runner=runner,
        )
        raw_model = eval_result.get("model")
        if isinstance(raw_model, str):
            run_model_used = raw_model
    finally:
        if not jev:
            logged_type = getattr(
                getattr(api_call_log_row, "api_call_type", None), "name", None
            )
            base_type = (
                _without_unconfigured_jev_label(
                    logged_type,
                    config.model,
                    config.eval_template,
                    config.config,
                )
                if isinstance(logged_type, str) and logged_type
                else _without_unconfigured_jev_label(
                    _get_api_call_type(
                        config.model or "",
                        runtime_config=config.config,
                        mappings=config.mapping,
                        required_keys=_template_required_keys(
                            eval_template, config.config
                        ),
                    ),
                    config.model,
                    config.eval_template,
                    config.config,
                )
            )
            reconciled_type = _reconcile_turing_api_call_type(
                base_type,
                model or config.model,
                evaluator=eval_instance,
                model_used=run_model_used,
                api_call_log_row=api_call_log_row,
            )
            _emit_external_eval_usage(
                config,
                eval_template=eval_template,
                api_call_type=reconciled_type,
                evaluator=eval_instance,
            )
    if jev:
        try:
            _emit_jev_usage(
                eval_instance,
                org_id=str(config.organization.id),
                run_id=activity_event_id(
                    scheduled_activity(), "external_eval", config.id
                )
                or (
                    str(api_call_log_row.log_id)
                    if api_call_log_row is not None
                    else str(config.id)
                ),
                workspace_id=getattr(config, "workspace_id", None),
            )
        except Exception:
            # Metering failure must not break the action, but a successful
            # run left unbilled is logged.
            logger.warning("jev_usage_emit_failed", exc_info=True)

    config.eval_results = eval_result
    config.save(update_fields=["eval_results", "updated_at"])

    value = eval_result.get("value")
    reason = eval_result.get("reason")

    _send_eval_result(config, value, reason)


@temporal_activity(
    max_retries=0,
    time_limit=3600,
    queue="tasks_s",
)
def run_external_eval_config(config_id):
    """
    Main entry point for running an external evaluation.
    This function is called by the Celery task.
    """
    try:
        config = ExternalEvalConfig.objects.get(id=config_id)
    except ExternalEvalConfig.DoesNotExist:
        logger.error(f"ExternalEvalConfig with id {config_id} not found.")
        return

    logger.info(f"Processing external eval config: {config.id}")
    try:
        _execute_evaluation_on_external_platform(config)

        config.status = StatusChoices.COMPLETED
        config.credentials = ExternalEvalConfig.scrub_credentials(config.credentials)
        config.save(update_fields=["status", "credentials", "updated_at"])
        logger.info(f"Successfully processed external eval config: {config.id}")

    except Exception as e:
        from tfc.ee_gates import jev_error_message

        logger.exception(f"Failed to process external eval config {config.id}: {e}")
        config.status = StatusChoices.FAILED
        config.error_message = jev_error_message(e) or str(e)
        config.credentials = ExternalEvalConfig.scrub_credentials(config.credentials)
        config.save(
            update_fields=["status", "error_message", "credentials", "updated_at"]
        )


def _send_eval_result(config: ExternalEvalConfig, value: str, reason: str):
    if config.platform == PlatformChoices.LANGFUSE:
        _send_langfuse_eval_result(config, value, reason)
    else:
        raise NotImplementedError(
            f"Platform '{config.platform}' is not supported for external evaluations."
        )


def _send_langfuse_eval_result(config: ExternalEvalConfig, value, reason: str):
    from langfuse import Langfuse  # lazy

    creds = config.get_decrypted_credentials() or {}
    processed_value = _process_results_langfuse(value)
    host = creds.get("langfuse_host")
    allow_private = validate_langfuse_host(host, allow_unresolvable=True)
    mounts: dict[str, httpx.HTTPTransport] | None = None
    proxy = model_endpoint_proxy(str(host))
    if proxy is not None:
        # The operator's proxy connects and looks the name up itself, so an
        # install that refuses private hosts must resolve the name here first.
        validate_langfuse_host(host, allow_unresolvable=allow_private)
        mounts = {str(host): httpx.HTTPTransport(verify=tls_verify(), proxy=proxy)}
    http_client = pinned_client(
        allow_private=allow_private,
        follow_redirects=False,
        mounts=mounts,
    )
    try:
        langfuse = Langfuse(
            secret_key=creds.get("langfuse_secret_key"),
            public_key=creds.get("langfuse_public_key"),
            host=host,
            httpx_client=http_client,
        )
    except BaseException:
        http_client.close()
        raise

    langfuse.create_score(
        trace_id=str(creds.get("trace_id")),
        observation_id=str(creds.get("span_id")),
        name=config.name,
        value=processed_value,
        comment=reason,
    )

    config.logs.append(
        {"type": "langfuse", "message": f"Langfuse Eval Result Sent: {value} {reason}"}
    )
    config.save(update_fields=["logs", "updated_at"])


def _process_results_langfuse(value):
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, dict):
        score = value.get("score")
        if isinstance(score, int | float) and not isinstance(score, bool):
            return float(score)
        choice = value.get("choice")
        if isinstance(choice, str) and choice.strip():
            return choice.strip()
        choices = value.get("choices")
        if isinstance(choices, list):
            joined = ", ".join(str(v).strip() for v in choices if v is not None).strip()
            if joined:
                return joined
        raise ValueError("Cannot convert eval result dict to a Langfuse score.")
    if isinstance(value, list):
        joined = ", ".join(str(v).strip() for v in value if v is not None).strip()
        if not joined:
            raise ValueError("Cannot send an empty list as a Langfuse score.")
        return joined
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned == "Passed":
            return 1
        if cleaned == "Failed":
            return 0
        if not cleaned or cleaned.upper() == "N/A":
            raise ValueError(f"Unscorable eval result for Langfuse: {value!r}")
        return cleaned
    if isinstance(value, int | float):
        return float(value)
    raise ValueError(f"Invalid value type: {type(value)}")
