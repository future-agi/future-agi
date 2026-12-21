import math
from typing import Any


def finite_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def normalized_numeric_score(value: Any, *, pass_fail: bool = False) -> float | None:
    """Read a numeric score on the unit scale, accepting percentages above one."""
    number = finite_float(value)
    if number is None:
        return None
    if pass_fail:
        return 1.0 if number > 0 else 0.0
    if number > 1:
        number /= 100.0
    return max(0.0, min(1.0, number))
