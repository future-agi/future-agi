"""Durations as the gateway reads them (Go's time.ParseDuration)."""

import re
from decimal import Decimal

_UNIT_NANOSECONDS = {
    "ns": 1,
    "us": 10**3,
    "µs": 10**3,  # U+00B5
    "μs": 10**3,  # U+03BC
    "ms": 10**6,
    "s": 10**9,
    "m": 60 * 10**9,
    "h": 3600 * 10**9,
}
_PART = r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(ns|us|µs|μs|ms|s|m|h)"
_DURATION = re.compile(rf"([+-]?)((?:{_PART})+)")
_MAX_NANOSECONDS = 2**63 - 1


def go_duration_seconds(value):
    """``value`` in seconds, or None when the gateway cannot read it."""
    if not isinstance(value, str):
        return None
    if value in ("0", "+0", "-0"):
        return Decimal(0)
    match = _DURATION.fullmatch(value)
    if match is None:
        return None
    total = sum(
        Decimal(number) * _UNIT_NANOSECONDS[unit]
        for number, unit in re.findall(_PART, match[2])
    )
    if total > _MAX_NANOSECONDS:
        return None
    seconds = total / 10**9
    return -seconds if match[1] == "-" else seconds
