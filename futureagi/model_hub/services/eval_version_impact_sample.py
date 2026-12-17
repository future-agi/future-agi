"""Sampled evaluation of up to 20 stored outputs for eval-version impact preview."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

MAX_PREVIEW_SAMPLE_SIZE = 20
_ALLOWED_SAMPLE_STATUSES = frozenset({"assessed", "not_assessed", "error"})


def resolve_sample_size(
    sample_size: Any = None, *, run_sample: bool = False
) -> int | None:
    """Validate and bound the requested impact-preview sample size (1..20)."""
    if sample_size is None:
        return MAX_PREVIEW_SAMPLE_SIZE if run_sample else None
    if isinstance(sample_size, bool):
        raise ValueError(
            f"sample_size must be an integer between 1 and {MAX_PREVIEW_SAMPLE_SIZE}."
        )
    if isinstance(sample_size, str):
        if not sample_size.strip().isdigit():
            raise ValueError(
                f"sample_size must be an integer between 1 and {MAX_PREVIEW_SAMPLE_SIZE}."
            )
        parsed = int(sample_size.strip())
    elif isinstance(sample_size, int):
        parsed = sample_size
    else:
        raise ValueError(
            f"sample_size must be an integer between 1 and {MAX_PREVIEW_SAMPLE_SIZE}."
        )
    if not 1 <= parsed <= MAX_PREVIEW_SAMPLE_SIZE:
        raise ValueError(
            f"sample_size must be between 1 and {MAX_PREVIEW_SAMPLE_SIZE}."
        )
    return parsed


def _normalize_outcome(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {"status": "error", "value": None, "explanation": None}
    status = raw.get("status")
    if status not in _ALLOWED_SAMPLE_STATUSES:
        status = "error"
    value = raw.get("value")
    if status == "assessed":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            status = "not_assessed"
            value = None
        else:
            value = float(value)
    else:
        value = None
    explanation = raw.get("explanation")
    if not isinstance(explanation, str):
        explanation = None
    return {"status": status, "value": value, "explanation": explanation}


def evaluate_impact_sample(
    *,
    plan: Collection[tuple[str, int]],
    items: Mapping[tuple[str, int], Any],
    example_ids: Sequence[str],
    bindings: Mapping[str, Mapping[str, Any]],
    key: str,
    target_pin: Mapping[str, Any],
    target_version: Any,
    sample_size: int,
    evaluator: Callable[..., Mapping[str, Any]],
    score_assessor: Callable[[Any, Mapping[str, Any]], Mapping[str, Any]],
    score_passes: Callable[[Any, Mapping[str, Any]], bool | None],
) -> dict[str, Any]:
    """Run ``evaluator`` on up to 20 stored outputs and compute flip metrics."""
    effective_limit = resolve_sample_size(sample_size)
    assert effective_limit is not None
    row_numbers = {value: index + 1 for index, value in enumerate(example_ids)}
    sampled_scores: list[dict[str, Any]] = []
    flips: set[str] = set()
    fail_to_pass = 0
    pass_to_fail = 0
    kept = 0
    uncomputed = 0
    unassessed = 0

    for identity in sorted(plan):
        item = items.get(identity)
        if item is None:
            unassessed += 1
            continue
        score = score_assessor(item.score_refs, bindings)[key]
        if (
            item.status != "completed"
            or item.error is not None
            or score["status"] != "assessed"
        ):
            unassessed += 1
            continue
        if len(sampled_scores) >= effective_limit:
            uncomputed += 1
            continue

        raw_outcome = evaluator(
            item=item,
            identity=identity,
            target_version=target_version,
            target_pin=target_pin,
        )
        outcome = _normalize_outcome(raw_outcome)
        old_val = score["value"]
        old_pass = score["passed"]
        new_val = outcome["value"]
        new_pass = (
            score_passes(new_val, target_pin)
            if outcome["status"] == "assessed" and new_val is not None
            else None
        )
        flipped = False
        if outcome["status"] != "assessed" or old_pass is None or new_pass is None:
            uncomputed += 1
        else:
            kept += 1
            if old_pass != new_pass:
                flipped = True
                flips.add(identity[0])
                fail_to_pass += int(new_pass)
                pass_to_fail += int(not new_pass)

        sampled_scores.append(
            {
                "example_id": str(identity[0]),
                "trial_number": identity[1],
                "row_number": row_numbers[identity[0]],
                "old_score": float(old_val)
                if not isinstance(old_val, bool) and isinstance(old_val, (int, float))
                else None,
                "old_passed": old_pass,
                "new_score": new_val,
                "new_passed": new_pass,
                "flipped": flipped,
                "status": outcome["status"],
                "explanation": outcome["explanation"],
            }
        )

    return {
        "sampled_scores": sampled_scores,
        "sampled_cells": len(sampled_scores),
        "sample_limit": MAX_PREVIEW_SAMPLE_SIZE,
        "flips": sorted(flips),
        "fail_to_pass": fail_to_pass,
        "pass_to_fail": pass_to_fail,
        "kept": kept,
        "uncomputed": uncomputed,
        "unassessed": unassessed,
    }
