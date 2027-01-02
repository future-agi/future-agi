"""The arithmetic of the report. No Django and no files."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Hashable, Sequence

import numpy

Z95 = 1.959963984540054


def wilson(hits: int, n: int) -> tuple[float, float] | None:
    """95% interval of a share."""
    if not n:
        return None
    share = hits / n
    spread = Z95**2 / n
    middle = (share + spread / 2) / (1 + spread)
    half = Z95 * math.sqrt(share * (1 - share) / n + spread / (4 * n)) / (1 + spread)
    return max(0.0, middle - half), min(1.0, middle + half)


def mcnemar_exact(only_old: int, only_new: int) -> float:
    """Two-sided exact p: could the cases that only one arm got right be a fair coin?"""
    n = only_old + only_new
    if not n:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(only_old, only_new) + 1))
    # Whole numbers until the end: 2.0**n is too large for a float from 1,024 on.
    return min(1.0, tail / (1 << (n - 1)))


def group_interval(
    gains: Sequence[float],
    groups: Sequence[Hashable],
    *,
    draws: int = 4000,
    seed: int = 20261231,
) -> tuple[float, float] | None:
    """95% interval of the mean gain, drawn over whole groups.

    The two halves of a pair, or one chat template in four worlds, are not
    independent. Drawing single cases would make the interval too narrow.
    """
    by_group: defaultdict[Hashable, list[float]] = defaultdict(list)
    for gain, group in zip(gains, groups, strict=True):
        by_group[group].append(gain)
    if len(by_group) < 2:
        return None
    totals = numpy.array([sum(values) for values in by_group.values()], float)
    sizes = numpy.array([len(values) for values in by_group.values()], float)
    n = len(totals)
    drawn = numpy.random.default_rng(seed).integers(0, n, size=(draws, n))
    means = numpy.sort(totals[drawn].sum(axis=1) / sizes[drawn].sum(axis=1))
    return float(means[int(draws * 0.025)]), float(means[int(draws * 0.975) - 1])


def percentile(values: Sequence[float], share: float) -> float | None:
    """Linear between the two nearest values, as numpy does."""
    if not values:
        return None
    ordered = sorted(values)
    place = (len(ordered) - 1) * share
    low = math.floor(place)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (place - low)


def _ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and values[order[end + 1]] == values[order[start]]:
            end += 1
        for place in range(start, end + 1):
            ranks[order[place]] = (start + end) / 2 + 1
        start = end + 1
    return ranks


def spearman(one: Sequence[float], other: Sequence[float]) -> float | None:
    """Rank correlation; equal values share their rank. None when one side is flat."""
    if len(one) < 3:
        return None
    a, b = _ranks(one), _ranks(other)
    mean_a, mean_b = sum(a) / len(a), sum(b) / len(b)
    shared = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b, strict=True))
    spread = math.sqrt(
        sum((x - mean_a) ** 2 for x in a) * sum((y - mean_b) ** 2 for y in b)
    )
    return shared / spread if spread else None
