"""Whether a topic grew or is fading: the one rule every page says it by.

A topic grew when it held MIN_BEFORE units or more in the period before and
holds GREW times as many now or more, once what every unit of the same scope
did is taken out: a topic up 65% while all sessions are up 65% is as large a
part of them as before, and did not grow. FADED is the mirror. With steady
traffic that is the plain change of its own count.

``all_now`` and ``all_before`` count every unit the project holds in the two
periods, in a topic or not, under the same filters. Two periods of other
lengths need no scaling here: it is the same for the topic and for all.

The pages still show a topic's plain change. Where all units moved by
ALL_MOVED or more they say so beside it (``all_words``)."""

from __future__ import annotations

import math

MIN_BEFORE = 30
GREW = 1.3
FADED = 0.7
ALL_MOVED = 0.10

GROWN = "grew"
FADING = "faded"
STEADY = "steady"
# Too few units in the period before to judge.
FEW = "few"

# Float slack, so exactly 30% counts.
EPSILON = 1e-9


def times(now: float, before: float, all_now: float, all_before: float) -> float | None:
    """How many times as many units as before, against all units: 1.0 for a
    topic that kept its part of them. None with none to set it against."""
    if min(before, all_now, all_before) <= 0:
        return None
    return (now / before) / (all_now / all_before)


def kind(
    now: float,
    before: float,
    all_now: float,
    all_before: float,
    *,
    whole: bool = True,
) -> str:
    """GROWN, FADING, STEADY or, with under MIN_BEFORE units before, FEW.
    ``whole``: whether the lens holds the period before
    (``first_seen.Seen.tells_growth``); more than in a part of it is no
    growth, fewer than in a part of it is fewer all the same."""
    if before < MIN_BEFORE:
        return FEW
    found = times(now, before, all_now, all_before)
    if found is None:
        return STEADY
    if found >= GREW - EPSILON:
        return GROWN if whole else STEADY
    return FADING if found <= FADED + EPSILON else STEADY


def all_change(all_now: float, all_before: float) -> float | None:
    """The change of all units between two periods of the same length (or
    ``all_before`` set to the length of the other), as a fraction, where it is
    ALL_MOVED or more either way; else None."""
    if all_before <= 0:
        return None
    change = all_now / all_before - 1
    return change if abs(change) >= ALL_MOVED - EPSILON else None


def all_words(change: float | None, many: str = "sessions") -> str:
    """``change`` in words, said beside a topic's own: "all sessions +65%", or
    "" where all units held (``all_change``)."""
    if change is None:
        return ""
    points = math.floor(abs(change) * 100 + 0.5)
    return f"all {many} {'+' if change > 0 else '−'}{points}%"
