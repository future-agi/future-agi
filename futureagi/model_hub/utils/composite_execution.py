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
from dataclasses import dataclass, field
from typing import Any

from evaluations.engine.instance import resolve_pass_threshold

try:
    from evaluations.usage_step import UsageStep, log_unreadable_step
except ImportError:
    from model_hub._compat.eval_usage_step import UsageStep, log_unreadable_step
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from model_hub.types import CompositeChildResult
from model_hub.utils.composite_aggregation import (
    aggregate_error_localizers,
    aggregate_scores,
    aggregate_summaries,
)
from model_hub.utils.eval_call_context_cleaning import without_call_context_urls
from model_hub.utils.scoring import determine_pass_fail, score_eval_output
from tfc.utils.evaluation_denials import EvaluationDenied

_UNSET = object()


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


logger = logging.getLogger(__name__)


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


def _link_config(link: CompositeEvalChild) -> dict[str, Any]:
    """The link's own config; a link that carries none has an empty one."""
    return getattr(link, "config", None) or {}


def _link_run_config(link: CompositeEvalChild) -> dict[str, Any]:
    run_config = _link_config(link).get("run_config") or {}
    return run_config if isinstance(run_config, dict) else {}


def live_pinned_version(link: CompositeEvalChild):
    """The link's pinned version, or None when it pins nothing or the
    pinned version was deleted (a deleted pin runs the live template)."""
    version = link.pinned_version
    if version is None or getattr(version, "deleted", False):
        return None
    return version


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
    usage_step: UsageStep | None = None,
    resolved_version: Any = _UNSET,
) -> CompositeChildResult:
    """Run a single child eval and return a normalized result row.

    Any per-child failure is caught and returned as a `failed` result so
    the composite as a whole keeps running across the remaining children.
    `usage_step` is the step this child evaluates; its usage events are keyed
    to it, so a child a worker runs again is billed once.
    """
    from model_hub.views.utils.evals import run_eval_func

    try:
        runtime_config, effective_model = resolve_child_binding(
            link, config, model, child_template=child_template
        )
        pinned = _live_pinned_version(link)
        effective_resolved_version = (
            pinned if resolved_version is _UNSET else resolved_version
        )
        pinned_number = (
            effective_resolved_version.version_number
            if effective_resolved_version is not None
            else None
        )
        # A link (or jury seat) that names its own model keeps it.
        link_chose_model = bool(
            _link_run_config(link).get("model") or _link_config(link).get("model")
        )
        # Composites do not support per-child error localization overrides:
        # a child link's run_config must not create and bill an error-localizer
        # task the caller did not enable on the composite.
        effective_error_localizer = bool(error_localizer)

        result = run_eval_func(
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
            # Stamp the pre-resolved child version (version copy default or
            # live/off-mode pin) so workers never need an extra version lookup.
            resolved_version=effective_resolved_version,
            # The engine runs the pinned version's prompt and criteria. A
            # link's own model stays, so a jury seat keeps its judge;
            # otherwise the pinned version's model runs.
            version_number=pinned_number,
            keep_selected_model=pinned_number is not None and link_chose_model,
            usage_step=usage_step,
        )

        # None: unscoreable children fall through to the exclusion branch below.
        score: float | None = score_eval_output(
            result.get("output"), child_template, default_score=None
        )

        return CompositeChildResult(
            child_id=str(child_template.id),
            child_name=child_template.name,
            order=link.order,
            score=score,
            output=result.get("output"),
            reason=result.get("reason"),
            output_type=result.get("output_type"),
            status="completed",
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

        status = (
            APICallStatusChoices.SUCCESS.value
            if completed > 0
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
    usage_step: UsageStep | None = None,
    prepared_children: dict[str, tuple[EvalTemplate, Any]] | None = None,
) -> CompositeRunOutcome:
    """Run every child of a composite against shared inputs and aggregate.

    Responsibilities:
    - Execute children in `order` (`child_links` is assumed pre-sorted).
    - Apply per-binding weight overrides if provided.
    - Resolve each child's model as link `run_config` → link config → pinned
      version → child template → `model`. A composite has no model of its
      own, so `model` is a fallback for model-less children (system evals),
      not an override.
    - Enable the error localizer for a child only when the composite-level
      `error_localizer` is on.
    - Aggregate only when `parent.aggregation_enabled`; otherwise return
      raw child results with a null aggregate. The per-child summary is
      built either way.
    - Defer pass/fail until a numeric aggregate is actually available.
    - Key each child's usage events to `usage_step`, the step the composite
      evaluates (``evaluated``, ``run`` and ``evaluator``), and the child, so a
      composite a worker runs again bills each child once. A jury keys each
      seat's run of a child to the seat and its step as well. Without a step,
      every child run is its own event.

    The caller is responsible for:
    - Filtering / validating children against `composite_child_axis` if the
      parent declares one. This helper trusts what it is handed.
    - Providing resolved (non-template) mapping values. For dataset-row
      callers that means inputs already pulled from cells.
    """
    from model_hub.services.eval_template_as_of import is_template_version_copy

    if (parent.config or {}).get("jury"):
        from model_hub.services.composite_jury import execute_jury

        # A jury runs a seat's child once per step, and seats can share a
        # child, so each run is keyed to its seat and step: every run is its
        # own usage event, and a retried jury bills each run once.
        return execute_jury(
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
        )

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
                usage_step=_child_usage_step(usage_step, link),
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
