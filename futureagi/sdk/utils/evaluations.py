import hashlib
import json
import time
import uuid
from typing import Any

import structlog

from agentic_eval.core.llm.protect_deadline import ProtectDeadline
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.exceptions import (
    UpstreamUnavailableError,
    UpstreamWithoutModelError,
)
from agentic_eval.core_evals.fi_utils.token_count_helper import (
    cost_is_unknown,
)
from evaluations.engine.billing import (
    OWN_KEY_EVENT_PROPERTIES,
    eval_llm_cost,
    paid_with_own_key,
)
from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    input_too_large_refusal,
)
from evaluations.usage_step import UsageStep, step_event_id, usage_event_id_kwargs
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from model_hub.tasks.user_evaluation import trigger_error_localization_for_standalone
from model_hub.utils.eval_template_visibility import visible_eval_template_q
from sdk.utils.helpers import (
    _configured_api_call_type,
    _detect_routable_modalities,
    _emit_jev_usage,
    _get_api_call_type,
    _get_billing_event_type,
    _is_deterministic_code_eval,
    _reconcile_turing_api_call_type,
    _without_unconfigured_jev_label,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.utils.evaluation_denials import (
    EvaluationDenied,
    raise_if_rate_limited,
    record_usage_limit_denial,
)
from tfc.utils.safe_traceback import sanitized_exception_traceback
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


class StandaloneEvalRequestError(ValueError):
    """A failure outside the engine run that maps to a typed HTTP error.

    Carries only a status, a code and a fixed generic message; never provider
    or internal error text. Subclasses ValueError so callers that already
    treat the old ValueError as a generic failure (the v1 protect path) behave
    as before.
    """

    def __init__(self, status_code, code, message):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


SYNC_EVAL_TIMEOUT_CODE = "eval_sync_timeout"
SYNC_EVAL_TIMEOUT_MESSAGE = (
    "Synchronous batch stopped at the time limit before every item ran. "
    "Finished items are in completed_results; resend only the items from "
    "failed_index onward, or use is_async=true."
)
COMPOSITE_ALL_CHILDREN_FAILED = "Every child evaluation of this composite failed."


def evaluation_status_for_result(result: dict) -> tuple[StatusChoices, str | None]:
    """The stored status and error message of a returned eval result.

    `failure` is the verdict (e.g. a Fail choice); only `execution_error`
    (a composite whose children all failed) marks a failed run.
    """
    if result.get("execution_error"):
        return StatusChoices.FAILED, COMPOSITE_ALL_CHILDREN_FAILED
    return StatusChoices.COMPLETED, None


class StandaloneEvalTimeoutError(StandaloneEvalRequestError):
    """A synchronous batch ran out of time before starting its next item.

    Raised only between items: an item that started is always finished and
    returned (it may already be charged), so ``completed_results`` holds every
    charged item and ``failed_index`` is the first item that never ran.
    """

    def __init__(
        self,
        message: str = SYNC_EVAL_TIMEOUT_MESSAGE,
        *,
        completed_results: list[Any] | None = None,
        failed_index: int | None = None,
    ):
        super().__init__(504, SYNC_EVAL_TIMEOUT_CODE, message)
        self.completed_results = completed_results
        self.failed_index = failed_index


def _mark_log_row_error(api_call_log_row, reason):
    """Best effort: end the cost row in ERROR, never leave it PROCESSING.

    Used on every failure after the row exists. It must not raise, so the
    caller's own exception (typed 400 or logged 500) is what the client sees.
    """
    if api_call_log_row is None:
        return
    try:
        api_call_log_row.status = APICallStatusChoices.ERROR.value
        raw_config = api_call_log_row.config
        config_dict = json.loads(raw_config) if isinstance(raw_config, str) else {}
        if not isinstance(config_dict, dict):
            config_dict = {}
        config_dict.update({"output": {"output": None, "reason": reason}})
        api_call_log_row.config = json.dumps(config_dict, default=str)
        api_call_log_row.save()
    except Exception as e:  # noqa: BLE001 - cost-row error write is best-effort
        # Raised while handling a failed run: a rendered traceback would chain
        # the run's exception text, so log the class and frames only.
        logger.error(
            "Standalone Eval | Could not record error on cost row",
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        try:
            # Config could not be rewritten; still move the status off
            # PROCESSING.
            api_call_log_row.status = APICallStatusChoices.ERROR.value
            api_call_log_row.save()
        except Exception as status_error:  # noqa: BLE001 - best-effort status fallback
            logger.error(
                "Standalone Eval | Could not save ERROR status",
                error_type=type(status_error).__name__,
                exception_traceback=sanitized_exception_traceback(status_error),
            )


def _evaluation_organization(user, organization=None):
    """The organization an evaluation reads, runs and is billed in.

    Uses the explicit ``organization`` the caller passes (such as the stored
    evaluation's organization in the Temporal activity), else the request
    organization resolved by authentication. Never falls back to the legacy
    ``User.organization`` FK; raises ``ValueError`` when neither is present.
    """
    from tfc.middleware.workspace_context import get_current_organization

    resolved = organization or get_current_organization()
    if resolved is None:
        raise ValueError("An explicit or request organization is required.")
    return resolved


def _log_and_deduct_cost_for_standalone_eval(
    user,
    eval_template,
    is_futureagi_eval: bool,
    run_params,
    model=None,
    kb_id=None,
    workspace=None,
    runtime_config=None,
    *,
    organization=None,
    reference_id: str | None = None,
    source: str = "standalone_v2",
    known_api_call_type: str | None = None,
):
    """Check the usage limits of a run and write its cost row.

    ``known_api_call_type`` is the label of a run whose caller knows what will
    run; without it the label comes from ``model``.
    """
    if reference_id is None:
        reference_id = str(user.id)
    log_config = {
        "reference_id": reference_id,
        "is_futureagi_eval": is_futureagi_eval,
        "mappings": run_params,
        "required_keys": list(run_params.keys()),
        "source": source,
        "error_localizer": False,
    }

    api_call_type = _get_api_call_type(
        model,
        template=eval_template,
        detected_media_types=_detect_routable_modalities(
            run_params, runtime_config=runtime_config, template=eval_template
        ),
    )
    if runtime_config is not None:
        # Can only remove the Jev label the run is not configured with.
        api_call_type = _without_unconfigured_jev_label(
            api_call_type, model, eval_template, runtime_config
        )
    if known_api_call_type is not None:
        api_call_type = known_api_call_type

    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        check_usage = None

    organization = _evaluation_organization(user, organization)
    if check_usage is not None:
        usage_check = check_usage(str(organization.id), api_call_type)
        if not usage_check.allowed:
            from ee.usage.exceptions import UsageLimitExceeded

            record_usage_limit_denial(organization.id, usage_check)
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
            source=source,
            source_id=eval_template.id,
            config=log_config,
            workspace=workspace,
        )

        if not api_call_log_row:
            raise ValueError("API call not allowed : Error validating the api call.")

        raise_if_rate_limited(api_call_log_row)

        if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
            if api_call_log_row.status in (
                APICallStatusChoices.INSUFFICIENT_CREDITS.value,
                APICallStatusChoices.RESOURCE_LIMIT.value,
            ):
                # A metering refusal, not a server fault.
                raise StandaloneEvalRequestError(
                    402,
                    api_call_log_row.status,
                    "Evaluation not allowed: usage or credit limit reached.",
                )
            # Any other non-processing status is an unexpected metering state:
            # a server fault, left as a logged 500.
            raise ValueError(f"API call not allowed: {api_call_log_row.status}")

        logged_call_type = getattr(
            getattr(api_call_log_row, "api_call_type", None), "name", None
        )
        if (
            isinstance(logged_call_type, str)
            and logged_call_type
            and logged_call_type != api_call_type
            and check_usage is not None
        ):
            usage_check = check_usage(str(organization.id), logged_call_type)
            if not usage_check.allowed:
                from ee.usage.exceptions import UsageLimitExceeded

                api_call_log_row.status = APICallStatusChoices.ERROR.value
                if hasattr(api_call_log_row, "save"):
                    api_call_log_row.save(update_fields=["status"])
                record_usage_limit_denial(organization.id, usage_check)
                raise UsageLimitExceeded(usage_check)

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
    organization=None,
    reference_id: str | None = None,
    evaluation_id: str | None = None,
):
    """Execute a composite eval template via the shared synchronous composite runner.

    Children are metered and billed individually inside ``execute_composite_children_sync``
    while the parent writes no duplicate parent charge. Returns the same dict shape as
    ``_run_eval`` so both sync and async SDK evaluation paths work uniformly.
    """
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import (
        execute_composite_children_sync,
        prepare_composite_child,
    )

    organization = _evaluation_organization(user, organization)
    if reference_id is None:
        reference_id = str(user.id)
    child_links = list(
        CompositeEvalChild.objects.filter(parent_id=eval_template.id, deleted=False)
        .select_related("child", "pinned_version")
        .order_by("order")
    )
    if not child_links:
        raise StandaloneEvalRequestError(
            400,
            "composite_eval_empty",
            "Composite eval has no children.",
        )

    prepared_children = {
        str(link.child_id): prepare_composite_child(link, org=organization)
        for link in child_links
    }
    _engine_runtime_config: dict[str, Any] = {}
    if isinstance(eval_config, dict):
        _params = eval_config.get("params") or {}
        if isinstance(_params, dict) and _params:
            _engine_runtime_config = {
                **eval_config,
                **{k: v for k, v in _params.items() if k != "params"},
            }
        else:
            _engine_runtime_config = dict(eval_config)

    start_time = time.time()
    try:
        outcome = execute_composite_children_sync(
            parent=eval_template,
            child_links=child_links,
            mapping=dict(inputs) if inputs else {},
            config=_engine_runtime_config,
            org=organization,
            workspace=workspace,
            model=model,
            source="standalone_v2",
            prepared_children=prepared_children,
            usage_step=_stored_evaluation_step(evaluation_id, eval_template),
        )
    except (EvaluationDenied, StandaloneEvalRequestError):
        raise
    except Exception as e:
        logger.error(
            "standalone_composite_eval_failed",
            reference=reference_id,
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        raise StandaloneEvaluationError(e) from e

    runtime_ms = int((time.time() - start_time) * 1000)
    all_children_failed = bool(outcome.child_results) and all(
        cr.status == "failed" for cr in outcome.child_results
    )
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
        failure = all_children_failed

    data: dict[str, Any] = {
        "aggregate_score": outcome.aggregate_score,
        "aggregate_pass": outcome.aggregate_pass,
        "summary": outcome.summary,
        "children": [cr.model_dump() for cr in outcome.child_results],
    }
    jury_report = getattr(outcome, "jury_report", None)
    if jury_report is not None:
        data["jury"] = jury_report

    logger.info("standalone_composite_eval_completed", reference=reference_id)
    return {
        "data": data,
        "failure": failure,
        # The only run-level error a returned result carries; `failure` is the verdict.
        "execution_error": all_children_failed,
        "reason": outcome.summary or "",
        "runtime": runtime_ms,
        "model": model,
        "metrics": None,
        "metadata": None,
        "output": output_type,
        "value": value,
    }


def _stored_evaluation_step(
    evaluation_id: str | None, eval_template: Any
) -> UsageStep | None:
    """The step a stored evaluation's usage is keyed to: it is run once, so a
    retry of its run is the same step. None for an evaluation that is not stored."""
    if not evaluation_id:
        return None
    return {
        "evaluated": evaluation_id,
        "run": evaluation_id,
        "evaluator": eval_template.id,
    }


def _keep_cost_row(evaluation_id: str | None, api_call_log_row: Any) -> None:
    """Remember the cost row of a stored evaluation for a retry of its run. The
    evaluation goes on without that."""
    if not evaluation_id or api_call_log_row is None:
        return
    from django.db import transaction

    from model_hub.models.evaluation import Evaluation

    try:
        with transaction.atomic():
            row = (
                Evaluation.no_workspace_objects.select_for_update()
                .filter(id=evaluation_id)
                .first()
            )
            if row is None:
                return
            meta = row.metadata if isinstance(row.metadata, dict) else {}
            row.metadata = {**meta, "_cost_log_id": str(api_call_log_row.log_id)}
            row.save(update_fields=["metadata"])
    except Exception as e:  # noqa: BLE001 - only a retry would miss the row
        logger.warning(
            "standalone_eval_cost_row_not_kept",
            evaluation_id=evaluation_id,
            error_type=type(e).__name__,
        )


def _kept_cost_row(evaluation_id: str | None) -> Any:
    """The cost row an earlier try of a stored evaluation made, or None. The
    worker of that try may have ended before the evaluation did."""
    if not evaluation_id:
        return None
    from model_hub.models.evaluation import Evaluation

    try:
        from ee.usage.models.usage import APICallLog
    except ImportError:
        return None
    stored = (
        Evaluation.no_workspace_objects.filter(id=evaluation_id)
        .values_list("metadata", flat=True)
        .first()
    )
    log_id = stored.get("_cost_log_id") if isinstance(stored, dict) else None
    if not log_id:
        return None
    return APICallLog.no_workspace_objects.filter(log_id=log_id).first()


def _claim_standalone_eval_charge(evaluation_id: str | None) -> bool:
    """Atomically claim the per-evaluation charge marker; return False if already charged."""
    if not evaluation_id:
        return True
    from django.db import transaction

    from model_hub.models.evaluation import Evaluation

    with transaction.atomic():
        row = (
            Evaluation.no_workspace_objects.select_for_update()
            .filter(id=evaluation_id)
            .first()
        )
        if row is None:
            return True
        meta = dict(row.metadata) if isinstance(row.metadata, dict) else {}
        if meta.get("_charged") is True:
            return False
        meta["_charged"] = True
        row.metadata = meta
        row.save(update_fields=["metadata"])
        return True


def _is_unsupported_protect_rule(error: object) -> bool:
    """Return True when error is an UnsupportedProtectRule client error."""
    try:
        from ee.protect.helper import UnsupportedProtectRule
    except ImportError:
        return False
    return isinstance(error, UnsupportedProtectRule)


def _validate_protect_standalone_template(
    eval_template: Any,
    model: str | None,
    runtime_config: dict[str, Any] | None = None,
    inputs: dict[str, Any] | None = None,
    *,
    organization: Any = None,
) -> dict[str, Any]:
    """Validate Protect rule compatibility and populate engine Protect call context.

    When the effective model selects Protect or Protect Flash on a Protect-capable
    evaluator, resolves the Protect alias before metering or async queuing so
    unsupported rules fail as a 400 client error without ERROR logs or charges,
    and forwards ``call_type`` and ``eval_name`` into the evaluation engine.
    """
    prepared: dict[str, Any] = dict(inputs) if inputs else {}
    if getattr(eval_template, "template_type", None) == "composite":
        return prepared

    from evaluations.engine import instance as eval_instance_module
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.services.eval_template_as_of import (
        is_template_version_copy,
        template_as_of_version,
    )

    effective_template = eval_template
    if build_from_version_enabled() and not is_template_version_copy(eval_template):
        resolved_version = eval_instance_module.resolve_version(
            eval_template, organization=organization
        )
        effective_template = template_as_of_version(eval_template, resolved_version)

    template_config = getattr(effective_template, "config", None) or {}
    eval_type_id = template_config.get("eval_type_id")
    if eval_type_id not in ("AgentEvaluator", "DeterministicEvaluator"):
        return prepared

    try:
        from ee.protect.helper import ProtectHelper, UnsupportedProtectRule
    except ImportError:
        return prepared

    binding = runtime_config if isinstance(runtime_config, dict) else {}
    params = binding.get("params")
    params_dict = params if isinstance(params, dict) else {}
    run_cfg = binding.get("run_config")
    if not isinstance(run_cfg, dict):
        nested_run_cfg = params_dict.get("run_config")
        run_cfg = nested_run_cfg if isinstance(nested_run_cfg, dict) else {}
    run_model = run_cfg.get("model")
    param_model = params_dict.get("model")
    binding_model = run_model or binding.get("model") or param_model
    raw_template_model = getattr(effective_template, "model", None)
    template_model = template_config.get("model") or raw_template_model
    effective_model = binding_model or model or template_model

    existing_call_type = prepared.get("call_type")
    if existing_call_type in ("protect", "protect_flash"):
        call_type: str | None = existing_call_type
    else:
        call_type = ProtectHelper.protect_call_type_for_model(effective_model)
    if call_type not in ("protect", "protect_flash"):
        return prepared

    if isinstance(prepared.get("eval_name"), str) and prepared["eval_name"].strip():
        eval_name = prepared["eval_name"]
    elif ProtectHelper.is_metric_alias(effective_model):
        eval_name = str(effective_model).strip().lower().split("/")[-1]
    else:
        eval_name = str(getattr(effective_template, "name", "") or "")

    try:
        alias = ProtectHelper.resolve_alias(
            eval_name,
            is_flash=call_type == "protect_flash",
        )
    except UnsupportedProtectRule as exc:
        logger.warning(
            "sdk_protect_rule_unsupported",
            template_id=str(getattr(effective_template, "id", "")),
        )
        raise StandaloneEvaluationError(exc) from exc

    resolved_call_type = "protect_flash" if alias == "protect_flash" else "protect"
    prepared.setdefault("call_type", resolved_call_type)
    prepared.setdefault("eval_name", eval_name)
    return prepared


def run_billed_eval(
    eval_template: Any,
    inputs: dict[str, Any] | None,
    model: str | None,
    organization: Any,
    workspace: Any,
    eval_config: dict[str, Any] | None = None,
    *,
    reference_id: str,
    source: str = "standalone_v2",
    version_number: int | None = None,
    user: Any = None,
    evaluation_id: str | None = None,
) -> dict[str, Any]:
    """Run one eval through the engine, billed to `organization` as a standalone eval."""
    logger.info(
        "Standalone Eval | Start",
        reference=reference_id,
        template=eval_template.name,
    )
    from evaluations.constants import FUTUREAGI_EVAL_TYPES
    from evaluations.engine import EvalRequest, run_eval
    from evaluations.engine import instance as eval_instance_module
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.services.eval_template_as_of import template_as_of_version

    organization = _evaluation_organization(user, organization)
    if getattr(eval_template, "template_type", None) == "composite":
        composite_result: dict[str, Any] = _run_composite_eval(
            eval_template,
            inputs,
            model,
            user,
            workspace,
            eval_config=eval_config,
            organization=organization,
            reference_id=reference_id,
            evaluation_id=evaluation_id,
        )
        return composite_result
    if build_from_version_enabled():
        resolved_version = eval_instance_module.resolve_version(
            eval_template, version_number=version_number, organization=organization
        )
        eval_template = template_as_of_version(eval_template, resolved_version)

    eval_type_id = (eval_template.config or {}).get("eval_type_id")
    if not eval_type_id:
        # A template configuration error, raised before any cost row exists.
        logger.warning(
            "Standalone Eval | eval_type_id missing", template_id=str(eval_template.id)
        )
        raise StandaloneEvalRequestError(
            400,
            "eval_template_misconfigured",
            "This evaluation template is not configured to run.",
        )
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

    # Build the runtime_config that is forwarded to the engine. Downstream
    # consumers (``create_eval_instance``) look at top-level keys like
    # ``run_config`` for AgentEvaluator overrides, but the SDK wraps user
    # input in ``params``. Lift any non-schema keys from ``params`` to the
    # top level so multi-KB (``knowledge_bases``) and other runtime overrides
    # work over the SDK as well.
    _engine_runtime_config: dict[str, Any] | None
    if isinstance(_params, dict) and _params:
        _engine_runtime_config = {
            **(eval_config or {}),
            **{k: v for k, v in _params.items() if k not in ("params",)},
        }
    else:
        _engine_runtime_config = eval_config

    from model_hub.services.knowledge_base_scope import (
        KnowledgeBaseUnavailable,
        validate_scoped_knowledge_bases,
    )

    try:
        validate_scoped_knowledge_bases(
            _engine_runtime_config,
            organization_id=organization,
            workspace_id=workspace,
            kb_id=kb_id,
            inputs=inputs,
            detect_uuid_inputs=eval_type_id == "DeterministicEvaluator",
        )
    except KnowledgeBaseUnavailable as exc:
        raise StandaloneEvalRequestError(
            400,
            "knowledge_base_not_found",
            str(exc),
        ) from exc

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
        # Keep the exception instance as the first argument so both sync and
        # async callers pass it through failed_evaluation_reason consistently.
        raise StandaloneEvaluationError(exc) from exc

    gt_inputs = dict(inputs) if inputs else {}
    from model_hub.services.ground_truth_service import GroundTruthService

    GroundTruthService.inject_context(
        gt_inputs,
        eval_template,
        organization_id=organization.id if organization else None,
        workspace_id=workspace.id if workspace else None,
    )
    engine_inputs = _validate_protect_standalone_template(
        eval_template,
        model,
        _engine_runtime_config,
        gt_inputs,
        organization=organization,
    )
    # One label for the limit check, the cost row and the usage event.
    configured_call_type = _configured_api_call_type(
        eval_template,
        engine_inputs.get("call_type"),
        model=model,
        runtime_config=_engine_runtime_config,
    )

    # --- Cost tracking (caller-side, before engine call) ---
    should_charge = _claim_standalone_eval_charge(evaluation_id)
    api_call_log_row = (
        _log_and_deduct_cost_for_standalone_eval(
            user,
            eval_template,
            futureagi_eval,
            gt_inputs,
            model=model,
            kb_id=kb_id,
            workspace=workspace,
            runtime_config=_engine_runtime_config,
            organization=organization,
            reference_id=reference_id,
            source=source,
            known_api_call_type=configured_call_type,
        )
        if should_charge
        else _kept_cost_row(evaluation_id)
    )
    if should_charge:
        _keep_cost_row(evaluation_id, api_call_log_row)

    # --- Run eval via unified engine ---
    try:
        result = run_eval(
            EvalRequest(
                eval_template=eval_template,
                inputs=engine_inputs,
                model=model,
                kb_id=kb_id,
                runtime_config=_engine_runtime_config,
                organization_id=str(organization.id),
                workspace_id=str(workspace.id) if workspace else None,
                version_number=version_number,
                actor_user_id=str(user.id) if user is not None else None,
            )
        )
    except Exception as e:  # noqa: BLE001 - re-raised as StandaloneEvaluationError; class only
        from model_hub.views.utils.evals import failed_evaluation_reason

        refusal = input_too_large_refusal(e)
        unsupported_protect = _is_unsupported_protect_rule(e)
        if refusal is not None:
            logger.warning(
                "Standalone Eval | Refused: input too large to grade",
                reference=reference_id,
                error_code=INPUT_TOO_LARGE_NOT_SENT,
            )
        elif unsupported_protect:
            logger.warning(
                "sdk_protect_rule_unsupported",
                reference=reference_id,
            )
        else:
            # The judge's text can quote a provider's reply: log the class only.
            logger.error(
                "Standalone Eval | Failed",
                reference=reference_id,
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )

        # Best effort: a failure recording the error must not turn the typed
        # engine failure below into a 500. A refusal's text is the backend's own.
        if refusal is not None:
            error_reason = str(refusal)
        elif unsupported_protect:
            error_reason = str(e)
        else:
            error_reason = failed_evaluation_reason(e)
        _mark_log_row_error(api_call_log_row, error_reason)

        raise StandaloneEvaluationError(e)  # noqa: B904

    # --- Update cost log with result (caller-side) ---
    # Any failure here (serialisation, save) must leave the cost row in ERROR,
    # not PROCESSING. It is a server fault, so it still surfaces as a logged 500.
    try:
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
            # default=str: results may hold sets, Decimals, datetimes, etc.
            api_call_log_row.config = json.dumps(config_dict, default=str)
            api_call_log_row.status = APICallStatusChoices.SUCCESS.value
            api_call_log_row.save()
    except Exception as e:
        logger.error(
            "standalone_eval_result_record_failed",
            reference=reference_id,
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        _mark_log_row_error(
            api_call_log_row, "The evaluation result could not be recorded."
        )
        raise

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

            def token_usage_properties(token_usage: Any) -> dict[str, int]:
                return {}

        billing_config = None
        if BillingConfig is not None:
            billing_config = BillingConfig.get()
        # A retry sends the event too: the worker of the first try may have ended
        # before it did. Both have the same id, and billing keeps one of them.
        event_id = step_event_id(_stored_evaluation_step(evaluation_id, eval_template))
        if billing_config is not None and (should_charge or event_id):
            eval_cost = result.cost or {}
            token_usage = result.token_usage or {}
            own_key = paid_with_own_key(getattr(result, "evaluator", None))
            llm_cost, cost_unknown = eval_llm_cost(
                eval_cost,
                getattr(result, "evaluator", None),
                model=model,
                source="standalone_v2",
            )
            base_per_run_fee = billing_config.get_eval_per_run_fee()
            fee_waived = False
            per_run_fee = base_per_run_fee
            if base_per_run_fee:
                try:
                    from ee.usage.services.scoped_credits import (
                        resolve_eval_per_run_fee_for_org,
                    )

                    _sdk_idem = (
                        f"sdk_eval:{evaluation_id}"
                        if evaluation_id
                        else (
                            f"sdk_eval:{api_call_log_row.log_id}"
                            if api_call_log_row
                            and getattr(api_call_log_row, "log_id", None)
                            else ""
                        )
                    )
                    per_run_fee, fee_waived = resolve_eval_per_run_fee_for_org(
                        str(organization.id),
                        base_per_run_fee,
                        idempotency_key=_sdk_idem,
                    )
                except Exception:  # noqa: BLE001 - waiver lookup must never break eval billing
                    logger.warning("eval_fee_waiver_lookup_failed", exc_info=True)
            actual_cost = llm_cost + per_run_fee
            credits = (
                0.0
                if (fee_waived and actual_cost <= 0)
                else billing_config.calculate_ai_credits(actual_cost)
            )

            evaluator = getattr(result, "evaluator", None)
            if configured_call_type is not None:
                api_call_type = configured_call_type
            else:
                # Can only remove the Jev label from what the caller's model gives.
                api_call_type = _without_unconfigured_jev_label(
                    _get_api_call_type(model or ""),
                    model,
                    eval_template,
                    _engine_runtime_config,
                )
                api_call_type = _reconcile_turing_api_call_type(
                    api_call_type,
                    model,
                    evaluator=evaluator,
                    model_used=getattr(result, "model_used", None),
                    api_call_log_row=api_call_log_row,
                )
            if (
                emit is not None
                and UsageEvent is not None
                and not _emit_jev_usage(
                    evaluator,
                    org_id=str(organization.id),
                    run_id=event_id
                    or (
                        str(api_call_log_row.log_id)
                        if api_call_log_row
                        else str(uuid.uuid4())
                    ),
                    workspace_id=getattr(workspace, "id", None),
                )
            ):
                event_type = _get_billing_event_type(
                    api_call_type,
                    # The caller's model counts only while the run
                    # keeps its Jev label.
                    model
                    if api_call_type == APICallTypeChoices.JEV_EVALUATOR.value
                    else None,
                    getattr(result, "model_used", None),
                    evaluator=evaluator,
                    eval_template=eval_template,
                )
                event_props = {
                    "source": source,
                    "source_id": str(eval_template.id),
                    "workspace_id": str(getattr(workspace, "id", None) or ""),
                    "log_id": str(api_call_log_row.log_id)
                    if api_call_log_row
                    else None,
                    "unit": "check" if event_type == "code_evaluator" else "run",
                    # One run on every plan. Plans sold before Pricing V2 pay
                    # one credit for it, whatever the model cost.
                    "count_is_runs": True,
                    "legacy_credits": str(credits),
                    **token_usage_properties(token_usage),
                }
                if fee_waived:
                    event_props["eval_fee_waived"] = True
                # The model cost is recorded either way (the per-run fee
                # alone on an unpriced model); an unknown price is flagged.
                event_props["raw_cost_usd"] = str(actual_cost)
                if cost_unknown:
                    event_props["pricing_source"] = "unknown"
                if own_key:
                    event_props.update(OWN_KEY_EVENT_PROPERTIES)
                emit(
                    UsageEvent(
                        org_id=str(organization.id),
                        event_type=event_type,
                        amount=1,
                        properties=event_props,
                        **usage_event_id_kwargs(event_id),
                    )
                )

    except Exception:
        pass  # Metering failure must not break the action

    logger.info("Standalone Eval | Completed", reference=reference_id)

    return eval_result


def _run_eval(
    eval_template,
    inputs,
    model,
    user,
    workspace,
    eval_config=None,
    *,
    organization=None,
    evaluation_id: str | None = None,
):
    return run_billed_eval(
        eval_template,
        inputs,
        model,
        _evaluation_organization(user, organization),
        workspace,
        eval_config,
        reference_id=str(user.id),
        user=user,
        evaluation_id=evaluation_id,
    )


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
    data = eval_result.get("data")
    if isinstance(data, dict) and "children" in data:
        result["data"] = data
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
    on_created=None,
    workspace_unpinned: bool = False,
):
    """
    Create an evaluation object in the database to store the result of the evaluation.
    This result can be retrieved later for analysis.

    ``on_created`` is called with the row as soon as it exists (the
    Idempotency-Key claim records the id before anything later can fail).
    """
    status, error_message = evaluation_status_for_result(result)
    trace_data: dict[str, Any] | None = None
    if trace_eval:
        trace_data = {"span_id": span_id, "custom_eval_name": custom_eval_name}
        if workspace_unpinned:
            trace_data["workspace_unpinned"] = True

    # The request's organization and workspace, as the async path stores: the
    # span check, result lookup and inline eval all use them.
    evaluation = Evaluation.objects.create(
        user=user,
        organization=_evaluation_organization(user),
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
        error_message=error_message,
        error_localizer_enabled=error_localizer_enabled,
        trace_data=trace_data,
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
    on_evaluation_created=None,
    on_charged=None,
    *,
    organization=None,
    workspace_unpinned: bool = False,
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
            on_created=on_evaluation_created,
            workspace_unpinned=workspace_unpinned,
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
    on_evaluation_created=None,
    on_charged=None,
    *,
    organization=None,
    workspace_unpinned: bool = False,
    timeout_seconds: float | None = None,
):
    """Run a batch item by item, stopping at the first failed item.

    ``timeout_seconds`` bounds the batch only between items: once the budget is
    spent, the next item is not started and the batch stops with
    ``StandaloneEvalTimeoutError`` carrying the completed (charged) items. An
    item that has started always runs to completion, so a charged result is
    never reported as timed out.
    """
    results: list[Any] = []
    if not inputs or not isinstance(list(inputs.values())[0], list):
        raise ValueError("Inputs must be a list")

    keys = list(inputs.keys())
    num_items = len(inputs[keys[0]])
    # Only passed when set, so callers without an Idempotency-Key see the
    # same call as before.
    hook: dict[str, Any] = {
        name: callback
        for name, callback in (
            ("on_evaluation_created", on_evaluation_created),
            ("on_charged", on_charged),
        )
        if callback is not None
    }
    if workspace_unpinned:
        hook["workspace_unpinned"] = True

    deadline: float | None = None
    if timeout_seconds is not None and timeout_seconds > 0:
        deadline = time.monotonic() + timeout_seconds

    template_id = str(getattr(eval_template, "id", "") or "")
    template_name = getattr(eval_template, "name", "")

    def _log_item_timing(index: int, started_at: float, outcome: str) -> None:
        # Payload-free: ids, sizes and timings only, never inputs or outputs.
        logger.info(
            "sdk_standalone_eval_item_timed",
            eval_template_id=template_id,
            eval_name=template_name,
            model=model,
            item_index=index,
            batch_size=num_items,
            duration_ms=round((time.monotonic() - started_at) * 1000.0, 2),
            outcome=outcome,
        )

    for i in range(num_items):
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning(
                "sdk_standalone_eval_batch_timeout",
                eval_template_id=template_id,
                eval_name=template_name,
                model=model,
                completed_count=len(results),
                failed_index=i,
                batch_size=num_items,
                timeout_seconds=timeout_seconds,
            )
            raise StandaloneEvalTimeoutError(
                completed_results=results,
                failed_index=i,
            )

        item_started_at = time.monotonic()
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
                _log_item_timing(i, item_started_at, "error")
                # The batch stops here: earlier items were graded and charged,
                # this one was not charged, and later ones are not run.
                failure.completed_results = results
                failure.failed_index = i
                raise
            # Refused before any model call and not charged: the item is its own
            # entry and the batch goes on. A 400 would be resent by the SDK
            # client, grading and charging the earlier items again.
            _log_item_timing(i, item_started_at, "refused")
            results.append(_refused_batch_entry(eval_template, refusal))
            continue
        except Exception as failure:
            _log_item_timing(i, item_started_at, "error")
            try:
                failure.completed_results = results  # type: ignore[attr-defined]
                failure.failed_index = i  # type: ignore[attr-defined]
            except (AttributeError, TypeError):
                pass
            raise
        _log_item_timing(i, item_started_at, "ok")
        results.append(result)

    return results


def _guardrail_check_event_id(
    check_id, *, organization, workspace, eval_template, api_call_type, inputs, config
) -> str | None:
    """The usage event id of one rule of one gateway Protect check.

    The gateway sends ``X-Guardrail-Check-Id`` with a check and the same one when
    it sends that check again after a timeout, so billing keeps one event for
    both. Whoever holds an API key can set the header. The id therefore also
    names the organization, the rule and what was checked: a check id that is
    used again for another text is a check of its own and is billed. None
    without a readable check id; the event then gets a fresh id and is billed.
    """
    try:
        check = str(uuid.UUID(str(check_id)))
        checked = hashlib.sha256(
            json.dumps([inputs, config], sort_keys=True, default=str).encode()
        ).hexdigest()
    except (TypeError, ValueError):
        return None
    return step_event_id(
        {
            "evaluated": (
                organization.id,
                workspace.id if workspace else None,
                checked,
            ),
            "run": ("guardrail_check", check),
            "evaluator": (eval_template.id, api_call_type),
        }
    )


def _run_protect(
    inputs,
    config,
    protect_flash,
    eval_id,
    user,
    sdk_uuid,
    workspace=None,
    *,
    guardrail_check_id: str | None = None,
    eval_template: EvalTemplate | None = None,
    deadline: ProtectDeadline | None = None,
):
    """Run one Protect rule and bill it as one check.

    ``eval_template`` is the row the caller already resolved in the request's
    scope; it is not read again. Without it, ``eval_id`` is looked up among
    the built-in templates and those of the organization's ``workspace``.
    """
    try:
        from evaluations.engine import EvalRequest, run_eval
        from evaluations.engine import instance as eval_instance_module
        from evaluations.engine.version_switch import build_from_version_enabled
        from model_hub.services.eval_template_as_of import template_as_of_version

        # One organization finds the template and version, runs and bills the check.
        organization = _evaluation_organization(user)
        if eval_template is None:
            eval_template = EvalTemplate.no_workspace_objects.get(
                visible_eval_template_q(organization.id, workspace),
                eval_id=eval_id,
            )
        if build_from_version_enabled():
            resolved_version = eval_instance_module.resolve_version(
                eval_template, organization=organization
            )
            eval_template = template_as_of_version(eval_template, resolved_version)

        # Prepare inputs: fill missing required keys with the "input" text
        protect_inputs = dict(inputs) if inputs else {}
        template_required_keys = eval_template.config.get("required_keys") or []
        input_text = inputs.get("input", "")
        for rk in template_required_keys:
            if rk not in protect_inputs:
                protect_inputs[rk] = input_text
        protect_model_kind = "protect_flash" if protect_flash else "protect"
        protect_inputs["call_type"] = protect_model_kind

        # A guardrail may name a code check: it calls no Protect model, whatever
        # the request says, so it is limited, logged and billed as a code check.
        is_code_check = _is_deterministic_code_eval(eval_template=eval_template)
        api_call_type = (
            APICallTypeChoices.CODE_EVALUATOR.value
            if is_code_check
            else _get_api_call_type(protect_model_kind)
        )

        if deadline is not None:
            deadline.remaining()
        api_call_log_row = _log_and_deduct_cost_for_standalone_eval(
            user,
            eval_template,
            True,
            protect_inputs,
            model=None if is_code_check else protect_model_kind,
            workspace=workspace,
            organization=organization,
            known_api_call_type=api_call_type,
        )

        try:
            if deadline is not None:
                deadline.remaining()
            result = run_eval(
                EvalRequest(
                    eval_template=eval_template,
                    inputs=protect_inputs,
                    config_overrides=config or {},
                    model="protect_flash" if protect_flash else None,
                    # SDK v1 is also the gateway's runtime guardrail API.
                    # Preserve its verdict defaults, not evaluation errors.
                    protect_runtime=True,
                    protect_deadline=deadline,
                    organization_id=str(organization.id),
                    workspace_id=str(workspace.id) if workspace else None,
                    actor_user_id=str(user.id),
                )
            )
        except Exception as e:  # noqa: BLE001 - re-raised as StandaloneEvaluationError; class only
            from model_hub.views.utils.evals import failed_evaluation_reason

            unsupported_protect = _is_unsupported_protect_rule(e)
            if isinstance(e, UpstreamUnavailableError):
                if isinstance(e, UpstreamWithoutModelError):
                    # Somebody has to set the model up: an error-level log.
                    logger.error("protect_eval_model_not_set_up", user_id=str(user.id))
                else:
                    logger.warning(
                        "protect_eval_upstream_unavailable", user_id=str(user.id)
                    )
                # A failure writing the cost row must not mask the retryable error.
                _mark_log_row_error(api_call_log_row, failed_evaluation_reason(e))
                raise
            if unsupported_protect:
                logger.warning(
                    "sdk_protect_rule_unsupported",
                    user_id=str(user.id),
                )
            else:
                # The judge's text can quote a provider's reply: log the class only.
                logger.error(
                    "Protect Eval | Failed",
                    user_id=str(user.id),
                    error_type=type(e).__name__,
                    exception_traceback=sanitized_exception_traceback(e),
                )

            if api_call_log_row is not None:
                api_call_log_row.status = APICallStatusChoices.ERROR.value
                config_dict = json.loads(api_call_log_row.config)
                if unsupported_protect:
                    protect_reason = str(e)
                else:
                    protect_reason = failed_evaluation_reason(e)
                config_dict.update(
                    {
                        "output": {
                            "output": None,
                            "reason": protect_reason,
                        },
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

                def token_usage_properties(token_usage: Any) -> dict[str, int]:
                    return {}

            billing_config = None
            if BillingConfig is not None:
                billing_config = BillingConfig.get()

            if billing_config is not None:
                # Protect's metadata is a dict; a code check's may be text.
                metadata = result.metadata if isinstance(result.metadata, dict) else {}
                token_usage = metadata.get("token_usage", {})
                from agentic_eval.core_evals.fi_utils.token_count_helper import (
                    calculate_total_cost,
                )

                # Resolve model alias for pricing lookup
                if is_code_check:
                    protect_model = None  # no model ran
                elif protect_flash:
                    protect_model = "protect_flash"
                else:
                    try:
                        from ee.protect.helper import ProtectHelper

                        protect_model = ProtectHelper.resolve_alias(
                            eval_template.name, is_flash=False
                        )
                    except ImportError:
                        protect_model = f"protect_{eval_template.name}"
                cost_info = (
                    calculate_total_cost(protect_model, token_usage) or {}
                    if protect_model
                    else {}
                )
                raw_llm_cost = cost_info.get("total_cost")
                llm_cost = raw_llm_cost or 0
                cost_unknown = cost_is_unknown(cost_info)
                if cost_unknown:
                    logger.warning(
                        "protect_unknown_model_pricing",
                        model=protect_model,
                        pricing_source="unknown",
                    )
                base_per_run_fee = billing_config.get_eval_per_run_fee()
                fee_waived = False
                per_run_fee = base_per_run_fee
                if base_per_run_fee:
                    try:
                        from ee.usage.services.scoped_credits import (
                            resolve_eval_per_run_fee_for_org,
                        )

                        _protect_run_id = (
                            getattr(result, "id", None)
                            or (
                                str(api_call_log_row.log_id)
                                if api_call_log_row
                                and getattr(api_call_log_row, "log_id", None)
                                else ""
                            )
                            or uuid.uuid4().hex
                        )
                        per_run_fee, fee_waived = resolve_eval_per_run_fee_for_org(
                            str(organization.id),
                            base_per_run_fee,
                            idempotency_key=f"sdk_protect:{eval_template.id}:{_protect_run_id}",
                        )
                    except Exception:  # noqa: BLE001 - waiver lookup must never break eval billing
                        logger.warning("eval_fee_waiver_lookup_failed", exc_info=True)
                actual_cost = llm_cost + per_run_fee
                credits = (
                    0.0
                    if (fee_waived and actual_cost <= 0)
                    else billing_config.calculate_ai_credits(actual_cost)
                )

                if emit is not None and UsageEvent is not None:
                    prot_props = {
                        "source": "standalone_v2",
                        "source_id": str(eval_template.id),
                        "workspace_id": str(getattr(workspace, "id", None) or ""),
                        "unit": "check",
                        # One check on every plan. Plans sold before Pricing V2
                        # pay one credit for it, whatever the model cost.
                        "count_is_runs": True,
                        "legacy_credits": str(credits),
                        **token_usage_properties(token_usage),
                    }
                    prot_props["raw_cost_usd"] = str(actual_cost)
                    if cost_unknown:
                        prot_props["pricing_source"] = "unknown"
                    if fee_waived:
                        prot_props["eval_fee_waived"] = True
                    emit(
                        UsageEvent(
                            org_id=str(organization.id),
                            event_type=api_call_type,
                            amount=0 if fee_waived else 1,
                            properties=prot_props,
                            **usage_event_id_kwargs(
                                _guardrail_check_event_id(
                                    guardrail_check_id,
                                    organization=organization,
                                    workspace=workspace,
                                    eval_template=eval_template,
                                    api_call_type=api_call_type,
                                    inputs=inputs,
                                    config=config,
                                )
                            ),
                        )
                    )

        except Exception:  # noqa: BLE001 - metering must not fail the check
            # A lost charge must leave a trace.
            logger.warning(
                "eval_usage_emit_failed",
                template_id=str(eval_template.id),
                exc_info=True,
            )

        logger.info(f"Protect Eval | Completed: user: {user.id}")
        return formatted
    except (EvaluationDenied, UpstreamUnavailableError):
        raise
    except Exception as e:
        cause = None
        if isinstance(e, StandaloneEvaluationError) and e.args:
            cause = e.args[0]
        if not _is_unsupported_protect_rule(cause):
            logger.error(
                "Protect Eval | Failed",
                user_id=str(user.id),
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
        raise e
