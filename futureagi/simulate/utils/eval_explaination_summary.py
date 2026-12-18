from typing import Any

from tfc.ee_stub import _ee_stub

try:
    from ee.agenthub.explanation_agent.exp_agent import (
        ExplanationAgent,
    )
except ImportError:
    ExplanationAgent = _ee_stub("ExplanationAgent")
from simulate.models import CallExecution, SimulateEvalConfig
from simulate.utils.verdicts import is_sealed_verdict

_CALL_EXECUTION_CHUNK_SIZE = 200
_MAX_EXPLANATIONS_PER_CONFIG = 200
_MAX_REASON_CHARS = 1_000
_MAX_TOTAL_REASON_CHARS_PER_CONFIG = 60_000


def _truncate_reason(reason: Any) -> str:
    text = (
        reason if isinstance(reason, str) else ("" if reason is None else str(reason))
    )
    if len(text) > _MAX_REASON_CHARS:
        return text[:_MAX_REASON_CHARS]
    return text


def _bound_explanations(
    explanations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Bound explanation count and total reason characters passed to the model."""
    bounded: list[dict[str, Any]] = []
    total_chars = 0
    for item in explanations:
        if len(bounded) >= _MAX_EXPLANATIONS_PER_CONFIG:
            break
        text = _truncate_reason(item.get("text", ""))
        if bounded and total_chars + len(text) > _MAX_TOTAL_REASON_CHARS_PER_CONFIG:
            break
        bounded.append({**item, "text": text})
        total_chars += len(text)
    return bounded


def _get_cluster_dict_by_eval(run_test, execution_id):
    """Get evaluation explanation summary for a run test"""
    eval_configs = _get_eval_configs(run_test)
    call_executions = _get_filtered_call_executions(run_test, execution_id)

    eval_data = _collect_eval_data_by_call_execution(eval_configs, call_executions)
    cluster_dict_by_eval = _generate_cluster_dict_by_eval(eval_data)

    return cluster_dict_by_eval


def _generate_cluster_dict_by_eval(eval_reasons_by_config):
    """
    Generate cluster dictionary using ExplanationAgent's new format.

    Returns:
        Dict[str, List]: Dictionary mapping eval name / config to a single list of clusters
    """
    if not eval_reasons_by_config:
        return {}

    explanation_agent = ExplanationAgent()
    cluster_dict_by_eval = {}
    per_config: dict[str, Any] = {}

    for call_exec_id, evals_for_call in eval_reasons_by_config.items():
        for data in evals_for_call.values():
            eval_template_name = data["eval_template_name"]
            eval_template_criteria = data["eval_template_criteria"]
            eval_config_id = data["eval_config_id"]
            eval_template_id = data["eval_template_id"]

            # Group by config id: two configs may share a name.
            if eval_config_id not in per_config:
                per_config[eval_config_id] = {
                    "eval_template_name": eval_template_name,
                    "eval_template_criteria": eval_template_criteria,
                    "eval_config_id": eval_config_id,
                    "eval_template_id": eval_template_id,
                    "config_name": data["config_name"],
                    "explanations": [],
                }

            per_config[eval_config_id]["explanations"].append(
                {
                    "id": call_exec_id,
                    "call_execution_id": call_exec_id,
                    "text": data.get("eval_reason", ""),
                    "value": data.get("eval_value"),
                }
            )

    name_counts: dict[str, int] = {}
    for config_data in per_config.values():
        name_counts[config_data["config_name"]] = (
            name_counts.get(config_data["config_name"], 0) + 1
        )

    for config_data in per_config.values():
        config_name = config_data["config_name"]
        explanations = _bound_explanations(config_data["explanations"])
        eval_name = config_data["eval_template_name"]
        eval_criteria = config_data["eval_template_criteria"]
        eval_values = [e.get("value") for e in explanations]

        result = explanation_agent.evaluate(
            explanation=explanations,
            eval_name=eval_name,
            eval_criteria=eval_criteria,
            eval_values=eval_values,
        )

        if not result:
            continue

        if isinstance(result, list):
            clusters = result
        else:
            clusters = (result.get("failure_clusters", []) or []) + (
                result.get("success_clusters", []) or []
            )

        eval_config_id = config_data["eval_config_id"]
        eval_template_id = config_data["eval_template_id"]

        for cluster in clusters:
            cluster["eval_config_id"] = eval_config_id
            cluster["eval_template_id"] = eval_template_id
            cluster["eval_name"] = eval_name

        # Only colliding names get a suffix, so unique names keep their key.
        output_key = config_name
        if name_counts[config_name] > 1:
            output_key = f"{config_name} ({eval_config_id[:8]})"

        cluster_dict_by_eval[output_key] = clusters

    return cluster_dict_by_eval


def _get_eval_configs(run_test):
    """Get all active eval configs for a run test"""
    return SimulateEvalConfig.objects.filter(
        run_test=run_test, deleted=False
    ).select_related("eval_template")


def _get_filtered_call_executions(run_test, execution_id):
    """Get completed call executions with eval outputs, projected to required fields."""
    base_query = {
        "test_execution__run_test": run_test,
        "status": "completed",
        "eval_outputs__isnull": False,
    }

    if execution_id is not None:
        base_query["test_execution"] = execution_id

    return (
        CallExecution.objects.filter(**base_query)
        .exclude(eval_outputs={})
        .only("id", "eval_outputs")
        .order_by("id")
    )


def _prepare_eval_config_specs(eval_configs) -> list[dict[str, Any]]:
    """Precompute per-config template metadata once before streaming calls."""
    specs: list[dict[str, Any]] = []
    for eval_config in eval_configs:
        if not eval_config.eval_template:
            continue

        eval_config_id = str(eval_config.id)
        eval_template = eval_config.eval_template
        eval_template_config = eval_template.config or {}

        eval_template_output = (
            eval_template_config.get("output")
            if isinstance(eval_template_config, dict)
            else None
        )
        eval_template_eval_type_id = (
            eval_template_config.get("eval_type_id")
            if isinstance(eval_template_config, dict)
            else None
        )
        reverse_output = (
            bool(eval_template_config.get("reverse_output", False))
            if isinstance(eval_template_config, dict)
            else False
        )

        # Optional score hints for "score" evals (when available).
        failure_threshold = None
        score_range_hint = None

        if isinstance(eval_template_config, dict) and eval_template_output == "score":
            cfg_block = eval_template_config.get("config")
            if isinstance(cfg_block, dict):
                raw_failure_threshold = cfg_block.get("failure_threshold")
                if isinstance(raw_failure_threshold, (int, float)):
                    failure_threshold = float(raw_failure_threshold)

            if eval_template_eval_type_id == "DeterministicEvaluator":
                # DeterministicEvaluator defaults to 0.0..1.0 scoring when no choices are
                # provided; if choices exist and are numeric, prefer that range.
                raw_choices = getattr(eval_template, "choices", None)
                if isinstance(raw_choices, list) and raw_choices:
                    numeric_choices = []
                    for c in raw_choices:
                        try:
                            numeric_choices.append(float(c))
                        except (TypeError, ValueError):
                            numeric_choices = []
                            break
                    if numeric_choices:
                        score_range_hint = {
                            "min": min(numeric_choices),
                            "max": max(numeric_choices),
                        }
                if score_range_hint is None:
                    score_range_hint = {"min": 0.0, "max": 1.0}

                # If no explicit failure_threshold is provided, default to a mid-point
                # threshold for the inferred score range.
                if failure_threshold is None:
                    try:
                        range_min = float(score_range_hint.get("min"))  # type: ignore[union-attr]
                        range_max = float(score_range_hint.get("max"))  # type: ignore[union-attr]
                    except (TypeError, ValueError, AttributeError):
                        range_min = 0.0
                        range_max = 1.0
                    failure_threshold = (range_min + range_max) / 2.0

        specs.append(
            {
                "eval_config_id": eval_config_id,
                "eval_template_id": str(eval_template.id),
                "eval_template_name": str(eval_template.name),
                "eval_template_criteria": str(eval_template.criteria),
                "config_name": eval_config.name,
                "eval_template_output": eval_template_output,
                "eval_template_eval_type_id": eval_template_eval_type_id,
                "eval_template_reverse_output": reverse_output,
                "eval_template_failure_threshold": failure_threshold,
                "eval_template_score_range_hint": score_range_hint,
            }
        )
    return specs


def _collect_eval_data_by_call_execution(eval_configs, call_executions):
    """Collect bounded evaluation reasons in a single streamed pass over calls."""
    specs = _prepare_eval_config_specs(eval_configs)
    if not specs:
        return {}

    eval_data_by_call_execution: dict[Any, Any] = {}
    counts_by_config: dict[str, int] = {spec["eval_config_id"]: 0 for spec in specs}
    chars_by_config: dict[str, int] = {spec["eval_config_id"]: 0 for spec in specs}
    saturated_configs: set[str] = set()

    call_iter = (
        call_executions.iterator(chunk_size=_CALL_EXECUTION_CHUNK_SIZE)
        if hasattr(call_executions, "iterator")
        else call_executions
    )

    for call_execution in call_iter:
        if len(saturated_configs) == len(specs):
            break
        eval_outputs = getattr(call_execution, "eval_outputs", None)
        if not eval_outputs or not isinstance(eval_outputs, dict):
            continue

        call_exec_id = str(call_execution.id)
        for spec in specs:
            eval_config_id = spec["eval_config_id"]
            if eval_config_id in saturated_configs:
                continue

            eval_data = eval_outputs.get(eval_config_id)
            if not eval_data or not is_sealed_verdict(eval_data):
                continue
            if eval_data.get("error"):
                continue

            reason = _truncate_reason(eval_data.get("reason", ""))
            current_count = counts_by_config[eval_config_id]
            current_chars = chars_by_config[eval_config_id]
            if current_count >= _MAX_EXPLANATIONS_PER_CONFIG or (
                current_count > 0
                and current_chars + len(reason) > _MAX_TOTAL_REASON_CHARS_PER_CONFIG
            ):
                saturated_configs.add(eval_config_id)
                continue

            if call_exec_id not in eval_data_by_call_execution:
                eval_data_by_call_execution[call_exec_id] = {}

            eval_data_by_call_execution[call_exec_id][eval_config_id] = {
                "eval_reason": reason,
                "eval_value": eval_data.get("output"),
                "eval_template_id": spec["eval_template_id"],
                "eval_template_name": spec["eval_template_name"],
                "eval_template_criteria": spec["eval_template_criteria"],
                "eval_config_id": eval_config_id,
                "config_name": spec["config_name"],
                "eval_template_output": spec["eval_template_output"],
                "eval_template_eval_type_id": spec["eval_template_eval_type_id"],
                "eval_template_reverse_output": spec["eval_template_reverse_output"],
                "eval_template_failure_threshold": spec[
                    "eval_template_failure_threshold"
                ],
                "eval_template_score_range_hint": spec[
                    "eval_template_score_range_hint"
                ],
            }
            counts_by_config[eval_config_id] = current_count + 1
            chars_by_config[eval_config_id] = current_chars + len(reason)
            if counts_by_config[eval_config_id] >= _MAX_EXPLANATIONS_PER_CONFIG:
                saturated_configs.add(eval_config_id)

    return eval_data_by_call_execution
