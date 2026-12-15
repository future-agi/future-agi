"""Billable quantity of a voice simulation call.

The rate card bills voice simulation per second with a 10-second minimum.
Every place that meters a voice call (usage events, native run cost, run
caps) goes through these helpers so they agree with the published price.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

VOICE_SIM_MIN_BILLABLE_SECONDS = Decimal(10)
_SECONDS_PER_MINUTE = Decimal(60)
# Matches the DecimalField precision used for voice_sim_minutes usage sums.
_MINUTES_QUANTUM = Decimal("0.000001")


def billable_voice_sim_seconds(duration_seconds: Any) -> Decimal:
    """Seconds to bill for one call: 0 if it never connected, else at least 10."""
    if duration_seconds is None or isinstance(duration_seconds, bool):
        return Decimal(0)
    try:
        seconds = Decimal(str(duration_seconds))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)
    if not seconds.is_finite() or seconds <= 0:
        return Decimal(0)
    return max(VOICE_SIM_MIN_BILLABLE_SECONDS, seconds)


def voice_sim_seconds_to_minutes(billable_seconds: Decimal) -> Decimal:
    """Convert already-floored billable seconds to fractional minutes once."""
    return (Decimal(billable_seconds) / _SECONDS_PER_MINUTE).quantize(
        _MINUTES_QUANTUM, rounding=ROUND_HALF_UP
    )


def billable_voice_sim_minutes(duration_seconds: Any) -> Decimal:
    """Fractional billable minutes for one call (per second, 10s minimum)."""
    return voice_sim_seconds_to_minutes(billable_voice_sim_seconds(duration_seconds))
