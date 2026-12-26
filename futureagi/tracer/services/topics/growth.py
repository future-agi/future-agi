"""Whether a topic grew or is fading: the one rule every page says it by.

A topic grew when it held MIN_BEFORE units or more in the period before and
holds GREW times as many now or more, once what every other unit of the same
scope did is taken out: a topic up 65% while the others are up 65% is as large
a part of all as before, and did not grow. FADED is the mirror. While the
others hold, that is the plain change of its own count.

It is set against the units outside it, not against all: its own are a part of
those, so a topic of 60% of all units could never be 1.67 times up on them,
however much it grew. With under MIN_BEFORE units outside it, too few to say
what they did, its own count has to have changed as much as well.

The pages show a topic's plain change beside the word, so its own count has
to have gone the same way, by OWN_MOVED or more: one up 6% while the others
are up 62% is not fading, one down 55% while they are down 73% did not grow,
and one down 1% beside a topic that doubled did neither.

``all_now`` and ``all_before`` count every unit the project holds in the two
periods, in a topic or not, under the same filters. Against other units, two
periods of other lengths need no scaling: it is the same for the topic and for
them. A topic's own change does (``scale``), and so does every MIN_BEFORE: it
asks as much of the shorter period. A topic of 90 units in 30 days has 3 to
expect on a day, and a day of none says nothing.

Where all units moved by ALL_MOVED or more the pages say so beside a topic's
plain change (``all_words``)."""

from __future__ import annotations

import math

MIN_BEFORE = 30
GREW = 1.3
FADED = 0.7
ALL_MOVED = 0.10
# A topic whose own count changed by less held: it went neither way.
OWN_MOVED = 0.05

GROWN = "grew"
FADING = "faded"
STEADY = "steady"
# Too few units in the period before, or to expect in a shorter one, to judge.
FEW = "few"

# Float slack, so exactly 30% counts.
EPSILON = 1e-9


def times(
    now: float,
    before: float,
    all_now: float,
    all_before: float,
    *,
    scale: float = 1.0,
) -> float | None:
    """How many times as many units as before, against the units outside the
    topic: 1.0 for one that kept its part of all. The change of its own count
    (``scale`` as in ``kind``) where nothing was outside it, and without end
    where nothing is left there. None with none to set it against."""
    if min(before, all_now, all_before) <= 0:
        return None
    others_now, others_before = all_now - now, all_before - before
    if others_before <= 0:
        return now / (before * scale)
    if others_now <= 0:
        return math.inf
    return (now / before) / (others_now / others_before)


def kind(
    now: float,
    before: float,
    all_now: float,
    all_before: float,
    *,
    whole: bool = True,
    scale: float = 1.0,
) -> str:
    """GROWN, FADING, STEADY or, with under MIN_BEFORE units before or to
    expect now, FEW.
    ``whole``: whether the lens holds the period before
    (``first_seen.Seen.tells_growth``); more than in a part of it is no
    growth, fewer than in a part of it is fewer all the same. ``scale``: what
    ``before`` is multiplied by to stand beside ``now`` where that period is
    the longer one (``analytics.count_scale``)."""
    # So many before that the shorter period has MIN_BEFORE to expect.
    enough = MIN_BEFORE / min(1.0, scale) - EPSILON
    if before < enough:
        return FEW
    found = times(now, before, all_now, all_before, scale=scale)
    if found is None:
        return STEADY
    up, down = 1 + OWN_MOVED, 1 - OWN_MOVED
    if all_before - before < enough:
        up, down = GREW, FADED
    own = now / (before * scale)
    if found >= GREW - EPSILON and own >= up - EPSILON:
        return GROWN if whole else STEADY
    if found <= FADED + EPSILON and own <= down + EPSILON:
        return FADING
    return STEADY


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
