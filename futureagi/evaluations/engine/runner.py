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

import time
from dataclasses import dataclass, field
from typing import Any

import structlog

from agentic_eval.core.utils.paid_dispatch import mark_paid_dispatch
from evaluations.charge_boundary import run_evaluator
from evaluations.constants import (
    FUTUREAGI_EVAL_TYPES,
    PARAMS_AS_RUN_KWARGS_EVAL_TYPES,
)
from evaluations.engine.formatting import extract_raw_result, format_eval_value
from evaluations.engine.instance import create_eval_instance, resolve_choice_scores
from evaluations.engine.params import prepare_run_params
from evaluations.engine.registry import get_eval_class

logger = structlog.get_logger(__name__)

_UNSET = object()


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
    version_number: int | None = None  # Specific template version
    use_working_copy: bool = (
        False  # Grade from live template row without resolving a version
    )

    # Advanced options
    config_overrides: dict = field(default_factory=dict)  # Extra config for instance
    skip_params_preparation: bool = (
        False  # If True, inputs are passed directly as run_params
    )
    criteria_override: str | None = None  # Override criteria text

    # Omitted preserves workspace_id; explicit None disables feedback examples.
    # This in-process scope does not change provider or billing attribution.
    feedback_workspace_id: str | None | object = _UNSET

    # Internal caller context, not input data or template configuration.
    # sdk.utils.evaluations._run_protect (SDK v1 / gateway guardrails) opts in.
    # SDK new-eval (_run_eval) and tracer span/trace/session callers keep False.
    # Both paths use Protect models and call_type, so those cannot distinguish
    # runtime verdicts from evaluation grades.
    protect_runtime: bool = False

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

    # Cost tracking (populated from the evaluator instance post-run so callers
    # can emit billing events without having to hold the instance themselves).
    cost: dict | None = None
    token_usage: dict | None = None
    # The evaluator that ran, for callers that bill by evaluator type: a Jev
    # run bills as Jev whatever model name TypeSafe reports.
    evaluator: Any = field(default=None, repr=False, compare=False)


def _run_protect_runtime(evaluator, params):
    """run_evaluator's charge boundary around AgentEvaluator's Protect entry.

    Mirrors evaluations.charge_boundary.run_evaluator, but calls the explicit
    run_protect_runtime(params) entry (dict, positional) instead of run(**params).
    """
    if getattr(type(evaluator), "paid_call_started", None) is False:
        evaluator.paid_call_started = False
    try:
        result = evaluator.run_protect_runtime(params)
    except BaseException:
        if getattr(evaluator, "paid_call_started", True) is not False:
            mark_paid_dispatch()
        raise
    mark_paid_dispatch()
    return result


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
    if getattr(eval_template, "eval_type", None) == "external":
        # External metrics (SRV-5) are scored by the caller; never run them.
        raise ValueError(
            f"EvalTemplate '{eval_template.name}' is an external metric: it is "
            "scored by the caller and is never executed by the server."
        )
    resolved_version_kwargs: dict[str, Any] = {}
    if (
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
        resolved_version_kwargs["resolved_version"] = resolved_version
    eval_type_id = eval_template.config.get("eval_type_id")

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
        eval_template=eval_template,
        config=config,
        model=request.model,
        kb_id=request.kb_id,
        runtime_config=request.runtime_config,
        organization_id=request.organization_id,
        workspace_id=request.workspace_id,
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
            workspace_id=(
                request.workspace_id
                if request.feedback_workspace_id is _UNSET
                else request.feedback_workspace_id
            ),
        )

    # Ensure eval_name is available for protect calls.
    # Also forward max_tokens from inputs if present.
    if call_type in ("protect", "protect_flash"):
        run_params.setdefault("eval_name", eval_template.name)
        if "max_tokens" in request.inputs:
            run_params.setdefault("max_tokens", request.inputs["max_tokens"])

    if eval_type_id in PARAMS_AS_RUN_KWARGS_EVAL_TYPES and request.runtime_config:
        _runtime_params = (request.runtime_config or {}).get("params") or {}
        if isinstance(_runtime_params, dict):
            for _k, _v in _runtime_params.items():
                run_params.setdefault(_k, _v)

    # 3.5. Preprocess inputs (e.g., compute embeddings for CLIP/FID)
    from evaluations.engine.preprocessing import preprocess_inputs

    run_params = preprocess_inputs(eval_template.name, run_params)

    # 4. Execute. Caller context chooses an explicit entry point; it never
    # becomes a mapped input or an override on a reusable evaluator instance.
    start_time = time.time()
    if eval_type_id == "AgentEvaluator" and request.protect_runtime:
        raw_result = _run_protect_runtime(eval_instance, run_params)
    else:
        raw_result = run_evaluator(eval_instance, run_params)
    end_time = time.time()

    # 5. Extract and format
    response = extract_raw_result(raw_result, eval_template)
    response["start_time"] = start_time
    response["end_time"] = end_time
    response["duration"] = end_time - start_time

    formatter = getattr(eval_instance, "format_result", None)
    value = (
        formatter(response, eval_template)
        if callable(formatter)
        else format_eval_value(
            response,
            eval_template,
            choice_scores=resolve_choice_scores(eval_template, request.runtime_config),
        )
    )

    logger.info(
        "eval_executed",
        template=eval_template.name,
        eval_type=eval_type_id,
        output_type=response.get("output"),
        duration=round(response["duration"], 3),
    )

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
        cost=getattr(eval_instance, "cost", None),
        token_usage=getattr(eval_instance, "token_usage", None),
        evaluator=eval_instance,
    )
