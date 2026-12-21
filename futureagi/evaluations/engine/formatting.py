"""
Eval result formatting.

Pure function that converts raw evaluator output into the final value
based on the template's output_type.

Extracted from EvaluationRunner.format_output() (eval_runner.py:1238).
This is the pure version — no dataset side effects (column/cell creation).
"""

import json
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


_CHOICE_VALUE_UNSET = object()


def format_eval_value(
    result_data,
    eval_template,
    choice_scores=_CHOICE_VALUE_UNSET,
    *,
    multi_choice=_CHOICE_VALUE_UNSET,
):
    """
    Convert raw eval result into the formatted output value.

    Args:
        result_data: Dict with keys: data, failure, reason, runtime, model,
                     metrics, metadata, output (output_type string)
        eval_template: EvalTemplate instance (needs config, choice_scores,
                      multi_choice, choices)
        choice_scores: The binding's effective label -> score map
                      (``resolve_choice_scores``); omitted uses the template's,
                      while explicit None/empty preserves a saved empty map.
        multi_choice: Selected live/saved metadata; omitted uses the template's.

    Returns:
        The formatted value — type depends on output_type:
          - Pass/Fail → "Passed" / "Failed" (str)
          - score → float (0-1)
          - numeric → float
          - reason → str
          - choices → {"score": float, "choice": str} or raw choice data
    """
    output_type = result_data.get("output")
    if choice_scores is _CHOICE_VALUE_UNSET:
        choice_scores = getattr(eval_template, "choice_scores", None)
    if multi_choice is _CHOICE_VALUE_UNSET:
        multi_choice = getattr(eval_template, "multi_choice", False)

    # If choice_scores exist, force choices processing
    if eval_template and choice_scores and output_type not in ("Pass/Fail",):
        output_type = "choices"

    value: Any = None

    if output_type == "Pass/Fail":
        metadata = result_data.get("metadata")
        if isinstance(metadata, str) and metadata.strip().startswith("{"):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                metadata = None
        if isinstance(metadata, dict) and str(
            metadata.get("status", "")
        ).strip().lower() in {"skipped", "na", "n/a", "not_applicable"}:
            return "N/A"
        data = result_data.get("data")
        eval_type_id = eval_template.config.get("eval_type_id", "")

        # Function evals return data as dict (input kwargs), use failure flag
        if isinstance(data, dict):
            value = "Passed" if not result_data.get("failure") else "Failed"
        elif eval_type_id == "DeterministicEvaluator":
            if not multi_choice:
                data = data if data else []
                value = data[0] if data else None
            else:
                value = data
        else:
            value = "Passed" if not result_data.get("failure") else "Failed"

    elif output_type == "score":
        metrics = result_data.get("metrics", [])
        if not metrics:
            value = None
        else:
            # Take first metric's value
            value = metrics[0].get("value") if metrics else None

    elif output_type == "numeric":
        metrics = result_data.get("metrics", [])
        if metrics:
            value = metrics[0].get("value")
        else:
            value = None

    elif output_type == "reason":
        value = result_data.get("reason")

    elif output_type == "choices":
        choice_result = result_data.get("data")

        # Extract choice from nested objects
        if isinstance(choice_result, dict):
            choice_result = (
                choice_result.get("result")
                or choice_result.get("choice")
                or next(iter(choice_result.values()), choice_result)
            )

        # Map choice string to numeric score via choice_scores
        from model_hub.utils.scoring import apply_choice_scores

        if eval_template and choice_scores and isinstance(choice_result, str):
            mapped = apply_choice_scores(choice_result, choice_scores)
            value = {
                "score": mapped if mapped is not None else 0.0,
                "choice": choice_result,
            }
        elif (
            eval_template
            and choice_scores
            and isinstance(choice_result, list)
            and choice_result
        ):
            if not multi_choice:
                first_choice = str(choice_result[0])
                mapped = apply_choice_scores(first_choice, choice_scores)
                value = {
                    "score": mapped if mapped is not None else 0.0,
                    "choice": first_choice,
                }
            else:
                seen_choices: set[str] = set()
                unique_choices = []
                for choice in choice_result:
                    norm = str(choice).strip().lower()
                    if norm in seen_choices:
                        continue
                    seen_choices.add(norm)
                    unique_choices.append(choice)
                # Multi-choice: mean of per-pick scores; unknown labels skipped.
                picked_scores = [
                    s
                    for s in (
                        apply_choice_scores(str(c), choice_scores)
                        for c in unique_choices
                    )
                    if s is not None
                ]
                mean = sum(picked_scores) / len(picked_scores) if picked_scores else 0.0
                value = {
                    "score": mean,
                    "choices": unique_choices,
                }
        else:
            value = choice_result

    return value


class MissingEvalResult(ValueError):
    """The evaluator did not return a result that can be formatted."""


def extract_raw_result(eval_result, eval_template):
    """
    Extract the standard response dict from a raw evaluator result.

    All evaluators return an object with eval_results[0] containing the
    actual data. This normalizes it into the standard dict used everywhere.

    Some evaluators wrap the first result in an extra list (``[[{...}]]``).
    Raise MissingEvalResult rather than formatting an absent verdict as a pass.

    Args:
        eval_result: The raw return value from eval_instance.run()
        eval_template: EvalTemplate for output_type lookup

    Returns:
        Dict with keys: data, failure, reason, runtime, model, metrics,
                       metadata, cost, token_usage, output
    """
    from collections.abc import Mapping

    eval_results = getattr(eval_result, "eval_results", None)
    first = (
        eval_results[0]
        if isinstance(eval_results, list | tuple) and eval_results
        else None
    )
    if isinstance(first, list):
        first = first[0] if first else None
    # False and zero are valid grades. Runtime or metadata alone isn't a grade.
    if not isinstance(first, Mapping) or not any(
        first.get(key) not in (None, "", [], {})
        for key in ("failure", "data", "metrics", "reason")
    ):
        raise MissingEvalResult("The evaluator returned no result.")
    template_config = getattr(eval_template, "config", None) or {}
    return {
        "data": first.get("data"),
        "failure": first.get("failure"),
        "reason": first.get("reason"),
        "runtime": first.get("runtime"),
        "model": first.get("model"),
        "metrics": first.get("metrics"),
        "metadata": first.get("metadata"),
        "cost": first.get("cost"),
        "token_usage": first.get("token_usage"),
        "output": template_config.get("output", "score"),
    }
