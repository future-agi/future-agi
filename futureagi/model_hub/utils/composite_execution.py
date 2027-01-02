"""
Shared composite eval execution helper (Phase 7 wiring — Phase B).

Runs all children of a composite `EvalTemplate` against a single set of
resolved inputs and returns aggregated results. Both the one-shot
`CompositeEvalExecuteView` endpoint and the dataset/experiment runner
(`CompositeEvaluationRunner`) delegate to `execute_composite_children_sync`
so aggregation semantics stay consistent across surfaces.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any, cast

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from common.utils.data_injection import reads_full_row
from evaluations.engine.instance import resolve_pass_threshold
from evaluations.usage_step import UsageStep, log_unreadable_step
from model_hub.models.choices import ModelChoices, OwnerChoices
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from model_hub.types import CompositeChildResult
from model_hub.utils.code_eval_signature import inputs_left_unmapped
from model_hub.utils.composite_aggregation import (
    aggregate_error_localizers,
    aggregate_scores,
    aggregate_summaries,
)
from model_hub.utils.eval_call_context_cleaning import without_call_context_urls
from model_hub.utils.scoring import determine_pass_fail, score_eval_output
from tfc.utils.error_codes import get_error_for_api_status
from tfc.utils.evaluation_denials import EvaluationDenied, api_call_refusal_status

logger = logging.getLogger(__name__)

PER_CHILD_ERROR_LOCALIZER_ENABLED = False
_JUDGE_TYPES = ("AgentEvaluator", "CustomPromptEvaluator")
_UNSET = object()


def live_pinned_version(link: CompositeEvalChild):
    """The link's pinned version, or None when it pins nothing or the
    pinned version was deleted (a deleted pin runs the live template)."""
    version = link.pinned_version
    if version is None or getattr(version, "deleted", False):
        return None
    return version


def _live_pinned_version(link: CompositeEvalChild):
    from evaluations.engine.version_switch import build_from_version_enabled

    pinned = getattr(link, "pinned_version", None)
    if pinned is None:
        return None
    if not build_from_version_enabled():
        return pinned
    if not getattr(pinned, "deleted", False):
        return pinned
    return None


def prepare_composite_child(
    link: CompositeEvalChild,
    *,
    org=None,
) -> tuple[EvalTemplate, Any]:
    """Return ``(effective_child_template, resolved_version)`` for one child.

    When building from saved versions is disabled, makes no version lookup of
    its own and returns ``(link.child, link.pinned_version)`` (keeping any
    soft-deleted pin as before). When enabled, soft-deleted pins are ignored
    and the version is resolved once (a live pin wins; otherwise the child's
    default version), returning a read-only ``template_as_of_version`` copy
    alongside that version.
    """
    from evaluations.engine import instance as eval_instance_module
    from evaluations.engine.version_switch import build_from_version_enabled
    from model_hub.services.eval_template_as_of import (
        template_as_of_version,
        validate_pinned_version_template,
    )

    live_pin = _live_pinned_version(link)
    if not build_from_version_enabled():
        return link.child, live_pin

    if live_pin is not None:
        validate_pinned_version_template(live_pin, getattr(link.child, "pk", None))
        resolved_version = live_pin
    else:
        resolved_version = eval_instance_module.resolve_version(
            link.child, organization=org
        )
    effective_child = template_as_of_version(link.child, resolved_version)
    return effective_child, resolved_version


@dataclass
class CompositeRunOutcome:
    """Shape returned by `execute_composite_children_sync`."""

    child_results: list[CompositeChildResult]
    aggregate_score: float | None
    aggregate_pass: bool | None
    summary: str | None
    error_localizer_results: dict | None
    log_id: str | None = field(default=None)
    jury_report: dict | None = field(default=None)


def incomplete_composite_reason(
    parent: EvalTemplate, outcome: CompositeRunOutcome
) -> str | None:
    """Why ``outcome`` is not a result of the whole composite, or None.

    An aggregated composite with a failed child has only a score of its other
    children, so callers record an error, not that score. A jury settles a
    missing judge itself, and with aggregation off each child stands alone.
    """
    if not parent.aggregation_enabled or (parent.config or {}).get("jury"):
        return None
    failed = [cr for cr in outcome.child_results if cr.status == "failed"]
    if not failed:
        return None
    # A failed child holds only fixed texts, never a provider's reply.
    reasons = "; ".join(
        f"{cr.child_name}: {cr.reason or cr.error or 'unknown error'}" for cr in failed
    )
    return (
        f"{len(failed)} of {len(outcome.child_results)} child evaluations failed. "
        f"{reasons}"
    )


def resolve_child_weights(
    child_links: list[CompositeEvalChild],
    weight_overrides: dict[str, float] | None,
) -> dict[str, float]:
    """Merge per-binding weight overrides with the template's global weights.

    `weight_overrides` is the `UserEvalMetric.composite_weight_overrides`
    map: `{child_template_id: weight}`. Any child not present in the
    overrides falls back to its `CompositeEvalChild.weight`.
    """
    overrides = weight_overrides or {}
    resolved: dict[str, float] = {}
    for link in child_links:
        key = str(link.child_id)
        value = overrides.get(key)
        resolved[key] = float(value) if isinstance(value, int | float) else link.weight
    return resolved


def _link_run_config(link: CompositeEvalChild) -> dict[str, Any]:
    run_config = (link.config or {}).get("run_config") or {}
    return run_config if isinstance(run_config, dict) else {}


def resolve_child_binding(
    link: CompositeEvalChild,
    config: dict[str, Any],
    model: str | None,
    *,
    child_template: EvalTemplate | None = None,
) -> tuple[dict[str, Any], str | None]:
    """The runtime config and model a composite child runs with.

    The child's pinned version snapshot (ignoring soft-deleted pins when
    building from saved versions is enabled), then its link config, go over
    the composite's runtime `config`. Its model is the link's `run_config` →
    link config → pinned version → child template → `model`.
    """
    from model_hub.services.eval_template_as_of import template_model

    runtime_config = dict(config) if config else {}

    # Version pinning: apply the child's pinned version snapshot over the
    # template's live config/criteria/model for this run only. Soft-deleted
    # pins are ignored only when building from saved versions is enabled.
    live_pin = _live_pinned_version(link)
    if live_pin is not None:
        if isinstance(live_pin.config_snapshot, dict) and live_pin.config_snapshot:
            runtime_config.update(without_call_context_urls(live_pin.config_snapshot))
        if live_pin.criteria:
            runtime_config["criteria"] = live_pin.criteria
        if live_pin.model:
            runtime_config["model"] = live_pin.model

    link_config = link.config or {}
    if isinstance(link_config, dict) and link_config:
        cleaned_link_config = without_call_context_urls(link_config)
        link_params = cleaned_link_config.get("params")
        runtime_config.update(
            {k: v for k, v in cleaned_link_config.items() if k != "params"}
        )
        if isinstance(link_params, dict):
            existing_params = runtime_config.get("params")
            runtime_config["params"] = {
                **(existing_params if isinstance(existing_params, dict) else {}),
                **link_params,
            }

    target_child = child_template if child_template is not None else link.child
    child_model = template_model(target_child)

    pinned_model = live_pin.model if live_pin is not None else None
    effective_model = (
        _link_run_config(link).get("model")
        or link_config.get("model")
        or pinned_model
        or child_model
        or model
        or None
    )
    return runtime_config, effective_model


def _child_usage_step(
    usage_step: UsageStep | None, link: CompositeEvalChild
) -> UsageStep | None:
    """The step one child of a composite evaluates, as its usage events are
    keyed: the composite's step, evaluated by the child. None when the
    composite's step or the child is not known or cannot be read."""
    try:
        child_id = getattr(link, "child_id", None)
        if not usage_step or child_id is None:
            return None
        evaluator = usage_step.get("evaluator")
        parts = evaluator if isinstance(evaluator, tuple | list) else (evaluator,)
        return {**usage_step, "evaluator": (*parts, str(child_id))}
    except Exception:  # noqa: BLE001
        log_unreadable_step()
        return None


def _reported_child_cost(evaluator: Any, model: str | None, template: Any) -> Any:
    """The cost dict a child's run is billed by. As ``run_eval_func`` bills a
    composite's child, one that reports tokens and no cost is priced by them."""
    from agentic_eval.core_evals.fi_utils.token_count_helper import (
        calculate_total_cost,
    )

    cost = getattr(evaluator, "cost", None)
    tokens = getattr(evaluator, "token_usage", None)
    if not tokens or (cost and (not isinstance(cost, dict) or cost.get("total_cost"))):
        return cost
    named = getattr(evaluator, "_effective_model", None)
    if not isinstance(named, str) or not named:
        named = model or getattr(template, "model", None)
    try:
        priced = calculate_total_cost(named or ModelChoices.TURING_LARGE.value, tokens)
    except Exception as exc:  # noqa: BLE001 - billed by its reported cost then
        logger.warning("Composite child not priced by tokens: %s", type(exc).__name__)
        return cost
    return priced if priced.get("total_cost") else cost


def _run_child(run_eval_func, config, mapping, template, org, **kwargs) -> Any:
    """Run one child. Inside an eval-task entry run, record what it cost against
    the task, so its weekly spend limit counts a composite's children as it
    counts a single evaluator (``tracer.utils.eval._run_eval_with_task_cost``).
    """
    from tracer.services.eval_tasks.entries import engine_cost_owner, engine_run_epoch

    owner = engine_cost_owner()
    if owner is None:
        return run_eval_func(config, mapping, template, org, **kwargs)
    from evaluations.charge_boundary import on_paid_call_failure
    from tracer.services.eval_tasks.costs import billable_eval_cost, record_eval_cost

    ledger: dict[str, Any] = {
        # A jury runs one child several times for a row, and pays each time.
        "custom_eval_config_id": f"{template.id}:{uuid.uuid4()}",
        "owner": owner,
        "run": engine_run_epoch(),
    }
    built: list[Any] = []
    with on_paid_call_failure(lambda: record_eval_cost(None, **ledger)):
        result = run_eval_func(
            config, mapping, template, org, on_evaluator=built.append, **kwargs
        )
    evaluator = built[-1] if built else None
    cost = _reported_child_cost(evaluator, kwargs.get("model"), template)
    billed = billable_eval_cost(cost, evaluator, org_id=getattr(org, "id", None))
    record_eval_cost(billed, **ledger)
    return result


def _require_code_child_input(
    child_template: EvalTemplate,
    runtime_config: dict[str, Any],
    mapping: dict[str, Any],
    config: dict[str, Any],
) -> None:
    """Refuse a user's code child whose inputs the composite's mapping leaves out.

    The child would run on empty values and still return a verdict. Its
    template declares no required keys, so nothing earlier can notice.
    """
    child_config = getattr(child_template, "config", None)
    if (
        not isinstance(child_config, dict)
        or child_config.get("eval_type_id") != "CustomCodeEval"
        or getattr(child_template, "owner", None) == OwnerChoices.SYSTEM.value
    ):
        return
    params = runtime_config.get("params")
    provided = {*(mapping or {}), *(params if isinstance(params, dict) else {})}
    if not mapping:
        # run_eval_func then reads the inputs from the caller's flat config,
        # where "output" is the output type.
        provided.update(key for key in config if key != "output")
    unmapped = inputs_left_unmapped(
        runtime_config.get("code") or child_config.get("code"),
        runtime_config.get("language") or child_config.get("language"),
        provided,
    )
    if unmapped:
        raise EvalConfigError(
            "This evaluation is missing input. Map each of these variables: "
            f"{', '.join(unmapped)}."
        )


def _execute_child(
    *,
    child_template: EvalTemplate,
    link: CompositeEvalChild,
    weight: float,
    mapping: dict[str, Any],
    config: dict[str, Any],
    model: str | None,
    org,
    workspace,
    input_data_types: dict[str, str],
    row_context: dict | None,
    span_context: dict | None,
    trace_context: dict | None,
    session_context: dict | None,
    call_context: dict | None,
    error_localizer: bool,
    source: str,
    agent_context_evidence: bool = True,
    usage_step: UsageStep | None = None,
    resolved_version: Any = _UNSET,
    mapped_keys: Collection[str] = (),
    row_source: Callable[..., dict[str, Any]] | None = None,
) -> CompositeChildResult:
    """Run a single child eval and return a normalized result row.

    Any per-child failure is caught and returned as a `failed` result so
    the composite as a whole keeps running across the remaining children.
    """
    from model_hub.views.utils.evals import run_eval_func

    try:
        runtime_config, effective_model = resolve_child_binding(
            link, config, model, child_template=child_template
        )
        _require_code_child_input(child_template, runtime_config, mapping, config)
        if row_context is None and row_source is not None:
            child_config = child_template.config or {}
            keys = child_config.get("required_keys") or ()
            if child_config.get("eval_type_id") in _JUDGE_TYPES and reads_full_row(
                child_config, runtime_config
            ):
                row_context = row_source(is_mapped=any(key in mapping for key in keys))
        effective_error_localizer = bool(
            error_localizer
            or (
                PER_CHILD_ERROR_LOCALIZER_ENABLED
                and _link_run_config(link).get("error_localizer_enabled")
            )
        )
        effective_resolved_version = (
            _live_pinned_version(link)
            if resolved_version is _UNSET
            else resolved_version
        )

        result = _run_child(
            run_eval_func,
            runtime_config,
            mapping,
            child_template,
            org,
            model=effective_model,
            error_localizer=effective_error_localizer,
            source=source,
            workspace=workspace,
            input_data_types=input_data_types or {},
            row_context=row_context,
            span_context=span_context,
            trace_context=trace_context,
            session_context=session_context,
            call_context=call_context,
            agent_context_evidence=agent_context_evidence,
            resolved_version=effective_resolved_version,
            usage_step=usage_step,
            composite_child=True,
            mapped_keys=mapped_keys,
        )

        from evaluations.result_status import is_skipped

        # Playground serialization may already have reduced the output to
        # the display string N/A, which can also be a real configured label.
        skipped = is_skipped(result.get("metadata"))
        output = None if skipped else result.get("output")
        score = (
            None
            if skipped
            else score_eval_output(output, child_template, default_score=None)
        )

        return CompositeChildResult(
            child_id=str(child_template.id),
            child_name=child_template.name,
            order=link.order,
            score=score,
            output=output,
            reason=result.get("reason"),
            output_type=result.get("output_type"),
            status="skipped" if skipped else "completed",
            log_id=result.get("log_id"),
            weight=weight,
        )

    except EvaluationDenied as denial:
        logger.warning("Composite child evaluation denied: %s", denial.code)
        return CompositeChildResult(
            child_id=str(child_template.id),
            child_name=child_template.name,
            order=link.order,
            status="failed",
            error=denial.code,
            reason=str(denial),
            weight=weight,
        )

    except Exception as e:  # noqa: BLE001
        from evaluations.engine.refusals import input_too_large_refusal
        from model_hub.views.utils.evals import failed_evaluation_reason

        # The judge's text can quote a provider's reply: record the fixed
        # reason and log only the error class.
        status = api_call_refusal_status(e)
        if status is not None:
            logger.warning("Composite child evaluation denied: %s", status)
            return CompositeChildResult(
                child_id=str(child_template.id),
                child_name=child_template.name,
                order=link.order,
                status="failed",
                error=status,
                reason=str(get_error_for_api_status(status)),
                weight=weight,
            )
        logger.warning(
            "Child eval %s failed: %s", child_template.name, type(e).__name__
        )
        refusal = input_too_large_refusal(e)
        return CompositeChildResult(
            child_id=str(child_template.id),
            child_name=child_template.name,
            order=link.order,
            status="failed",
            error=(
                str(refusal) if refusal is not None else failed_evaluation_reason(e)
            ),
            weight=weight,
        )


def _log_composite_usage(
    *,
    parent: EvalTemplate,
    org,
    workspace,
    model: str | None,
    source: str,
    mapping: dict[str, Any],
    child_results: list[CompositeChildResult],
    aggregate_score: float | None,
    aggregate_pass: bool | None,
    summary: str | None,
    duration: float,
) -> str | None:
    """Create a zero-cost APICallLog for the composite parent template.

    This makes the composite visible on its usage page. Children already
    created their own logs (with billing) via ``run_eval_func``, so this
    record carries ``cost=0`` to avoid double-charging.
    """
    try:
        from sdk.utils.helpers import _get_api_call_type
        from tfc.constants.api_calls import APICallStatusChoices

        try:
            from ee.usage.models.usage import APICallLog, APICallType
        except ImportError:
            APICallLog = None
            APICallType = None

        api_call_type_name = _get_api_call_type(model)
        if APICallType is not None:
            api_call_type_obj = APICallType.objects.get(name=api_call_type_name)

        completed = sum(1 for cr in child_results if cr.status == "completed")
        failed = sum(1 for cr in child_results if cr.status == "failed")

        # Ensure all mapping values are JSON-serializable strings
        safe_mappings = {}
        for k, v in (mapping or {}).items():
            if isinstance(v, (dict, list)):
                safe_mappings[k] = v
            else:
                safe_mappings[k] = str(v)[:200]

        config_payload = {
            "composite": True,
            "source": source,
            "reference_id": str(parent.id),
            "aggregation_enabled": parent.aggregation_enabled,
            "aggregation_function": parent.aggregation_function,
            "mappings": safe_mappings,
            "output": {
                "output": aggregate_score,
                "aggregate_pass": aggregate_pass,
                "reason": summary or "",
            },
            "children": [
                {
                    "child_id": cr.child_id,
                    "child_name": cr.child_name,
                    "score": cr.score,
                    "status": cr.status,
                    "weight": cr.weight,
                    "output": (str(cr.output)[:200] if cr.output is not None else None),
                    "reason": (cr.reason or "")[:200],
                }
                for cr in child_results
            ],
            "total_children": len(child_results),
            "completed_children": completed,
            "failed_children": failed,
            "duration": duration,
        }

        # Stamp the parent composite's own version (children stamp theirs
        # inside run_eval_func).
        try:
            from model_hub.models.evals_metric import EvalTemplateVersion

            parent_version = EvalTemplateVersion.objects.get_default(parent)
            if parent_version:
                config_payload["version_id"] = str(parent_version.id)
                config_payload["version_number"] = parent_version.version_number
        except Exception:
            # stdlib logger here (not structlog) — no kwargs support.
            logger.warning(
                "version_tracking_failed path=composite_parent template_id=%s",
                parent.id,
                exc_info=True,
            )

        # A partial score is no result of an aggregated composite.
        incomplete = parent.aggregation_enabled and failed > 0
        status = (
            APICallStatusChoices.SUCCESS.value
            if completed > 0 and not incomplete
            else APICallStatusChoices.ERROR.value
        )

        # Pass dict directly — config is a JSONField, so Django handles
        # serialization. Using json.dumps() here would double-encode.
        if APICallLog is None:
            return None

        log_row = APICallLog.objects.create(
            api_call_type=api_call_type_obj,
            organization=org,
            workspace=workspace,
            cost=0,
            deducted_cost=0,
            status=status,
            config=config_payload,
            reference_id=str(parent.id),
            source=source,
            source_id=str(parent.id),
        )
        return str(log_row.log_id)
    except Exception:
        logger.exception("Failed to create composite-level APICallLog")
        return None


def execute_composite_children_sync(
    *,
    parent: EvalTemplate,
    child_links: list[CompositeEvalChild],
    mapping: dict[str, Any],
    config: dict[str, Any] | None,
    org,
    workspace=None,
    model: str | None = None,
    input_data_types: dict[str, str] | None = None,
    row_context: dict | None = None,
    span_context: dict | None = None,
    trace_context: dict | None = None,
    session_context: dict | None = None,
    call_context: dict | None = None,
    error_localizer: bool = False,
    source: str = "composite_eval",
    weight_overrides: dict[str, float] | None = None,
    agent_context_evidence: bool = True,
    usage_step: UsageStep | None = None,
    prepared_children: dict[str, tuple[EvalTemplate, Any]] | None = None,
    mapped_keys: Collection[str] = (),
    row_source: Callable[..., dict[str, Any]] | None = None,
) -> CompositeRunOutcome:
    """Run every child of a composite against shared inputs and aggregate.

    Responsibilities:
    - Execute children in `order` (`child_links` is assumed pre-sorted).
    - Apply per-binding weight overrides if provided.
    - Resolve each child's model as link `run_config` → link config → pinned
      version → child template → `model`. A composite has no model of its
      own, so `model` is a fallback for model-less children (system evals),
      not an override.
    - Enable the error localizer for a child from the composite-level
      `error_localizer` only. The child's own
      `run_config.error_localizer_enabled` is captured on the link but not
      honoured — see `PER_CHILD_ERROR_LOCALIZER_ENABLED`.
    - Aggregate only when `parent.aggregation_enabled`; otherwise return
      raw child results with a null aggregate. The per-child summary is
      built either way.
    - Defer pass/fail until a numeric aggregate is actually available, and
      never pass when a child failed: the score covers only the others.

    The caller is responsible for:
    - Filtering / validating children against `composite_child_axis` if the
      parent declares one. This helper trusts what it is handed.
    - Providing resolved (non-template) mapping values. For dataset-row
      callers that means inputs already pulled from cells.

    `agent_context_evidence` is handed to each child's agent evaluator (eval
    tasks pass False while AGENT_EVAL_CONTEXT_DIGEST_TASKS is off; see
    EvalRequest.agent_context_evidence).

    `mapped_keys` are the inputs that the caller mapped, also where `mapping`
    has no value for them (see `EvaluationRunner.map_fields`).

    `row_source` gives the whole row to each child that reads it, as its own run
    on that row does: without it such a child judged nothing and passed.
    """
    if (parent.config or {}).get("jury"):
        from model_hub.services.composite_jury import execute_jury

        return cast(
            CompositeRunOutcome,
            execute_jury(
                parent=parent,
                child_links=child_links,
                mapping=mapping,
                org=org,
                workspace=workspace,
                config=config or {},
                model=model,
                input_data_types=input_data_types or {},
                row_context=row_context,
                span_context=span_context,
                trace_context=trace_context,
                session_context=session_context,
                call_context=call_context,
                error_localizer=error_localizer,
                source=source,
                usage_step=usage_step,
                mapped_keys=mapped_keys,
                row_source=row_source,
            ),
        )

    from model_hub.services.eval_template_as_of import is_template_version_copy

    _start_time = time.time()
    weights = resolve_child_weights(child_links, weight_overrides)

    resolved_children: dict[str, tuple[EvalTemplate, Any]] = {}
    for link in child_links:
        child_key = str(link.child_id)
        if prepared_children is not None and child_key in prepared_children:
            effective_child, resolved_version = prepared_children[child_key]
        else:
            effective_child, resolved_version = prepare_composite_child(link, org=org)
        resolved_children[child_key] = (effective_child, resolved_version)

    child_results: list[CompositeChildResult] = []
    for link in child_links:
        child_key = str(link.child_id)
        effective_child, resolved_version = resolved_children[child_key]
        child_results.append(
            _execute_child(
                child_template=effective_child,
                resolved_version=resolved_version,
                link=link,
                weight=weights[child_key],
                mapping=mapping,
                config=config or {},
                model=model,
                org=org,
                workspace=workspace,
                input_data_types=input_data_types or {},
                row_context=row_context,
                span_context=span_context,
                trace_context=trace_context,
                session_context=session_context,
                call_context=call_context,
                error_localizer=error_localizer,
                source=source,
                agent_context_evidence=agent_context_evidence,
                usage_step=_child_usage_step(usage_step, link),
                mapped_keys=mapped_keys,
                row_source=row_source,
            )
        )

    aggregate_score: float | None = None
    aggregate_pass: bool | None = None
    summary: str | None = None

    if parent.aggregation_enabled:
        threshold_map: dict[str, float] = {}
        for link in child_links:
            child_key = str(link.child_id)
            effective_child, resolved_version = resolved_children[child_key]
            threshold_map[child_key] = resolve_pass_threshold(
                eval_template=effective_child,
                runtime_config=link.config or {},
                resolved_version=(
                    None
                    if is_template_version_copy(effective_child)
                    else resolved_version
                ),
            )
        scores_and_weights: list[tuple[float, float]] = []
        child_thresholds: list[float] = []
        for cr in child_results:
            if cr.status == "completed" and cr.score is not None:
                scores_and_weights.append((cr.score, cr.weight))
                child_thresholds.append(threshold_map.get(cr.child_id, 0.5))
            elif cr.status == "completed" and cr.score is None:
                logger.warning(
                    "Child %s completed but has no score — excluded from aggregation",
                    cr.child_name,
                )

        aggregate_score = aggregate_scores(
            scores_and_weights,
            parent.aggregation_function,
            child_thresholds=child_thresholds,
        )

        if aggregate_score is not None:
            parent_threshold = (
                parent.pass_threshold if parent.pass_threshold is not None else 0.5
            )
            aggregate_pass = determine_pass_fail(aggregate_score, parent_threshold)
            if any(cr.status == "failed" for cr in child_results):
                aggregate_pass = False

    # Built in both modes: with aggregation off there is no aggregate, and
    # every caller (tracer span/trace/session, dataset cell, external eval)
    # stores this summary as the composite's result in its place.
    summary = aggregate_summaries(child_results)

    # Error localizer dict is cheap to compute either way — it is consumed
    # regardless of aggregation mode so the UI can drill into failing
    # children.
    error_localizer_results = aggregate_error_localizers(child_results) or None

    # Create a composite-level APICallLog so the composite template's
    # usage page shows runs. Children already created their own logs via
    # `run_eval_func`; this one is zero-cost (tracking only, no billing).
    log_id = _log_composite_usage(
        parent=parent,
        org=org,
        workspace=workspace,
        model=model,
        source=source,
        mapping=mapping,
        child_results=child_results,
        aggregate_score=aggregate_score,
        aggregate_pass=aggregate_pass,
        summary=summary,
        duration=time.time() - _start_time,
    )

    return CompositeRunOutcome(
        child_results=child_results,
        aggregate_score=aggregate_score,
        aggregate_pass=aggregate_pass,
        summary=summary,
        error_localizer_results=error_localizer_results,
        log_id=log_id,
    )
