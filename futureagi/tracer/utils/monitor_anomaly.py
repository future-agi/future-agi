"""Anomaly detection for alert monitors: a rolling mean +/- k * std baseline.

Pure functions, no database or ClickHouse. The worker (tracer.utils.monitor)
fetches one value per past evaluation period and asks ``evaluate_anomaly``
whether the current value is outside the band, on the side the monitor's
operator watches (greater_than: above the upper bound; less_than: below the
lower bound).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

# Fewest past periods that make a baseline. Below it there is no band: the
# monitor does not alert and reports "insufficient_history".
MIN_HISTORY_PERIODS = 3

NORMAL = "normal"
ANOMALY = "anomaly"
INSUFFICIENT_HISTORY = "insufficient_history"

# Range the monitor API accepts (UserAlertMonitorSerializer); a row saved
# before it was enforced falls back to the defaults in ``anomaly_settings``.
MIN_STD_MULTIPLIER = 0.1
MAX_STD_MULTIPLIER = 50.0
MAX_HISTORY_PERIODS = 90

# A flat history has std 0, which would make the smallest change an anomaly.
# The half-width of the band is k * max(std, 5% of the mean, the metric's
# floor): a count of errors never counts less than one error as a departure,
# and a flat 100 does not alert on 100.001.
RELATIVE_BAND_FLOOR = 0.05
COUNT_METRIC_FLOOR = 1.0
_COUNT_METRICS = frozenset({"count_of_errors"})

# The history an anomaly monitor reads spans at most this many days, however
# many periods it asks for and however long a period is.
MAX_HISTORY_DAYS = 90

# A total over a window longer than this (a 30-day spend) is judged from the
# buckets of this size before it: whole windows before the current one would
# not fit MIN_HISTORY_PERIODS of them in MAX_HISTORY_DAYS. Rolling totals of
# the window would overlap and understate how much one total varies, so the
# band is the prediction interval of a sum of independent buckets
# (``evaluate_total_anomaly``).
ROLLING_BUCKET_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class AnomalyResult:
    state: str
    mean: float | None = None
    std: float | None = None
    lower: float | None = None
    upper: float | None = None
    # How many history values were used, and the band edge the operator watches.
    count: int = 0
    edge: float | None = None


def _finite(values) -> list[float]:
    clean = []
    for value in values or []:
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            clean.append(number)
    return clean


def metric_floor(metric_type) -> float:
    """The smallest standard deviation the band assumes for a metric: one for
    counts (a single error is not a departure from none), none otherwise."""
    return COUNT_METRIC_FLOOR if str(metric_type) in _COUNT_METRICS else 0.0


def max_history_periods(period_seconds: int) -> int:
    """Most past periods whose span stays within MAX_HISTORY_DAYS."""
    if period_seconds <= 0:
        return MAX_HISTORY_PERIODS
    days = MAX_HISTORY_DAYS * 24 * 60 * 60
    return max(1, min(MAX_HISTORY_PERIODS, days // period_seconds))


def anomaly_settings(
    std_multiplier: float | None,
    history_periods: int | None,
    period_seconds: int,
    *,
    default_std_multiplier: float,
    default_history_periods: int,
) -> tuple[float, int]:
    """``(k, periods)`` a check uses: a stored value outside the accepted range
    falls back to the default, and the periods are capped at
    ``max_history_periods``."""
    k = default_std_multiplier
    if std_multiplier is not None:
        try:
            number = float(std_multiplier)
        except (TypeError, ValueError):
            number = math.nan
        if math.isfinite(number) and MIN_STD_MULTIPLIER <= number <= MAX_STD_MULTIPLIER:
            k = number
    periods = default_history_periods
    if history_periods is not None and history_periods >= MIN_HISTORY_PERIODS:
        periods = int(history_periods)
    return k, min(periods, max_history_periods(period_seconds))


def max_rolling_periods(window_seconds: int, bucket_seconds: int) -> int:
    """Most rolling totals of ``window_seconds`` whose buckets, ending at the
    bucket boundary at or before the current window's start, all start within
    MAX_HISTORY_DAYS of now (alignment can cost up to one bucket)."""
    width = window_seconds // bucket_seconds
    days = MAX_HISTORY_DAYS * 24 * 60 * 60
    buckets = (days - window_seconds - bucket_seconds) // bucket_seconds
    return max(0, buckets - width + 1)


def aligned_history_window(
    time_window_start: datetime, period_seconds: int, periods: int
) -> tuple[datetime, datetime]:
    """``(start, end)`` of the baseline: ``periods`` whole periods ending at
    the last period boundary at or before ``time_window_start``.

    Time-series buckets are aligned to the epoch (UTC midnight for a day), not
    to the time the monitor is checked, so an unaligned window would hold one
    whole bucket fewer than asked for.
    """
    end_seconds = int(time_window_start.timestamp()) // period_seconds * period_seconds
    end = datetime.fromtimestamp(end_seconds, tz=UTC)
    return end - timedelta(seconds=periods * period_seconds), end


def evaluate_anomaly(
    current: float,
    history,
    k: float,
    operator: str,
    min_history: int = MIN_HISTORY_PERIODS,
    metric_floor: float = 0.0,
) -> AnomalyResult:
    """Judge ``current`` against the band over ``history`` (one value per past
    period; None and non-finite points are ignored).

    The standard deviation is the sample one (n - 1). The band's half-width is
    ``k * max(std, 5% of |mean|, metric_floor)``.
    """
    values = _finite(history)
    if len(values) < max(2, min_history):
        return AnomalyResult(INSUFFICIENT_HISTORY, count=len(values))
    mean, std = _mean_std(values)
    return _verdict(current, mean, std, k, operator, metric_floor, len(values))


def evaluate_total_anomaly(
    current: float,
    buckets,
    window_buckets: int,
    k: float,
    operator: str,
    metric_floor: float = 0.0,
) -> AnomalyResult:
    """Judge ``current``, a total over ``window_buckets`` buckets, against the
    past buckets (oldest first; None, a bucket with no spend, counts as 0).

    The band is the prediction interval of a sum of ``window_buckets``
    independent buckets: mean ``w * m`` and std ``s * sqrt(w + w**2 / n)`` from
    the buckets' mean ``m``, sample std ``s`` and count ``n``. Fewer buckets
    than one window holds are not a baseline.
    """
    values = _finite(0.0 if value is None else value for value in buckets or [])
    if len(values) < max(2, MIN_HISTORY_PERIODS, window_buckets):
        return AnomalyResult(INSUFFICIENT_HISTORY, count=len(values))
    mean, std = _mean_std(values)
    count = len(values)
    total_std = std * math.sqrt(window_buckets + window_buckets**2 / count)
    return _verdict(
        current, mean * window_buckets, total_std, k, operator, metric_floor, count
    )


def _mean_std(values: list[float]) -> tuple[float, float]:
    """Mean and sample (n - 1) standard deviation of two or more values."""
    mean = sum(values) / len(values)
    std = math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))
    return mean, std


def _verdict(
    current: float,
    mean: float,
    std: float,
    k: float,
    operator: str,
    metric_floor: float,
    count: int,
) -> AnomalyResult:
    width = k * max(std, abs(mean) * RELATIVE_BAND_FLOOR, metric_floor)
    lower, upper = mean - width, mean + width

    if operator == "less_than":
        edge = lower
        outside = current < lower
    else:
        edge = upper
        outside = current > upper
    return AnomalyResult(
        ANOMALY if outside else NORMAL, mean, std, lower, upper, count, edge
    )


def full_period_values(
    rows,
    start: datetime,
    end: datetime,
    period_seconds: int,
    *,
    zero_fill: bool = False,
) -> list[float | None]:
    """Values of the buckets that lie fully inside ``[start, end]``.

    Time-series buckets are aligned to the epoch, not to the history window,
    so the first and last may be partial; a partial period would pull the
    baseline down.

    ``zero_fill``: a period with no row after the first period that has one
    counts as 0 (earlier periods stay unknown). A NULL bucket stays None,
    which ``evaluate_anomaly`` ignores.
    """
    period = timedelta(seconds=period_seconds)
    found: list[tuple[datetime, float | None]] = []
    for row in rows or []:
        timestamp = row.get("timestamp")
        if not isinstance(timestamp, datetime):
            continue
        if timestamp.tzinfo is None and start.tzinfo is not None:
            timestamp = timestamp.replace(tzinfo=start.tzinfo)
        if timestamp >= start and timestamp + period <= end:
            found.append((timestamp, row.get("value")))
    if zero_fill and found:
        by_start = dict(found)
        moment = min(by_start)
        found = []
        while moment + period <= end:
            found.append((moment, by_start.get(moment, 0.0)))
            moment += period
    return [value for _, value in found]
