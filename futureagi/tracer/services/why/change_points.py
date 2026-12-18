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
NO_BAND = {"lo": None, "hi": None, "method": "none"}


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
    return abs(shift) < max(min_effect, RHYTHM_SHARE * abs(delta))


def _test(values, lo, k, hi, min_effect, times=None) -> tuple[float, float, bool]:
    """Mean shift and Welch p-value of ``values[k:hi]`` against
    ``values[lo:k]``, and whether a break at ``k`` passes: significant, at
    least ``min_effect``, and, with the points' ``times``, not only the
    series' weekly or daily rhythm."""
    left, right = values[lo:k], values[k:hi]
    delta = float(right.mean() - left.mean())
    p = _p_value(left, right)
    passes = p < ALPHA and abs(delta) >= min_effect
    if passes and _only_rhythm(times, values, lo, k, hi, delta, min_effect):
        passes = False
    return delta, p, bool(passes)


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


def _breaks(values, min_effect, max_breaks, times=None) -> list[int]:
    """Split the segment whose best split is most significant, until no split
    passes or ``max_breaks`` are found."""
    breaks: list[int] = []
    for _ in range(max_breaks):
        best = None
        for lo, hi in pairwise([0, *breaks, len(values)]):
            k = _best_split(values, lo, hi)
            if k is None:
                continue
            _, p, passes = _test(values, lo, k, hi, min_effect, times)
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


def _band(points, before, same_weekday=True) -> dict:
    """Mean ± 2 sd of the points at the last point's weekday and hour in the
    four weeks before it, using only points before ``before`` (the onset).
    With fewer than two of those, or without ``same_weekday``, every point
    before the onset."""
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


def detect(points, min_effect=0.0, max_breaks=3, same_weekday=True) -> dict:
    """``{onset, segments, normal_band, is_noise}``. The onset is the earliest
    break, compared with the segment before it and the one after it, which is
    the test every kept break passes. Without ``same_weekday`` the normal
    band is read from every point before the onset."""
    if not points:
        return {"onset": None, "segments": [], "normal_band": NO_BAND, "is_noise": True}
    values = np.array([float(p["value"]) for p in points])
    # The points' times: a move that is only the weekly or daily rhythm is
    # not a break.
    times = [p["t"] for p in points]
    breaks = _breaks(values, min_effect, max_breaks, times)
    bounds = [0, *breaks, len(values)]
    segments = [_segment(points, values, lo, hi) for lo, hi in pairwise(bounds)]
    onset = None
    if breaks:
        k = breaks[0]
        delta, p, _ = _test(values, 0, k, bounds[2], min_effect)
        onset = {
            "t": points[k]["t"],
            "direction": "up" if delta > 0 else "down",
            "delta": delta,
            "p": p,
        }
    before = points[breaks[0]]["t"] if breaks else None
    return {
        "onset": onset,
        "segments": segments,
        "normal_band": _band(points, before, same_weekday),
        "is_noise": not breaks,
    }


def split_at(points, at, min_effect=0.0, same_weekday=True) -> dict:
    """``detect``'s result for a break the caller names: the points before
    ``at`` against the points from ``at`` on, with no search for a stronger
    break elsewhere. The onset is ``at`` itself, kept only when each side has
    at least MIN_SEGMENT points and the two pass the test every kept break
    passes; the first segment is then the before side. The normal band reads
    the points before ``at``."""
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
        "normal_band": _band(points, at, same_weekday),
        "is_noise": onset is None,
    }


# A step in an answer's share, by the rule the Ask page offers "Why?" on: the
# two sides' shares at least SHARE_MIN_GAP percentage points and SHARE_MIN_SE
# pooled standard errors apart, with SHARE_MIN_SIDE answered rows a side.
SHARE_MIN_GAP = 8
SHARE_MIN_SE = 3
SHARE_MIN_SIDE = 30


def _share_segment(side: list[dict], hits: int, rows: int) -> dict:
    share = hits / rows if rows else 0.0
    half = 1.96 * math.sqrt(share * (1 - share) / rows) if rows else 0.0
    return {
        "start": side[0]["t"],
        "end": side[-1]["t"],
        "mean": 100 * share,
        "ci_lo": 100 * (share - half),
        "ci_hi": 100 * (share + half),
    }


def share_split(points, at, same_weekday=True) -> dict:
    """``split_at``'s result for a share in percent, read from the rows each
    point counts rather than from the points' own values, so hours with few
    rows weigh as little as their rows: each side's share is its rows with
    the answer over its answered rows, ``round(value * n / 100)`` over ``n``.
    The onset is ``at`` when the two shares pass the SHARE_ rule, which is
    checked on whole counts; its ``p`` is the two-sided normal tail of the
    standard errors between them. Each segment's mean is its side's share."""
    sides = [
        [p for p in points if p["t"] < at],
        [p for p in points if p["t"] >= at],
    ]
    counts = [
        (
            sum(round(float(p["value"]) * int(p["n"]) / 100) for p in side),
            sum(int(p["n"]) for p in side),
        )
        for side in sides
    ]
    segments = [
        _share_segment(side, hits, rows)
        for side, (hits, rows) in zip(sides, counts, strict=True)
        if side
    ]
    (kb, nb), (ka, na) = counts
    onset = None
    if nb >= SHARE_MIN_SIDE and na >= SHARE_MIN_SIDE:
        pooled = (kb + ka) / (nb + na)
        se = math.sqrt(max(1e-12, pooled * (1 - pooled) * (1 / nb + 1 / na)))
        z = abs(ka / na - kb / nb) / se
        wide = 100 * abs(ka * nb - kb * na) >= SHARE_MIN_GAP * na * nb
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
        "normal_band": _band(points, at, same_weekday),
        "is_noise": onset is None,
    }
