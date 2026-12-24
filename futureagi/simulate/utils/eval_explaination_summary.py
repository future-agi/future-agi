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

# Stream narrow (id, eval_outputs) rows without caching wide JSONB columns in memory.
CALL_EXECUTION_ITERATOR_CHUNK_SIZE = 500
# Per-config stop for a runaway run, to protect worker memory. The summary covers the
# whole run, so keep it far above real run sizes. It does not limit the model's
# context: the agent clusters the reasons and sends the model 10 examples per cluster.
MAX_REASONS_PER_EVAL_CONFIG = 10_000
MAX_REASON_CHARS_PER_EVAL_CONFIG = 10_000_000
MAX_SINGLE_REASON_CHARS = 2_000


def _truncate_reason(text: Any, max_chars: int) -> str:
    if not text:
        return ""
    value = str(text)
    if len(value) <= max_chars:
        return value
    return value[:max_chars]


def _bound_explanations(
    explanations: list[dict[str, Any]],
    *,
    max_reasons: int = MAX_REASONS_PER_EVAL_CONFIG,
    max_chars: int = MAX_REASON_CHARS_PER_EVAL_CONFIG,
    max_single_chars: int = MAX_SINGLE_REASON_CHARS,
) -> list[dict[str, Any]]:
    """Return a deterministically bounded slice of explanations within count and char caps."""
    bounded: list[dict[str, Any]] = []
    total_chars = 0
    for item in explanations:
        if len(bounded) >= max_reasons:
            break
        remaining = max_chars - total_chars
        if remaining <= 0:
            break
        raw_text = item.get("text", "")
        text = _truncate_reason(raw_text, min(max_single_chars, remaining))
        total_chars += len(text)
        if text == raw_text:
            bounded.append(item)
        else:
            bounded.append({**item, "text": text})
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
        eval_values = [e["value"] for e in explanations]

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
    """Stream completed call executions projecting only id and eval_outputs."""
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
        .iterator(chunk_size=CALL_EXECUTION_ITERATOR_CHUNK_SIZE)
    )


def _prepare_eval_config_metadata(eval_configs) -> list[dict[str, Any]]:
    """Precompute template metadata once per config before streaming call executions."""
    prepared: list[dict[str, Any]] = []
    for eval_config in eval_configs:
        # Skip if eval_template is missing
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

        prepared.append(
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
    return prepared


def _collect_eval_data_by_call_execution(eval_configs, call_executions):
    """Collect bounded evaluation reasons grouped by call execution id in a single pass."""
    prepared_configs = _prepare_eval_config_metadata(eval_configs)
    if not prepared_configs:
        return {}

    eval_data_by_call_execution: dict[Any, Any] = {}
    kept_counts: dict[str, int] = {cfg["eval_config_id"]: 0 for cfg in prepared_configs}
    kept_chars: dict[str, int] = {cfg["eval_config_id"]: 0 for cfg in prepared_configs}

    for call_execution in call_executions:
        if isinstance(call_execution, tuple) and len(call_execution) == 2:
            raw_call_id, eval_outputs = call_execution
        else:
            raw_call_id = call_execution.id
            eval_outputs = call_execution.eval_outputs

        if not eval_outputs or not isinstance(eval_outputs, dict):
            continue

        call_exec_id = str(raw_call_id)
        all_saturated = True
        for cfg in prepared_configs:
            eval_config_id = cfg["eval_config_id"]
            if (
                kept_counts[eval_config_id] >= MAX_REASONS_PER_EVAL_CONFIG
                or kept_chars[eval_config_id] >= MAX_REASON_CHARS_PER_EVAL_CONFIG
            ):
                continue
            all_saturated = False

            eval_data = eval_outputs.get(eval_config_id)
            if not eval_data:
                continue
            # Timed-out, skipped, failed and pending rows are not verdicts.
            if not is_sealed_verdict(eval_data):
                continue
            if eval_data.get("error"):
                continue

            remaining_chars = (
                MAX_REASON_CHARS_PER_EVAL_CONFIG - kept_chars[eval_config_id]
            )
            reason = _truncate_reason(
                eval_data.get("reason", ""),
                min(MAX_SINGLE_REASON_CHARS, remaining_chars),
            )
            kept_counts[eval_config_id] += 1
            kept_chars[eval_config_id] += len(reason)

            if call_exec_id not in eval_data_by_call_execution:
                eval_data_by_call_execution[call_exec_id] = {}

            eval_data_by_call_execution[call_exec_id][eval_config_id] = {
                "eval_reason": reason,
                "eval_value": eval_data.get("output"),
                "eval_template_id": cfg["eval_template_id"],
                "eval_template_name": cfg["eval_template_name"],
                "eval_template_criteria": cfg["eval_template_criteria"],
                "eval_config_id": eval_config_id,
                "config_name": cfg["config_name"],
                "eval_template_output": cfg["eval_template_output"],
                "eval_template_eval_type_id": cfg["eval_template_eval_type_id"],
                "eval_template_reverse_output": cfg["eval_template_reverse_output"],
                "eval_template_failure_threshold": cfg[
                    "eval_template_failure_threshold"
                ],
                "eval_template_score_range_hint": cfg["eval_template_score_range_hint"],
            }

        if all_saturated:
            break

    return eval_data_by_call_execution
