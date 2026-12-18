"""Pure agreement maths between a grader (judge) and human labels.

Shared by the judge-agreement report for dataset and experiment eval cells and
by run grader calibration in Simulate. Every function takes ``(judge, human)``
label pairs and touches no database.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from typing import TypedDict

Pair = tuple[str, str]


def agreement_rate(pairs: Sequence[Pair]) -> float | None:
    """Share of pairs where judge and human gave the same label; None for no pairs."""
    if not pairs:
        return None
    hits = sum(1 for judge, human in pairs if judge == human)
    return hits / len(pairs)


def cohens_kappa(
    pairs: Sequence[Pair], categories: Iterable[str] | None = None
) -> float | None:
    """Cohen's kappa for two raters: (p_o - p_e) / (1 - p_e).

    p_o is the observed agreement and p_e the agreement expected by chance from
    each rater's own label frequencies. None for no pairs, or when p_e is 1
    (both raters gave one and the same label every time, so kappa is undefined).
    """
    total = len(pairs)
    if not total:
        return None
    observed = agreement_rate(pairs)
    if observed is None:
        return None
    judge_counts = Counter(judge for judge, _ in pairs)
    human_counts = Counter(human for _, human in pairs)
    labels = list(categories or sorted(set(judge_counts) | set(human_counts)))
    expected = sum(judge_counts[c] * human_counts[c] for c in labels) / total**2
    if expected >= 1:
        return None
    return (observed - expected) / (1 - expected)


def majority_baseline(pairs: Sequence[Pair]) -> tuple[str | None, float | None]:
    """The constant-answer baseline: always answer the humans' most common label.

    Returns that label and the agreement it would reach. Ties go to the label
    that sorts first, so the result is stable.
    """
    if not pairs:
        return None, None
    counts = Counter(human for _, human in pairs)
    label = min(counts, key=lambda name: (-counts[name], name))
    return label, counts[label] / len(pairs)


class AgreementSummary(TypedDict):
    labelled: int
    agreement_rate: float | None
    cohens_kappa: float | None
    baseline_label: str | None
    baseline_rate: float | None


def _rounded(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def agreement_summary(
    pairs: Sequence[Pair],
    categories: Iterable[str] | None = None,
    digits: int = 4,
) -> AgreementSummary:
    """Labelled count, agreement rate, Cohen's kappa and the constant-answer baseline."""
    label, baseline = majority_baseline(pairs)
    return {
        "labelled": len(pairs),
        "agreement_rate": _rounded(agreement_rate(pairs), digits),
        "cohens_kappa": _rounded(cohens_kappa(pairs, categories), digits),
        "baseline_label": label,
        "baseline_rate": _rounded(baseline, digits),
    }
