"""The arithmetic behind the Annotation scores page. Pure functions, no reads.

Two questions the page answers in words are decided here: whether a change
against the period before can be told from chance, and whether the people who
scored the same thing agree more than chance would have them.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Hashable, Iterable, Sequence
from typing import Any

# Two-sided 99 %. The page tests every score of a project at once, so the usual
# 95 % would call one in twenty unchanged scores changed.
CLEAR_Z = 2.576
# Below this many answers in either period a change is never called clear.
MIN_ANSWERS_TO_COMPARE = 20
# The normal approximation of a share needs this many expected answers of each
# kind in each period.
MIN_EXPECTED = 5


def finite(number: float | None) -> float | None:
    return number if number is not None and math.isfinite(number) else None


def share_change(
    now_hits: int, now_n: int, before_hits: int, before_n: int
) -> dict[str, Any] | None:
    """The difference of two shares, and whether chance alone would explain it."""
    if not now_n or not before_n:
        return None
    delta = now_hits / now_n - before_hits / before_n
    pooled = (now_hits + before_hits) / (now_n + before_n)
    smaller = min(now_n, before_n)
    clear = False
    if (
        smaller >= MIN_ANSWERS_TO_COMPARE
        and smaller * min(pooled, 1 - pooled) >= MIN_EXPECTED
    ):
        error = math.sqrt(pooled * (1 - pooled) * (1 / now_n + 1 / before_n))
        clear = abs(delta) >= CLEAR_Z * error
    return {"delta": delta, "clear": clear}


def moments(counts: Iterable[tuple[float, int]]) -> dict[str, float | int | None]:
    """n, mean and sample variance of ``(value, how many)`` pairs. The mean or
    the variance is None where it does not fit a float."""
    pairs = [(value, count) for value, count in counts if count]
    n = sum(count for _, count in pairs)
    if not n:
        return {"n": 0, "mean": None, "variance": None}
    try:
        mean = finite(math.fsum(value * count for value, count in pairs) / n)
    except OverflowError:
        mean = None
    variance = None
    if mean is not None and n > 1:
        try:
            variance = finite(
                math.fsum(
                    (value - mean) * (value - mean) * count for value, count in pairs
                )
                / (n - 1)
            )
        except (OverflowError, ValueError):
            variance = None
    return {"n": n, "mean": mean, "variance": variance}


def mean_change(now: dict[str, Any], before: dict[str, Any]) -> dict[str, Any] | None:
    """The difference of two means (``moments``), and whether chance alone
    would explain it."""
    if now["mean"] is None or before["mean"] is None:
        return None
    delta = finite(now["mean"] - before["mean"])
    if delta is None:
        return None
    clear = False
    if (
        min(now["n"], before["n"]) >= MIN_ANSWERS_TO_COMPARE
        and now["variance"] is not None
        and before["variance"] is not None
    ):
        error = math.sqrt(now["variance"] / now["n"] + before["variance"] / before["n"])
        clear = delta != 0 and abs(delta) >= CLEAR_Z * error
    return {"delta": delta, "clear": clear}


def _expected_all_same(counts: Sequence[int], answers: int) -> float:
    """The chance that ``answers`` answers drawn without replacement from a
    pool with these counts are all the same."""
    total = sum(counts)
    chance = 0.0
    for count in counts:
        if count < answers:
            continue
        product = 1.0
        for step in range(answers):
            product *= (count - step) / (total - step)
        chance += product
    return chance


def mean_gap(values: Sequence[float]) -> float | None:
    """The mean distance between two different members of ``values``."""
    n = len(values)
    if n < 2:
        return None
    # Sorted, member i is the larger of a pair i times and the smaller n-1-i.
    total = math.fsum(
        value * (2 * index - n + 1) for index, value in enumerate(sorted(values))
    )
    return finite(total / (n * (n - 1) / 2))


def _disagreement(values: Sequence[Any], numeric: bool) -> float:
    """The sum over ordered pairs of how far two answers are apart: squared
    distance for numbers, 0 or 1 for categories."""
    n = len(values)
    if numeric:
        total = math.fsum(values)
        return max(0.0, 2 * (n * math.fsum(v * v for v in values) - total * total))
    return n * n - sum(count * count for count in Counter(values).values())


def reviewer_agreement(
    groups: Sequence[Sequence[Hashable | float]], *, numeric: bool
) -> dict[str, Any]:
    """How the people who scored the same things agree.

    ``groups`` holds, for each thing at least two people scored, one answer per
    person. Returns the number of things on which all of them gave the same
    answer (``agreed``), the number that would be the same if the same answers
    were dealt out at random (``expected``), Krippendorff's alpha (nominal for
    categories, interval for numbers; None when only one answer was ever given),
    and for numbers how far two answers are apart within a thing
    (``typical_gap``) and drawn at random (``random_gap``).
    """
    pool = [answer for group in groups for answer in group]
    counts = list(Counter(pool).values())
    result: dict[str, Any] = {
        "n": len(groups),
        "agreed": sum(len(set(group)) == 1 for group in groups),
        "expected": None,
        "alpha": None,
        "typical_gap": None,
        "random_gap": None,
    }
    if not groups:
        return result
    by_size = Counter(len(group) for group in groups)
    result["expected"] = math.fsum(
        how_many * _expected_all_same(counts, size)
        for size, how_many in by_size.items()
    )
    total = len(pool)
    try:
        observed = (
            math.fsum(
                _disagreement(group, numeric) / (len(group) - 1) for group in groups
            )
            / total
        )
        by_chance = _disagreement(pool, numeric) / (total * (total - 1))
        if by_chance > 0:
            result["alpha"] = finite(1 - observed / by_chance)
    except OverflowError:
        result["alpha"] = None
    if numeric:
        numbers = [[float(answer) for answer in group] for group in groups]  # type: ignore[arg-type]
        gaps = [gap for group in numbers if (gap := mean_gap(group)) is not None]
        if len(gaps) == len(groups):
            result["typical_gap"] = finite(math.fsum(gaps) / len(gaps))
        result["random_gap"] = mean_gap([value for group in numbers for value in group])
    return result
