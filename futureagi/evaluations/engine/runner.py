"""
Unified eval execution engine.

run_eval() is THE single function that all eval execution paths call.
It composes: registry → instance creation → param preparation → execution → formatting.

Callers handle their own:
- Input resolution (span attributes, dataset cells, transcript data)
- Cost tracking (APICallLog)
- Result persistence (EvalLogger, Evaluation, Cell, eval_outputs)
- Error handling and status updates
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any

import structlog

from agentic_eval.core.llm.protect_deadline import (
    ProtectDeadline,
    protect_deadline_scope,
)
from evaluations.constants import FUTUREAGI_EVAL_TYPES
from evaluations.engine.formatting import (
    MissingEvalResult,
    extract_raw_result,
    format_eval_value,
)
from evaluations.engine.instance import create_eval_instance, with_version_config
from evaluations.engine.params import prepare_run_params
from evaluations.engine.registry import get_eval_class

logger = structlog.get_logger(__name__)


_REQUIRED_COST_KEYS = {"total_cost", "prompt_cost", "completion_cost"}
_REQUIRED_TOKEN_USAGE_KEYS = {
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
}
_OPTIONAL_TOKEN_USAGE_KEYS = {
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
}


def _valid_cost_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _valid_token_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _sanitize_cost_payload(payload: Any) -> dict | None:
    if not isinstance(payload, dict) or not _REQUIRED_COST_KEYS.issubset(
        payload.keys()
    ):
        return None
    if not all(_valid_cost_number(payload[key]) for key in _REQUIRED_COST_KEYS):
        return None

    sanitized = {key: payload[key] for key in _REQUIRED_COST_KEYS}
    pricing_source = payload.get("pricing_source")
    if isinstance(pricing_source, str):
        sanitized["pricing_source"] = pricing_source
    return sanitized


def _sanitize_token_usage_payload(payload: Any) -> dict | None:
    if not isinstance(payload, dict) or not _REQUIRED_TOKEN_USAGE_KEYS.issubset(
        payload.keys()
    ):
        return None
    if not all(_valid_token_count(payload[key]) for key in _REQUIRED_TOKEN_USAGE_KEYS):
        return None

    sanitized = {key: payload[key] for key in _REQUIRED_TOKEN_USAGE_KEYS}
    for key in _OPTIONAL_TOKEN_USAGE_KEYS:
        value = payload.get(key)
        if _valid_token_count(value):
            sanitized[key] = value
    return sanitized


@dataclass
class EvalRequest:
    """Everything needed to run a single evaluation."""

    eval_template: Any  # EvalTemplate model instance
    inputs: dict[str, Any]  # Pre-resolved key→value mapping
    model: str | None = None  # Model override
    kb_id: str | None = None  # Knowledge base ID
    runtime_config: dict | None = None  # Per-run config overrides
    organization_id: str | None = None
    workspace_id: str | None = None
    actor_user_id: str | None = None
    version_number: int | None = None  # Specific template version
    use_working_copy: bool = (
        False  # Grade from live template row without resolving a version
    )
    # An EvalTemplateVersion the caller already resolved (a binding's live
    # pin). When set, it runs instead of a lookup by version_number.
    pinned_version: Any = None

    # Advanced options
    config_overrides: dict = field(default_factory=dict)  # Extra config for instance
    skip_params_preparation: bool = (
        False  # If True, inputs are passed directly as run_params
    )
    criteria_override: str | None = None  # Override criteria text

    # Internal caller context, not input data or template configuration.
    # sdk.utils.evaluations._run_protect (SDK v1 / gateway guardrails) opts in.
    # SDK new-eval (_run_eval) and tracer span/trace/session callers keep False.
    # Both paths use Protect models and call_type, so those cannot distinguish
    # runtime verdicts from evaluation grades.
    protect_runtime: bool = False

    # Internal caller context for the agent evaluator's Data Injection
    # handling. Eval tasks pass False while AGENT_EVAL_CONTEXT_DIGEST_TASKS is
    # off, so the evaluator keeps its earlier context handling: toggled
    # contexts load only when the prompt references none, and a requested but
    # absent context is skipped without a note. Other evaluators ignore it.
    agent_context_evidence: bool = True

    # Trusted caller context only. Never add timing data to evaluator inputs.
    protect_deadline: ProtectDeadline | None = None

    def __post_init__(self) -> None:
        if self.use_working_copy and self.version_number is not None:
            raise ValueError(
                "Cannot specify version_number when use_working_copy=True."
            )


@dataclass
class EvalResult:
    """Standardized output from any evaluation."""

    value: Any  # Formatted output (float, bool, str, list, dict)
    data: dict | None  # Raw input data echo
    reason: str | None  # Explanation text
    failure: str | None  # Error message if failed, else None
    runtime: float | None  # Execution time in seconds
    model_used: str | None  # Model actually used
    metrics: list | None  # Metric objects [{id, value}]
    metadata: dict | None  # Additional metadata
    output_type: str  # "score", "Pass/Fail", "choices", "reason", "numeric"

    # Timing (wall clock, includes network)
    start_time: float | None = None
    end_time: float | None = None
    duration: float | None = None

    # Cost tracking (prefer valid, complete response-level fields; fall back to
    # evaluator instance fields for compatibility).
    cost: dict | None = None
    token_usage: dict | None = None
    # The evaluator that ran, for callers that bill by evaluator type: a Jev
    # run bills as Jev whatever model name TypeSafe reports.
    evaluator: Any = field(default=None, repr=False, compare=False)


_PROTECT_CALL_TYPES = ("protect", "protect_flash")
_PROTECT_VERDICTS = ("passed", "failed")
PROTECT_NO_VERDICT_REASON = (
    "Protect returned no verdict for this rule, so the result is Failed."
)


def _is_empty_value(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return not value
    return False


def _protect_runtime_verdict(value, response, eval_template):
    """Give a guardrail run (protect_runtime) a Passed / Failed verdict.

    A Protect run records its label in the failure flag, whatever output type
    the template declares; a choices template (such as tone) has no choice
    data, so formatting alone leaves no value. Use the label in that case.
    A run with no verdict at all fails closed with an explanation instead of
    returning an empty output. Updates ``response`` reason and output type to
    match the returned value.
    """
    metadata = response.get("metadata")
    failure = response.get("failure")
    is_protect = (
        isinstance(metadata, dict) and metadata.get("call_type") in _PROTECT_CALL_TYPES
    )
    if isinstance(value, str) and value.strip().lower() in _PROTECT_VERDICTS:
        # A Protect pass counts only when the reply carried a readable
        # verdict; a parse default (or a flipped default) is not a verdict.
        if (
            is_protect
            and value.strip().lower() == "passed"
            and metadata.get("verdict_readable") is not True
        ):
            response["reason"] = PROTECT_NO_VERDICT_REASON
            return "Failed"
        return value

    if is_protect and isinstance(failure, bool):
        response["output"] = "Pass/Fail"
        if failure:
            return "Failed"
        # A pass counts only when the reply carried a readable verdict; a
        # parse default (or a flipped default) is not a verdict.
        if metadata.get("verdict_readable") is True:
            return "Passed"
        response["reason"] = PROTECT_NO_VERDICT_REASON
        return "Failed"

    if _is_empty_value(value):
        logger.warning(
            "protect_runtime_no_verdict",
            template=getattr(eval_template, "name", None),
            output_type=response.get("output"),
        )
        response["output"] = "Pass/Fail"
        response["reason"] = PROTECT_NO_VERDICT_REASON
        return "Failed"

    return value


def _resolve_effective_multi_choice(
    eval_instance: Any,
    eval_template: Any,
    request: EvalRequest | None = None,
    *,
    runtime_config: dict[str, Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
) -> bool:
    """Resolve effective multi_choice matching instance creation."""
    for attr in ("_multi_choice", "multi_choice"):
        val = getattr(eval_instance, attr, None)
        if isinstance(val, bool):
            return val
    effective_runtime_config = (
        runtime_config
        if runtime_config is not None
        else (request.runtime_config if request is not None else None)
    )
    run_config = (
        effective_runtime_config.get("run_config")
        if isinstance(effective_runtime_config, dict)
        else None
    )
    if isinstance(run_config, dict):
        run_mc = run_config.get("multi_choice")
        if isinstance(run_mc, bool):
            return run_mc
    effective_overrides = (
        config_overrides
        if config_overrides is not None
        else (request.config_overrides if request is not None else None)
    )
    if isinstance(effective_overrides, dict):
        override_mc = effective_overrides.get("multi_choice")
        if isinstance(override_mc, bool):
            return override_mc
    return bool(getattr(eval_template, "multi_choice", False))


def run_eval(request: EvalRequest) -> EvalResult:
    """
    Run a single evaluation.

    This is the single point of truth for:
    resolve class → create instance → prepare params → run → format.

    No result persistence. No cost tracking. Callers handle all side effects.

    Args:
        request: EvalRequest with template, inputs, and config

    Returns:
        EvalResult with formatted value and raw result data

    Raises:
        ValueError: If eval_type_id is missing or evaluator class not found
    """
    from evaluations.engine import instance as instance_module
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.services.eval_template_as_of import (
        is_template_version_copy,
        template_as_of_version,
    )

    eval_template = request.eval_template
    # The template create_eval_instance builds from: it reads a pin off the
    # row itself, so a pinned run hands it the row and keeps the pinned copy
    # for the reads below.
    instance_template = eval_template
    resolved_version_kwargs: dict[str, Any] = {}
    if request.pinned_version is not None and not request.use_working_copy:
        eval_template = with_version_config(eval_template, request.pinned_version)
        resolved_version_kwargs["resolved_version"] = request.pinned_version
    elif (
        build_from_version_enabled()
        and not request.use_working_copy
        and not is_template_version_copy(eval_template)
    ):
        org = None
        if request.organization_id:
            from accounts.models.organization import Organization

            org = Organization.objects.filter(id=request.organization_id).first()
        elif getattr(eval_template, "organization", None):
            org = eval_template.organization
        resolved_version = instance_module.resolve_version(
            eval_template, request.version_number, org
        )
        eval_template = template_as_of_version(eval_template, resolved_version)
        instance_template = eval_template
        resolved_version_kwargs["resolved_version"] = resolved_version

    eval_type_id = (eval_template.config or {}).get("eval_type_id")

    if not eval_type_id:
        raise ValueError(
            f"eval_type_id not found in EvalTemplate config for '{eval_template.name}'"
        )

    call_type = request.inputs.get("call_type", "")
    # Set a default model for protect calls if not provided.
    if call_type in ("protect", "protect_flash") and not request.model:
        request.model = "protect_flash" if call_type == "protect_flash" else "protect"

    is_futureagi = eval_type_id in FUTUREAGI_EVAL_TYPES

    # 1. Look up evaluator class
    eval_class = get_eval_class(eval_type_id)

    # 2. Create instance
    config = dict(request.config_overrides)
    eval_instance, criteria = create_eval_instance(
        eval_class=eval_class,
        eval_template=instance_template,
        config=config,
        model=request.model,
        kb_id=request.kb_id,
        runtime_config=request.runtime_config,
        organization_id=request.organization_id,
        workspace_id=request.workspace_id,
        actor_user_id=request.actor_user_id,
        version_number=request.version_number,
        is_futureagi=is_futureagi,
        use_working_copy=request.use_working_copy,
        **resolved_version_kwargs,
    )

    # Use criteria from request if provided, else from instance creation
    if request.criteria_override:
        criteria = request.criteria_override

    # 3. Prepare run params
    if request.skip_params_preparation:
        run_params = dict(request.inputs)
    else:
        run_params = prepare_run_params(
            inputs=request.inputs,
            eval_template=eval_template,
            is_futureagi=is_futureagi,
            criteria=criteria,
            organization_id=request.organization_id,
            workspace_id=request.workspace_id,
        )

    # Ensure eval_name is available for protect calls.
    # Also forward max_tokens from inputs if present.
    if call_type in ("protect", "protect_flash"):
        run_params.setdefault("eval_name", eval_template.name)
        if "max_tokens" in request.inputs:
            run_params.setdefault("max_tokens", request.inputs["max_tokens"])

    if eval_type_id == "CustomCodeEval" and request.runtime_config:
        _runtime_params = (request.runtime_config or {}).get("params") or {}
        if isinstance(_runtime_params, dict):
            for _k, _v in _runtime_params.items():
                run_params.setdefault(_k, _v)

    # 3.5. Preprocess inputs (e.g., compute embeddings for CLIP/FID)
    from evaluations.engine.preprocessing import preprocess_inputs

    run_params = preprocess_inputs(
        eval_template.name,
        run_params,
        evaluator=eval_instance,
        organization_id=request.organization_id,
    )

    # 4. Execute. Caller context chooses an explicit entry point; it never
    # becomes a mapped input or an override on a reusable evaluator instance.
    # The instance is new for this request, so the setting cannot leak into
    # another run.
    if not request.agent_context_evidence and hasattr(
        eval_instance, "context_evidence"
    ):
        eval_instance.context_evidence = False
    start_time = time.time()
    from model_hub.services.eval_criteria_prompt import bind_mapped_context

    bind_mapped_context(eval_template.config, run_params)
    with protect_deadline_scope(request.protect_deadline):
        if eval_type_id == "AgentEvaluator" and request.protect_runtime:
            raw_result = eval_instance.run_protect_runtime(run_params)
        else:
            raw_result = eval_instance.run(**run_params)
    end_time = time.time()

    # 5. Extract and format
    if request.protect_runtime:
        try:
            response = extract_raw_result(raw_result, eval_template)
        except MissingEvalResult:
            # Protect is a fail-closed guardrail: an empty runtime result must
            # yield a Failed verdict via _protect_runtime_verdict rather than 500.
            template_config = getattr(eval_template, "config", None) or {}
            response = {
                "data": None,
                "failure": None,
                "reason": None,
                "runtime": None,
                "model": None,
                "metrics": None,
                "metadata": None,
                "output": template_config.get("output", "score"),
            }
    else:
        response = extract_raw_result(raw_result, eval_template)
    response["start_time"] = start_time
    response["end_time"] = end_time
    response["duration"] = end_time - start_time

    formatter = getattr(eval_instance, "format_result", None)
    effective_multi_choice = _resolve_effective_multi_choice(
        eval_instance, eval_template, request
    )
    value = (
        formatter(response, eval_template)
        if callable(formatter)
        else format_eval_value(
            response, eval_template, multi_choice=effective_multi_choice
        )
    )
    if request.protect_runtime:
        value = _protect_runtime_verdict(value, response, eval_template)

    logger.info(
        "eval_executed",
        template=eval_template.name,
        eval_type=eval_type_id,
        output_type=response.get("output"),
        duration=round(response["duration"], 3),
    )

    response_cost = _sanitize_cost_payload(response.get("cost"))
    response_token_usage = _sanitize_token_usage_payload(response.get("token_usage"))
    cost: dict | None
    token_usage: dict | None
    if response_cost is not None and response_token_usage is not None:
        cost = response_cost
        token_usage = response_token_usage
    else:
        cost = getattr(eval_instance, "cost", None)
        token_usage = getattr(eval_instance, "token_usage", None)

    return EvalResult(
        value=value,
        data=response.get("data"),
        reason=response.get("reason"),
        failure=response.get("failure"),
        runtime=response.get("runtime"),
        model_used=response.get("model"),
        metrics=response.get("metrics"),
        metadata=response.get("metadata"),
        output_type=response.get("output", "score"),
        start_time=start_time,
        end_time=end_time,
        duration=end_time - start_time,
        cost=cost,
        token_usage=token_usage,
        evaluator=eval_instance,
    )
