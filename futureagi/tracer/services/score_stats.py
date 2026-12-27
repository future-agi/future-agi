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
UNLIKELY = math.erfc(CLEAR_Z / math.sqrt(2))
# Below this many answers in either period a change is never called clear.
MIN_ANSWERS_TO_COMPARE = 20
# The normal approximation of a share needs this many expected answers of each
# kind in each period.
MIN_EXPECTED = 5
# A day is called unusual at three standard deviations, as control charts do:
# a line of a hundred days on which nothing happened shows none.
UNUSUAL_Z = 3.0
UNUSUAL_CHANCE = 0.0027
# The mean of fewer answers than this follows no normal curve.
MIN_ANSWERS_OF_A_MEAN = 5
# Up to this many answers a day the chance is counted term by term.
EXACT_UP_TO = 200


def finite(number: float | None) -> float | None:
    return number if number is not None and math.isfinite(number) else None


def repeats(traces: Iterable[tuple[Sequence[float], int]]) -> float:
    """How many answers count as one, because answers about the same trace are
    alike: two people who both give a good trace four stars say less than the
    same stars on two traces.

    ``traces`` holds the answers of a trace, as numbers, and how many traces
    were given just these. It is the ratio of the error of the mean with the
    answers of a trace kept together to that of as many answers on their own
    (the design effect), and never below 1."""
    pairs = [(answers, count) for answers, count in traces if answers and count]
    n = sum(len(answers) * count for answers, count in pairs)
    if n < 2:
        return 1.0
    try:
        mean = math.fsum(math.fsum(answers) * count for answers, count in pairs) / n
        alone = math.fsum(
            math.fsum((value - mean) ** 2 for value in answers) * count
            for answers, count in pairs
        )
        together = math.fsum(
            math.fsum(value - mean for value in answers) ** 2 * count
            for answers, count in pairs
        )
        if alone > 0:
            ratio = together / alone
        else:
            # Everybody said the same: a trace counts once.
            ratio = sum(len(answers) ** 2 * count for answers, count in pairs) / n
    except OverflowError:
        return 1.0
    return max(1.0, ratio) if math.isfinite(ratio) else 1.0


def share_change(
    now_hits: int,
    now_n: int,
    before_hits: int,
    before_n: int,
    *,
    now_repeats: float = 1.0,
    before_repeats: float = 1.0,
    tried: int = 1,
) -> dict[str, Any] | None:
    """The difference of two shares, how often chance alone would make one as
    large (None from too few answers to tell), and whether that is unlikely
    when it is one of ``tried``. ``repeats`` says how many answers of each
    period count as one."""
    if not now_n or not before_n:
        return None
    delta = now_hits / now_n - before_hits / before_n
    pooled = (now_hits + before_hits) / (now_n + before_n)
    now_own, before_own = now_n / now_repeats, before_n / before_repeats
    smaller = min(now_own, before_own)
    chance = None
    if (
        smaller >= MIN_ANSWERS_TO_COMPARE
        and smaller * min(pooled, 1 - pooled) >= MIN_EXPECTED
    ):
        chance = _chance(
            delta, pooled * (1 - pooled) * (1 / now_own + 1 / before_own)
        )
    return {"delta": delta, "chance": chance, "clear": is_unlikely(chance, tried)}


def is_ahead(first: int, second: int, both: int) -> bool:
    """Whether one answer was given more often than another by more than chance
    explains. ``both`` gave the two together, which says nothing about which
    is ahead."""
    first, second = first - both, second - both
    return first > second and first - second >= CLEAR_Z * math.sqrt(first + second)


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


def mean_change(
    now: dict[str, Any],
    before: dict[str, Any],
    *,
    now_repeats: float = 1.0,
    before_repeats: float = 1.0,
) -> dict[str, Any] | None:
    """The difference of two means (``moments``), and whether chance alone
    would explain it. ``repeats`` says how many answers of each period count
    as one."""
    if now["mean"] is None or before["mean"] is None:
        return None
    delta = finite(now["mean"] - before["mean"])
    if delta is None:
        return None
    clear = False
    now_own, before_own = now["n"] / now_repeats, before["n"] / before_repeats
    if (
        min(now_own, before_own) >= MIN_ANSWERS_TO_COMPARE
        and now["variance"] is not None
        and before["variance"] is not None
    ):
        error = math.sqrt(now["variance"] / now_own + before["variance"] / before_own)
        clear = delta != 0 and abs(delta) >= CLEAR_Z * error
    return {"delta": delta, "clear": clear}


def _at_least_as_far(hits: float, n: int, share: float) -> float:
    """The chance that ``n`` answers with this ``share`` give a count as far
    from what is expected as ``hits``, on either side. Half a hit, a trace on
    which two people differ, counts towards what is expected."""
    if n > EXACT_UP_TO:
        z = abs(hits - n * share) / math.sqrt(n * share * (1 - share))
        return math.erfc(z / math.sqrt(2))
    count = math.floor(hits) if hits > n * share else math.ceil(hits)
    chances = [
        math.comb(n, k) * share**k * (1 - share) ** (n - k) for k in range(n + 1)
    ]
    return min(
        1.0, 2 * min(math.fsum(chances[: count + 1]), math.fsum(chances[count:]))
    )


def unusual_shares(days: Sequence[tuple[float, int]]) -> list[bool]:
    """Which days, given as ``(hits, how many)``, are further from the other
    days together than chance explains. A day of three can be: the chance is
    counted, not read from a curve that needs many. The caller counts traces,
    not answers: those about one trace are alike."""
    hits = sum(day_hits for day_hits, _ in days)
    total = sum(n for _, n in days)
    flags = []
    for day_hits, n in days:
        rest = total - n
        if not n or rest < MIN_ANSWERS_TO_COMPARE:
            flags.append(False)
            continue
        # Half an answer of each kind more: others that all said the same do
        # not make a first different answer impossible.
        share = (hits - day_hits + 0.5) / (rest + 1)
        flags.append(_at_least_as_far(day_hits, n, share) < UNUSUAL_CHANCE)
    return flags


def unusual_means(days: Sequence[Sequence[float]]) -> list[bool]:
    """Which days, given as their answers, have a mean further from that of
    the other days together than chance explains."""
    total = sum(len(day) for day in days)
    quiet = [False] * len(days)
    if total < MIN_ANSWERS_TO_COMPARE:
        return quiet
    try:
        center = math.fsum(value for day in days for value in day) / total
        sums = [math.fsum(value - center for value in day) for day in days]
        squares = [math.fsum((value - center) ** 2 for value in day) for day in days]
        all_squares = math.fsum(squares)
    except OverflowError:
        return quiet
    all_sum = math.fsum(sums)
    flags = []
    for index, day in enumerate(days):
        n, rest = len(day), total - len(day)
        if n < MIN_ANSWERS_OF_A_MEAN or rest < MIN_ANSWERS_TO_COMPARE:
            flags.append(False)
            continue
        rest_mean = (all_sum - sums[index]) / rest
        variance = (all_squares - squares[index] - rest * rest_mean**2) / (rest - 1)
        apart = abs(sums[index] / n - rest_mean)
        error = math.sqrt(max(variance, 0.0) * (1 / n + 1 / rest))
        flags.append(error > 0 and apart > UNUSUAL_Z * error)
    return flags


def _error_together(traces: Sequence[Sequence[float]], center: float) -> float:
    """The squared error of the mean of these answers about ``center``, with
    the answers of each trace kept together."""
    n, count = sum(len(values) for values in traces), len(traces)
    return (
        count
        / (count - 1)
        * math.fsum(
            math.fsum(value - center for value in values) ** 2 for values in traces
        )
        / (n * n)
    )


def _mean(traces: Sequence[Sequence[float]]) -> float:
    return math.fsum(value for values in traces for value in values) / sum(
        len(values) for values in traces
    )


def _chance(apart: float, squared_error: float) -> float:
    if apart == 0:
        return 1.0
    if squared_error <= 0:
        return 0.0
    return math.erfc(abs(apart) / math.sqrt(2 * squared_error))


def chance_of_gap(
    inside: Sequence[Sequence[float]], outside: Sequence[Sequence[float]]
) -> float | None:
    """How often chance alone would put the means of two groups of traces, each
    given as its answers, as far apart as they are. The errors are taken about
    the mean of all, so a small group that all said the same proves nothing by
    having no spread."""
    if min(len(inside), len(outside)) < 2:
        return None
    try:
        center = _mean([*inside, *outside])
        return _chance(
            _mean(inside) - _mean(outside),
            _error_together(inside, center) + _error_together(outside, center),
        )
    except OverflowError:
        return None


def chance_of_shift(
    inside: Sequence[Sequence[float]],
    inside_before: Sequence[Sequence[float]],
    outside: Sequence[Sequence[float]],
    outside_before: Sequence[Sequence[float]],
) -> float | None:
    """How often chance alone would make one group move as differently from
    another as it did: what fell while the rest rose."""
    groups = (inside, inside_before, outside, outside_before)
    if min(len(group) for group in groups) < 2:
        return None
    try:
        means = [_mean(group) for group in groups]
        values = [value for group in groups for one in group for value in one]
        spread = max(values) - min(values)
        # A group that all said the same is one answer from having a spread.
        errors = [
            max(
                _error_together(group, mean),
                (spread / sum(len(one) for one in group)) ** 2,
            )
            for group, mean in zip(groups, means, strict=True)
        ]
        return _chance((means[0] - means[1]) - (means[2] - means[3]), math.fsum(errors))
    except OverflowError:
        return None


def is_unlikely(chance: float | None, tried: int) -> bool:
    """Whether a finding stands that chance alone would give with ``chance``,
    when it is one of ``tried``: with a hundred tries, one in a hundred
    unlikely ones is likely."""
    return chance is not None and chance * tried <= UNLIKELY


def is_apart(gaps: Sequence[float], tried: int) -> bool:
    """Whether one person's answers are further from those of others on the same
    things than chance explains. ``gaps`` holds the difference on each thing,
    ``tried`` is how many people this is asked of at once: with ten, one of ten
    unlikely gaps is likely."""
    n = len(gaps)
    if n < MIN_ANSWERS_TO_COMPARE:
        return False
    try:
        mean = math.fsum(gaps) / n
        variance = math.fsum((gap - mean) ** 2 for gap in gaps) / (n - 1)
    except OverflowError:
        return False
    return is_unlikely(_chance(mean, variance / n), tried)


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


def _distance_variance(pool: Sequence[Any], numeric: bool) -> float:
    """How much the distance of two answers drawn from ``pool`` varies: the
    squared distance of numbers, 0 or 1 for categories."""
    total = len(pool)
    pairs = total * (total - 1)
    mean = _disagreement(pool, numeric) / pairs
    if not numeric:
        return max(0.0, mean * (1 - mean))
    center = math.fsum(pool) / total
    second = math.fsum((value - center) ** 2 for value in pool)
    fourth = math.fsum((value - center) ** 4 for value in pool)
    # The sum of (a - b)^4 over ordered pairs, from the moments about the mean.
    return max(0.0, (2 * total * fourth + 6 * second * second) / pairs - mean * mean)


def _beyond_chance(
    pool: Sequence[Any], by_chance: float, alpha: float, numeric: bool
) -> bool:
    """Whether people agree more than the same answers dealt out at random
    would have them, by more than chance explains.

    Of k answers about one thing the mean distance of the pairs varies at most
    2/k as much as that of one pair, so what is observed over all ``pool``
    answers varies at most by 2 / len(pool) of it."""
    variance = _distance_variance(pool, numeric)
    if not math.isfinite(variance):
        return False
    error = math.sqrt(2 * variance / len(pool))
    return alpha > 0 and by_chance * alpha >= CLEAR_Z * error


def reviewer_agreement(
    groups: Sequence[Sequence[Hashable | float]], *, numeric: bool
) -> dict[str, Any]:
    """How the people who scored the same things agree.

    ``groups`` holds, for each thing at least two people scored, one answer per
    person. Returns the number of things on which all of them gave the same
    answer (``agreed``), the number that would be the same if the same answers
    were dealt out at random (``expected``), Krippendorff's alpha (nominal for
    categories, interval for numbers; None when only one answer was ever given),
    whether that is more agreement than chance explains (``beyond_chance``: a
    few shared things can agree by luck), and for numbers how far two answers
    are apart within a thing (``typical_gap``) and drawn at random
    (``random_gap``).
    """
    pool = [answer for group in groups for answer in group]
    counts = list(Counter(pool).values())
    result: dict[str, Any] = {
        "n": len(groups),
        "agreed": sum(len(set(group)) == 1 for group in groups),
        "expected": None,
        "alpha": None,
        "beyond_chance": False,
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
        if result["alpha"] is not None:
            result["beyond_chance"] = _beyond_chance(
                pool, by_chance, result["alpha"], numeric
            )
    except OverflowError:
        result["alpha"] = None
    if numeric:
        numbers = [[float(answer) for answer in group] for group in groups]  # type: ignore[arg-type]
        gaps = [gap for group in numbers if (gap := mean_gap(group)) is not None]
        if len(gaps) == len(groups):
            result["typical_gap"] = finite(math.fsum(gaps) / len(gaps))
        result["random_gap"] = mean_gap([value for group in numbers for value in group])
    return result
