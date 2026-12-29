"""When a metric started to change: binary segmentation with Welch's t-test,
and a normal band from the same weekday in the four weeks before.

Pure functions over ``[{t, value, n}]`` points sorted by time; no I/O. SciPy
loads on first use, not when the URLconf imports the views.
"""

import math
from datetime import datetime, timedelta
from itertools import pairwise

import numpy as np

# A break is kept only below this p-value, and only when it moves the mean by
# at least the caller's ``min_effect``, against the segments on either side of
# it in the result.
ALPHA = 0.01
MIN_SEGMENT = 3
BAND_WEEKS = 4
# A break whose move, with the weekly or daily rhythm set aside, is under
# this share of the move it showed is that rhythm, not a change.
RHYTHM_SHARE = 0.5
# A break the plain test misses stands with the rhythm set aside only when
# it moved the points by at least this many of their own spreads around
# their slots, so the best of many splits of noise is never one.
RESIDUAL_EFFECT = 2.0
# A point just after a break that reads as its own weekday did before it,
# within this share of the move, is rhythm, not the change (``_refined``);
# the onset moves past such points for up to a week.
REFINE_SHARE = 0.25
REFINE_SPAN = timedelta(weeks=1)
# A later break is an earlier one's recovery when it lands within this share
# of the way it had been off from the level before that one.
RETURN_SHARE = 0.25
NO_BAND = {"lo": None, "hi": None, "method": "none"}
# A rate read from fewer rows than this says little: one session is 0% or
# 100%. Such a point is no ordinary day, so it is left out of a rate's normal
# range, and is not the last point set against that range. A change, a level
# or a recovery is read without them too, or by the rows they hold together
# (``_by_rows``), never from a few of them each counted as a day. A project's
# own rate can also change by the order they came in (``_by_order``).
FEW_ROWS = 5


def _best_split(values, lo, hi):
    """The split of ``values[lo:hi]`` with the largest Welch t statistic."""
    seg = values[lo:hi]
    n = len(seg)
    if n < 2 * MIN_SEGMENT:
        return None
    s1, s2 = np.cumsum(seg), np.cumsum(seg**2)
    k = np.arange(MIN_SEGMENT, n - MIN_SEGMENT + 1)
    nl, nr = k, n - k
    ml, mr = s1[k - 1] / nl, (s1[-1] - s1[k - 1]) / nr
    vl = np.maximum(s2[k - 1] - nl * ml**2, 0) / (nl - 1)
    vr = np.maximum(s2[-1] - s2[k - 1] - nr * mr**2, 0) / (nr - 1)
    t = np.abs(ml - mr) / np.sqrt(vl / nl + vr / nr + 1e-12)
    return lo + int(k[int(np.argmax(t))])


def _p_value(left, right) -> float:
    from scipy import stats

    p = stats.ttest_ind(left, right, equal_var=False).pvalue
    if math.isnan(p):  # both sides constant
        return 0.0 if left.mean() != right.mean() else 1.0
    return float(p)


def _times(times) -> list[datetime] | None:
    """The points' times as datetimes (an ISO text is read), or None when
    any cannot be read."""
    if times is None:
        return None
    read = []
    for t in times:
        if isinstance(t, str):
            try:
                t = datetime.fromisoformat(t.replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(t, datetime):
            return None
        read.append(t)
    return read


def _week_slot(t) -> tuple:
    return (t.weekday(), t.hour, t.minute)


def _day_slot(t) -> tuple:
    return (t.hour, t.minute)


def _matched(times, values, lo, k, hi, slot) -> list[float]:
    """Each point from ``k`` to ``hi`` less the mean of the points before
    ``k`` (from ``lo``) in the same ``slot``: the same weekday and hour, or
    the same hour of the day. Points with no such earlier point are left
    out."""
    earlier: dict = {}
    for j in range(lo, k):
        earlier.setdefault(slot(times[j]), []).append(values[j])
    return [
        float(values[j] - np.mean(earlier[slot(times[j])]))
        for j in range(k, hi)
        if slot(times[j]) in earlier
    ]


def _only_rhythm(times, values, lo, k, hi, delta, min_effect) -> bool:
    """Whether the move at ``k`` is only the series' own weekly or daily
    rhythm. The points after it, each against the same weekday and hour
    before it (else the same hour of the day), show what moved once the
    rhythm is set aside; when that is under RHYTHM_SHARE of the move the
    plain test saw (or under ``min_effect``), or the other way, the rhythm
    made the move. A Sunday that is always slow is not a change. False when
    too few points after it have an earlier one to stand against: the plain
    test stands. Only that positive evidence vetoes a break, so a real step
    in the last few buckets is never lost to a test on a handful of
    points."""
    times = _times(times)
    if times is None:
        return False
    for slot in (_week_slot, _day_slot):
        diffs = _matched(times, values, lo, k, hi, slot)
        if len(diffs) >= MIN_SEGMENT:
            break
    else:
        return False
    shift = float(np.mean(diffs))
    if shift * delta <= 0:
        return True
    rhythm: bool = abs(shift) < max(min_effect, RHYTHM_SHARE * abs(delta))
    return rhythm


def _residuals(times, values, lo, k, hi):
    """``(before, after)`` with the series' weekly (else daily) rhythm set
    aside: each point before ``k`` (from ``lo``) less the mean of its slot
    before ``k``, for the slots seen there twice or more, and each point
    from ``k`` to ``hi`` less the mean of its slot before ``k``, for the
    slots seen there. None when the span holds one slot only, which is no
    rhythm, or either side has under MIN_SEGMENT points."""
    for slot in (_week_slot, _day_slot):
        earlier: dict = {}
        for j in range(lo, k):
            earlier.setdefault(slot(times[j]), []).append(values[j])
        if len(earlier) < 2:
            continue
        means = {key: float(np.mean(items)) for key, items in earlier.items()}
        before = [
            float(values[j] - means[slot(times[j])])
            for j in range(lo, k)
            if len(earlier[slot(times[j])]) >= 2
        ]
        after = [
            float(values[j] - means[slot(times[j])])
            for j in range(k, hi)
            if slot(times[j]) in means
        ]
        if len(before) >= MIN_SEGMENT and len(after) >= MIN_SEGMENT:
            return np.array(before), np.array(after)
    return None


def _past_rhythm(times, values, lo, k, hi, delta, min_effect) -> float | None:
    """The p-value of a break at ``k`` that stands once the series' weekly
    or daily rhythm is set aside (``_residuals``), or None when it does not.
    The points after it, each against its own slot before it, moved the way
    the plain test saw, by ``min_effect`` at least and by RESIDUAL_EFFECT
    of the points' own spread around their slots, and apart from the points
    before it at ALPHA. A real step smaller than the weekly swing is found so,
    however the weekdays and weekends fall on its two sides."""
    times = _times(times)
    if times is None:
        return None
    found = _residuals(times, values, lo, k, hi)
    if found is None:
        return None
    before, after = found
    shift = float(after.mean() - before.mean())
    if shift * delta <= 0 or abs(shift) < min_effect:
        return None
    spread = math.sqrt((float(before.var()) + float(after.var())) / 2)
    if abs(shift) < RESIDUAL_EFFECT * spread:
        return None
    p = _p_value(before, after)
    return p if p < ALPHA else None


def _test(values, lo, k, hi, min_effect, times=None) -> tuple[float, float, bool]:
    """Mean shift and Welch p-value of ``values[k:hi]`` against
    ``values[lo:k]``, and whether a break at ``k`` passes: significant, at
    least ``min_effect``, and, with the points' ``times``, not only the
    series' weekly or daily rhythm. A break the plain test does not pass
    passes when it stands with the rhythm set aside (``_past_rhythm``), with
    that test's p-value."""
    left, right = values[lo:k], values[k:hi]
    delta = float(right.mean() - left.mean())
    p = _p_value(left, right)
    passes = p < ALPHA and abs(delta) >= min_effect
    if passes and _only_rhythm(times, values, lo, k, hi, delta, min_effect):
        passes = False
    if not passes and abs(delta) >= min_effect:
        past = _past_rhythm(times, values, lo, k, hi, delta, min_effect)
        if past is not None:
            p, passes = past, True
    return delta, p, bool(passes)


def _deseasoned(values, times, lo, hi):
    """``values`` with ``values[lo:hi]`` each less the mean of its own slot
    over that span: the same weekday and hour when every such slot is seen
    twice or more there, else the same hour of the day. None when neither
    holds more than one slot, each seen twice: there is no rhythm to set
    aside."""
    times = _times(times)
    if times is None:
        return None
    for slot in (_week_slot, _day_slot):
        groups: dict = {}
        for j in range(lo, hi):
            groups.setdefault(slot(times[j]), []).append(values[j])
        if len(groups) < 2 or min(len(items) for items in groups.values()) < 2:
            continue
        means = {key: float(np.mean(items)) for key, items in groups.items()}
        out = values.astype(float)
        for j in range(lo, hi):
            out[j] = values[j] - means[slot(times[j])]
        return out
    return None


def _candidate(values, lo, hi, min_effect, times=None):
    """The segment's best split and its test: ``(k, p, passes)``, or None
    when it is too short to split. The plain series' best split is tried
    first; when it does not pass, as a split the series' own rhythm makes
    can, the best split of the series with its rhythm set aside is tried
    too, so a real step the rhythm hides is still found where it is."""
    k = _best_split(values, lo, hi)
    if k is None:
        return None
    _, p, passes = _test(values, lo, k, hi, min_effect, times)
    if passes:
        return k, p, True
    residual = _deseasoned(values, times, lo, hi)
    other = _best_split(residual, lo, hi) if residual is not None else None
    if other is None or other == k:
        return k, p, False
    _, p, passes = _test(values, lo, other, hi, min_effect, times)
    return other, p, passes


def _prune(values, breaks: list[int], min_effect, times=None) -> list[int]:
    """Test every break against its neighbouring segments and drop the weakest
    one that fails, until all pass. A later break can shrink the segment an
    earlier one was accepted against."""
    while breaks:
        bounds = [0, *breaks, len(values)]
        failing = []
        for i, k in enumerate(breaks, start=1):
            lo, hi = bounds[i - 1], bounds[i + 1]
            _, p, passes = _test(values, lo, k, hi, min_effect, times)
            if not passes:
                failing.append((p, k))
        if not failing:
            break
        weakest = max(failing)[1]
        breaks = [k for k in breaks if k != weakest]
    return breaks


def _refined(values, lo: int, k: int, hi: int, times=None) -> int:
    """The onset of the break at ``k`` moved past the points just after it
    that are only the weekly rhythm: a split can land on the low weekend
    before a step down (or the high one before a step up), since those days
    already look like the step. Each such point reads as its own weekday and
    hour did before ``k``, within REFINE_SHARE of the move the points after
    ``k`` show against their own slots, and its slot sits in the direction
    of that move by RHYTHM_SHARE of it at least. The first point that is not
    so is the onset, up to a week on, always leaving MIN_SEGMENT points
    after it. ``k`` when there is no weekly history to read."""
    times = _times(times)
    if times is None or k - lo < MIN_SEGMENT:
        return k
    earlier: dict = {}
    for j in range(lo, k):
        earlier.setdefault(_week_slot(times[j]), []).append(values[j])
    means = {key: float(np.mean(items)) for key, items in earlier.items()}
    residuals = [
        float(values[j] - means[_week_slot(times[j])])
        for j in range(k, hi)
        if _week_slot(times[j]) in means
    ]
    if len(residuals) < MIN_SEGMENT:
        return k
    shift = float(np.mean(residuals))
    usual = float(np.mean(values[lo:k]))
    if shift == 0:
        return k
    onset = k
    for j in range(k, hi - MIN_SEGMENT):
        slot = _week_slot(times[j])
        if slot not in means or times[j] - times[k] >= REFINE_SPAN:
            break
        own = abs(values[j] - means[slot]) <= REFINE_SHARE * abs(shift)
        rhythm = (means[slot] - usual) * shift >= RHYTHM_SHARE * shift * shift
        if not (own and rhythm):
            break
        onset = j + 1
    return onset


def _breaks(values, min_effect, max_breaks, times=None) -> list[int]:
    """Split the segment whose best split is most significant, until no split
    passes or ``max_breaks`` are found."""
    breaks: list[int] = []
    for _ in range(max_breaks):
        best = None
        for lo, hi in pairwise([0, *breaks, len(values)]):
            found = _candidate(values, lo, hi, min_effect, times)
            if found is None:
                continue
            k, p, passes = found
            if passes and (best is None or p < best[1]):
                best = (k, p)
        if best is None:
            break
        breaks = _prune(values, sorted([*breaks, best[0]]), min_effect, times)
    return breaks


def _segment(points, values, lo, hi) -> dict:
    from scipy import stats

    part = values[lo:hi]
    mean, half = float(part.mean()), 0.0
    if len(part) > 1:
        sem = float(part.std(ddof=1)) / math.sqrt(len(part))
        half = float(stats.t.ppf(0.975, len(part) - 1)) * sem
    return {
        "start": points[lo]["t"],
        "end": points[hi - 1]["t"],
        "mean": mean,
        "ci_lo": mean - half,
        "ci_hi": mean + half,
    }


def settled(points, fewest: int) -> list[dict]:
    """The points read from ``fewest`` rows or more; one that does not say
    how many it was read from is kept."""
    return [p for p in points if p.get("n") is None or int(p["n"]) >= fewest]


def _band(points, before, same_weekday=True, fewest=0) -> dict:
    """Mean ± 2 sd of the points at the last point's weekday and hour in the
    four weeks before it, using only points before ``before`` (the onset),
    and for a rate those read from ``fewest`` rows or more. With fewer than
    two of those, or without ``same_weekday``, every point before the onset."""
    points = settled(points, fewest)
    if not points:
        return NO_BAND
    last = points[-1]["t"]
    history = [p for p in points if before is None or p["t"] < before]
    same = [
        p["value"]
        for p in history
        if same_weekday
        and timedelta(0) < last - p["t"] <= timedelta(weeks=BAND_WEEKS)
        and (last - p["t"]) % timedelta(weeks=1) == timedelta(0)
    ]
    method = "same_weekday_4w"
    if len(same) < 2:
        same, method = [p["value"] for p in history], "before_change"
    if len(same) < 2:
        return NO_BAND
    mean, sd = float(np.mean(same)), float(np.std(same, ddof=1))
    return {"lo": mean - 2 * sd, "hi": mean + 2 * sd, "method": method}


def levels(points, max_breaks=3) -> list[tuple[int, float]]:
    """The levels a series has held, ``(index of the first point, mean)`` each
    in time order, split where ``detect`` finds it shifted."""
    values = np.array([float(p["value"]) for p in points])
    breaks = _breaks(values, 0.0, max_breaks, [p["t"] for p in points])
    bounds = [0, *breaks, len(values)]
    return [(lo, float(values[lo:hi].mean())) for lo, hi in pairwise(bounds)]


def _largest(values, breaks: list[int]) -> int:
    """Which break moved the number most, by the means of the segments on
    either side of it; the earliest of equals. One that only takes the number
    back near its level before an earlier break (RETURN_SHARE) is that
    break's recovery, never what moved it: an error rate of 1%, 12% and then
    0.8% broke at the first step, though the second one is the larger."""
    means = [
        float(values[lo:hi].mean()) for lo, hi in pairwise([0, *breaks, len(values)])
    ]
    moved: list[int] = []
    for i in range(len(breaks)):
        came_back = any(
            abs(means[i + 1] - means[j]) <= RETURN_SHARE * abs(means[i] - means[j])
            for j in moved
        )
        if not came_back:
            moved.append(i)
    return max(moved, key=lambda i: abs(means[i + 1] - means[i]))


def parted_at(points) -> datetime | None:
    """The time that parts a series best in two: the point from which the mean
    of the rows stands furthest from the mean of those before it, for how many
    rows each side has. It says where to look, not that anything changed: a
    step in the last two or three days is too short for ``detect`` to tell
    from chance. None when no point parts them."""
    at: datetime | None = None
    rows = [float(point.get("n") or 0) for point in points]
    sums = [n * float(point["value"]) for n, point in zip(rows, points, strict=True)]
    best, n0, s0, n1, s1 = 0.0, 0.0, 0.0, sum(rows), sum(sums)
    for before, point in enumerate(points[1:]):
        n0, n1 = n0 + rows[before], n1 - rows[before]
        s0, s1 = s0 + sums[before], s1 - sums[before]
        if n0 > 0 and n1 > 0:
            apart = abs(s1 / n1 - s0 / n0) * math.sqrt(n0 * n1 / (n0 + n1))
            if apart > best + 1e-9:
                best, at = apart, point["t"]
    return at


def detect(
    points,
    min_effect=0.0,
    max_breaks=3,
    same_weekday=True,
    *,
    largest=False,
    fewest=0,
    by_order=False,
) -> dict:
    """``{onset, segments, normal_band, is_noise}``. The onset is the earliest
    break, compared with the segment before it and the one after it, which is
    the test every kept break passes. Without ``same_weekday`` the normal
    band is read from every point before the onset.

    With ``largest``, for a question about what moved the number, the onset is
    the break that moved it most. ``segments`` then starts at the segment just
    before it, the level it moved from, the band is read from that segment on,
    and the segments before that are kept apart, as ``earlier``.

    ``fewest`` is the rows a point is read from at least to count as one
    (FEW_ROWS for a rate, whose values are then in percent). Points of fewer
    make no break by themselves: one they show stands only by the rows on its
    two sides (``_by_rows``), else the result has ``thin``. With ``by_order``
    it can also stand by the order the points came in (``_by_order``)."""

    def found(read) -> dict:
        return _detected(read, min_effect, max_breaks, same_weekday, largest, fewest)

    kept = _by_rows(points, found, same_weekday, fewest, by_order)
    return _over_rows(kept, points) if fewest else kept


def _over_rows(found: dict, points, at=None) -> dict:
    """``found``, for a rate, with each level read over all of its rows. The
    test that finds a change counts each day alike, but in the level a page
    states a day of five hundred sessions does not weigh as much as one of ten
    thousand: the split of the same days by topic, on the same page, counts
    every session. The onset's ``delta`` is then the gap between its two
    levels. ``found`` as it is when the rows would turn the change around, or
    a level's points do not say how many they were read from.

    ``at`` is the time ``split_at`` was given: the second level is read from
    there on, also when the first days after it hold too few rows to count as
    one and its segment starts later."""
    if found.get("pooled") or not found["segments"]:
        return found
    earlier = found.get("earlier") or []
    segments = [dict(segment) for segment in [*earlier, *found["segments"]]]
    starts = [segment["start"] for segment in segments]
    if at is not None and len(starts) == 2:
        starts[1] = at
    for segment, start, until in zip(
        segments, starts, [*starts[1:], None], strict=True
    ):
        side = [p for p in points if p["t"] >= start and (not until or p["t"] < until)]
        rows = _rows(side)
        if not rows or any(p.get("n") is None for p in side):
            return found
        mean = sum(float(p["value"]) * int(p["n"]) for p in side) / rows
        moved = mean - segment["mean"]
        for key in ("mean", "ci_lo", "ci_hi"):
            segment[key] += moved
    now = segments[len(earlier) :]
    onset = found["onset"]
    if onset is not None:
        delta = now[1]["mean"] - now[0]["mean"]
        if delta * onset["delta"] <= 0:
            return found
        onset = {**onset, "delta": delta}
    return {
        **found,
        "onset": onset,
        "segments": now,
        **({"earlier": segments[: len(earlier)]} if earlier else {}),
    }


def _by_rows(points, find, same_weekday, fewest, by_order=False, searched=True) -> dict:
    """``find``'s result over the points of ``fewest`` rows or more. When they
    show no change and every point together does, it is one only if the two
    sides' shares, each over all its rows, are SHARE_MIN_SE standard errors
    apart with SHARE_MIN_SIDE rows a side (``share_split``): three days of one
    session each are three sessions, not three days at 100%. With ``by_order``
    it can stand by the order the points came in instead (``_by_order``), when
    a side has too few points of ``fewest`` rows for those to show it. A change
    either way has ``pooled``, as no point of it can be read by itself. One
    that does not stand so is none, and ``thin`` says it could not be told."""
    read = settled(points, fewest)
    found: dict = find(read)
    if len(read) == len(points) or not found["is_noise"]:
        return found
    every = find(points)
    if not every["is_noise"]:
        at = every["onset"]["t"]
        split = share_split(
            points, at, same_weekday, fewest=fewest, min_gap=0, whole=False
        )
        told = _shorter_side(read, at) >= MIN_SEGMENT
        if by_order and split["is_noise"] and not told:
            split = _by_order(points, split, at, searched)
        if not split["is_noise"]:
            return {**split, "pooled": True}
        found["thin"] = True
    # With no change its levels still span all of the days asked about.
    held = [dict(segment) for segment in found["segments"] or every["segments"]]
    held[0]["start"], held[-1]["end"] = points[0]["t"], points[-1]["t"]
    return {**found, "segments": held}


def _detected(points, min_effect, max_breaks, same_weekday, largest, fewest) -> dict:
    """``detect`` over ``points``, each counted alike."""
    if not points:
        return {"onset": None, "segments": [], "normal_band": NO_BAND, "is_noise": True}
    values = np.array([float(p["value"]) for p in points])
    # The points' times: a move that is only the weekly or daily rhythm is
    # not a break.
    times = [p["t"] for p in points]
    breaks = _breaks(values, min_effect, max_breaks, times)
    at = _largest(values, breaks) if largest and breaks else 0
    if breaks:
        # A break that landed on the weekend before a step starts at the
        # step, when the break still passes there.
        lo = breaks[at - 1] if at else 0
        hi = breaks[at + 1] if len(breaks) > at + 1 else len(values)
        k = _refined(values, lo, breaks[at], hi, times)
        if k != breaks[at] and _test(values, lo, k, hi, min_effect, times)[2]:
            breaks = [*breaks[:at], k, *breaks[at + 1 :]]
    bounds = [0, *breaks, len(values)]
    segments = [_segment(points, values, lo, hi) for lo, hi in pairwise(bounds)]
    onset = None
    if breaks:
        k = breaks[at]
        # Read as the break was kept, so a break that stands only with the
        # rhythm set aside keeps that test's p-value.
        delta, p, _ = _test(values, bounds[at], k, bounds[at + 2], min_effect, times)
        onset = {
            "t": points[k]["t"],
            "direction": "up" if delta > 0 else "down",
            "delta": delta,
            "p": p,
        }
    before = points[breaks[at]]["t"] if breaks else None
    found = {
        "onset": onset,
        "segments": segments[at:],
        "normal_band": _band(points[bounds[at] :], before, same_weekday, fewest),
        "is_noise": not breaks,
    }
    if at:
        found["earlier"] = segments[:at]
    return found


def split_at(
    points, at, min_effect=0.0, same_weekday=True, fewest=0, by_order=False
) -> dict:
    """``detect``'s result for a break the caller names: the points before
    ``at`` against the points from ``at`` on, with no search for a stronger
    break elsewhere. The onset is ``at`` itself, kept only when each side has
    at least MIN_SEGMENT points and the two pass the test every kept break
    passes; the first segment is then the before side. The normal band reads
    the points before ``at``. Points of fewer than ``fewest`` rows count as
    they do in ``detect``; a side left with too few without them can't be told
    from the other, so the result has ``thin`` as well."""

    def split(read) -> dict:
        return _split(read, at, min_effect, same_weekday, fewest)

    found = _by_rows(points, split, same_weekday, fewest, by_order, searched=False)
    if found["is_noise"]:
        read = settled(points, fewest)
        if _shorter_side(read, at) < MIN_SEGMENT <= _shorter_side(points, at):
            found["thin"] = True
    return _over_rows(found, points, at) if fewest else found


def _shorter_side(points, at) -> int:
    before = sum(1 for p in points if p["t"] < at)
    return min(before, len(points) - before)


def _split(points, at, min_effect, same_weekday, fewest) -> dict:
    """``split_at`` over ``points``, each counted alike."""
    k = sum(1 for p in points if p["t"] < at)
    values = np.array([float(p["value"]) for p in points])
    segments = [
        _segment(points, values, lo, hi)
        for lo, hi in pairwise([0, k, len(points)])
        if hi > lo
    ]
    onset = None
    if k >= MIN_SEGMENT and len(points) - k >= MIN_SEGMENT:
        delta, p, passes = _test(values, 0, k, len(points), min_effect)
        if passes:
            onset = {
                "t": at,
                "direction": "up" if delta > 0 else "down",
                "delta": delta,
                "p": p,
            }
    return {
        "onset": onset,
        "segments": segments,
        "normal_band": _band(points, at, same_weekday, fewest),
        "is_noise": onset is None,
    }


def level_split(
    points,
    before: dict,
    after: dict,
    *,
    moved: bool,
    p=None,
    same_weekday=True,
    fewest=0,
) -> dict:
    """``split_at``'s result for two stretches whose levels were read over all
    their rows, ``{start, end, value, n}`` each: the numbers a page compares,
    not the mean of its days, in which a day of two rows weighs as much as one
    of two hundred. ``moved`` says whether the caller's own rule calls the gap
    a change, so the two never disagree; ``p`` is that rule's, when it has
    one. Each segment carries its rows (``n``). The normal band reads the
    points before the second stretch, those of ``fewest`` rows or more; with
    no change there is none, as the two levels are what was read, not the last
    point against a range."""
    segments = [
        {
            "start": side["start"],
            "end": side["end"] - timedelta(seconds=1),
            "mean": float(side["value"]),
            "ci_lo": float(side["value"]),
            "ci_hi": float(side["value"]),
            "n": int(side["n"]),
        }
        for side in (before, after)
        if side["value"] is not None
    ]
    onset = None
    if moved and len(segments) == 2:
        delta = segments[1]["mean"] - segments[0]["mean"]
        onset = {
            "t": after["start"],
            "direction": "up" if delta > 0 else "down",
            "delta": delta,
            "p": p,
        }
    band = NO_BAND
    if onset is not None:
        band = _band(points, after["start"], same_weekday, fewest)
    return {
        "onset": onset,
        "segments": segments,
        "normal_band": band,
        "is_noise": onset is None,
        "p": p,
    }


# A step in an answer's share, by the rule the Ask page offers "Why?" on: the
# two sides' shares at least SHARE_MIN_GAP percentage points and SHARE_MIN_SE
# pooled standard errors apart, with SHARE_MIN_SIDE answered rows a side.
SHARE_MIN_GAP = 8
SHARE_MIN_SE = 3
SHARE_MIN_SIDE = 30


def _share_segment(side: list[dict], hits: float, rows: int) -> dict:
    share = hits / rows if rows else 0.0
    half = 1.96 * math.sqrt(share * (1 - share) / rows) if rows else 0.0
    return {
        "start": side[0]["t"],
        "end": side[-1]["t"],
        "mean": 100 * share,
        "ci_lo": 100 * (share - half),
        "ci_hi": 100 * (share + half),
    }


def share_split(
    points, at, same_weekday=True, *, fewest=0, min_gap=SHARE_MIN_GAP, whole=True
) -> dict:
    """``split_at``'s result for a share in percent, read from the rows each
    point counts rather than from the points' own values, so hours with few
    rows weigh as little as their rows: each side's share is its rows with
    the answer over its answered rows, ``round(value * n / 100)`` over ``n``.
    The onset is ``at`` when the two shares pass the SHARE_ rule, which is
    checked on whole counts; its ``p`` is the two-sided normal tail of the
    standard errors between them. Each segment's mean is its side's share.

    ``min_gap`` asks for another gap than an answer's, ``whole`` is False for
    a rate that may be a mean score rather than a count of rows, and
    ``fewest`` is the rows a point of the normal band holds at least."""

    def hits(point) -> float:
        found = float(point["value"]) * int(point.get("n") or 0) / 100
        return round(found) if whole else found

    sides = [
        [p for p in points if p["t"] < at],
        [p for p in points if p["t"] >= at],
    ]
    counts = [
        (sum(hits(p) for p in side), sum(int(p.get("n") or 0) for p in side))
        for side in sides
    ]
    segments = [
        _share_segment(side, held, rows)
        for side, (held, rows) in zip(sides, counts, strict=True)
        if side
    ]
    (kb, nb), (ka, na) = counts
    onset = None
    if nb >= SHARE_MIN_SIDE and na >= SHARE_MIN_SIDE:
        pooled = (kb + ka) / (nb + na)
        se = math.sqrt(max(1e-12, pooled * (1 - pooled) * (1 / nb + 1 / na)))
        z = abs(ka / na - kb / nb) / se
        wide = 100 * abs(ka * nb - kb * na) >= min_gap * na * nb
        if wide and z >= SHARE_MIN_SE:
            delta = 100 * (ka / na - kb / nb)
            onset = {
                "t": at,
                "direction": "up" if delta > 0 else "down",
                "delta": delta,
                "p": math.erfc(z / math.sqrt(2)),
            }
    return {
        "onset": onset,
        "segments": segments,
        "normal_band": _band(points, at, same_weekday, fewest),
        "is_noise": onset is None,
    }


# How often chance may part a few small points as cleanly as a change in them
# does: as often as it sets two shares SHARE_MIN_SE standard errors apart,
# 0.27%. Of so few rows a standard error says nothing, so the chance is counted.
ORDER_CHANCE = math.erfc(SHARE_MIN_SE / math.sqrt(2))


def _by_order(points, split: dict, at, searched) -> dict:
    """``split`` (``share_split``'s result at ``at``) as a change, when chance
    alone seldom gives the order the points came in; ``split`` as it is when it
    does, or when both sides hold the SHARE_MIN_SIDE rows ``share_split`` tells
    by.

    Each point says one thing, which of the two sides' levels it reads nearer
    to, however many rows it holds: an hour's rows are often the spans of one
    trace, which fail together. Had nothing changed, the points could have come
    in any order. The chance is the share of those orders that part as far as
    this one does, at any place a break is looked for (``searched``) or only at
    ``at``, which the caller named. Six hours that all pass, then six that all
    fail, are 2 of 924 orders: a change. Five and five are 2 of 252: not one.

    Only points of a kind could have come in any order. Where one side's hold
    FEW_ROWS times the rows of the other's, a few quiet days stand beside busy
    ones, with other work in them, and ``split`` is kept."""
    k = sum(1 for p in points if p["t"] < at)
    rows = _rows(points[:k]), _rows(points[k:])
    quiet, busy = sorted((rows[0] / k, rows[1] / (len(points) - k)))
    if min(rows) >= SHARE_MIN_SIDE or busy >= FEW_ROWS * quiet:
        return split
    before, after = (segment["mean"] for segment in split["segments"])
    delta, halfway = after - before, (before + after) / 2
    turned = [(float(p["value"]) - halfway) * delta > 0 for p in points]
    places = range(MIN_SEGMENT, len(points) - MIN_SEGMENT + 1) if searched else (k,)
    chance = _order_chance(turned, k, places)
    if chance > ORDER_CHANCE:
        return split
    onset = {
        "t": at,
        "direction": "up" if delta > 0 else "down",
        "delta": delta,
        "p": chance,
    }
    return {**split, "onset": onset, "is_noise": False}


def _rows(points) -> int:
    return sum(int(p.get("n") or 0) for p in points)


def _order_chance(turned: list[bool], k: int, places) -> float:
    """Of every order the points could have come in, the share in which a split
    at one of ``places`` parts those that ``turned`` from the others as far as
    the split at ``k`` parts these, or further, in standard deviations of what
    chance puts before it. Counted, not drawn: all orders are walked a point at
    a time, by how many of the points so far turned, and an order counts from
    the first place that parts it so far. 1 when no more of the points from
    ``k`` on turned than of those before."""
    n, total = len(turned), sum(turned)
    first = sum(turned[:k])
    if n * first >= k * total:
        return 1.0

    def apart(place, count):
        return np.abs(n * count - place * total) / math.sqrt(place * (n - place))

    seen = apart(k, first) - 1e-9
    count = np.arange(total + 1)
    orders, chance = np.zeros(total + 1), 0.0
    orders[0] = 1.0
    for place in range(1, n):
        # The next point is one of those left, each as likely as the other.
        turns = orders * (total - count) / (n - place + 1)
        orders = orders - turns
        orders[1:] += turns[:-1]
        if place in places:
            parted = apart(place, count) >= seen
            chance += float(orders[parted].sum())
            orders[parted] = 0.0
    return chance
