"""Pure helpers for the read-only judge-vs-human agreement report (TH-8704)."""

import ast
import json
import math
from collections import Counter, defaultdict
from typing import TypedDict

from model_hub.utils.annotation_queue_helpers import _normalize_value
from model_hub.utils.scoring import determine_pass_fail, extract_eval_value

PASS_FAIL_LABELS = ("pass", "fail")
_PASS_TOKENS = frozenset({"passed", "pass", "true", "yes"})
_FAIL_TOKENS = frozenset({"failed", "fail", "false", "no"})


def parse_cell_value(raw):
    """Parse a stored value: json.loads, then ast.literal_eval, else the text."""
    if not isinstance(raw, str):
        return raw
    text = raw.strip()
    for loader in (json.loads, ast.literal_eval):
        try:
            return loader(text)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            continue
    return text


def _to_label(raw, kind, threshold):
    """Map a stored value to a comparable label, or None when it cannot be read.

    kind is one of pass_fail, score, choice, multi_choice.
    """
    value = parse_cell_value(raw)
    if isinstance(value, dict):
        is_choice = kind in ("choice", "multi_choice")
        if is_choice and value.get("choice") is not None:
            value = value["choice"]
        elif is_choice and value.get("choices") is not None:
            value = value["choices"]
        else:
            value = extract_eval_value(value)
    if value is None or isinstance(value, dict):
        return None
    if kind in ("pass_fail", "score"):
        token = str(value).strip().lower()
        if token in _PASS_TOKENS:
            return "pass"
        if token in _FAIL_TOKENS:
            return "fail"
        if kind == "pass_fail":
            return None
        try:
            score = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(score):
            return None
        # Same 0-1 clamp as scoring.normalize_score for percentage outputs.
        score = min(1.0, max(0.0, score))
        return "pass" if determine_pass_fail(score, threshold) else "fail"
    items = value if isinstance(value, list) else [value]
    labels = sorted(str(item).strip() for item in items if item is not None)
    labels = [label for label in labels if label]
    if not labels:
        return None
    if kind == "multi_choice":
        return _normalize_value(labels)
    return labels[0] if len(labels) == 1 else None


def normalize_judge(raw, kind, threshold=0.5):
    """Judge side: a Cell.value such as "Passed", 0.8 or '["A"]'."""
    return _to_label(raw, kind, threshold)


def normalize_human(raw, kind, threshold=0.5):
    """Human side: a Feedback.value such as "passed", "failed" or "A"."""
    return _to_label(raw, kind, threshold)


class _ConfusionResult(TypedDict):
    n: int
    accuracy: float | None
    cohens_kappa: float | None
    categories: list[str]
    confusion: list[list[int]]


def confusion(pairs, categories=None, detail=True) -> _ConfusionResult:
    """Accuracy, Cohen's kappa and confusion grid for (judge, human) pairs.

    Rows of the grid are judge labels, columns are human labels. Kappa is None
    when expected agreement is 1. With detail=False only n and accuracy are set
    (exact-set match for multi-choice).
    """
    total = len(pairs)
    out: _ConfusionResult = {
        "n": total,
        "accuracy": None,
        "cohens_kappa": None,
        "categories": [],
        "confusion": [],
    }
    if not total:
        return out
    hits = sum(1 for judge, human in pairs if judge == human)
    out["accuracy"] = round(hits / total, 4)
    if not detail:
        return out
    judge_counts = Counter(judge for judge, _ in pairs)
    human_counts = Counter(human for _, human in pairs)
    labels = list(categories or sorted(set(judge_counts) | set(human_counts)))
    expected = sum(judge_counts[c] * human_counts[c] for c in labels) / total**2
    if expected < 1:
        out["cohens_kappa"] = round((hits / total - expected) / (1 - expected), 4)
    grid = Counter(pairs)
    out["categories"] = labels
    out["confusion"] = [[grid[(row, col)] for col in labels] for row in labels]
    return out


def slice_pairs(rows, key, categories=None, detail=True):
    """Group rows (dicts with judge, human and the slice key) and score each."""
    groups: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for row in rows:
        groups[row[key]].append((row["judge"], row["human"]))
    slices = []
    for name in sorted(groups):
        stats = confusion(groups[name], categories, detail)
        slices.append(
            {
                "key": name,
                "n": stats["n"],
                "accuracy": stats["accuracy"],
                "cohens_kappa": stats["cohens_kappa"],
            }
        )
    return slices
