"""Necessary observed support, separate from the pooled variance estimator.

All statistics here count actual complete non-certainty selection units (or one
explicit iid sample). Certainty rows, probability weights and domain padding
never supply outcome support. State is constant-sized per existing stratum.
"""

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from tracer.services.derived_metrics.formula import Formula

# How each statistic merges; the extrema only over cells with a supporting unit.
# Merge them only for the explicitly unweighted iid model: weighted designs must
# test each frozen stratum before pooling its failure flag.
SUPPORT_REDUCERS = {
    "m": "sum",
    "q": "sum",
    "success": "sum",
    "failure": "sum",
    "n_min": "min",
    "n_max": "max",
    "d_min": "min",
    "d_max": "max",
    "n": "sum",
    "d": "sum",
    "nn": "sum",
    "nd": "sum",
    "abs_nd": "sum",
    "dd": "sum",
}


def exact_sum(values: Iterable[float]) -> float:
    """The correctly rounded sum, whatever the order; IEEE rules past overflow."""
    values = list(values)
    try:
        return math.fsum(values)
    except (OverflowError, ValueError):
        return float(sum(values))


def support_statistics(units: Sequence[tuple[float, float]]) -> dict[str, float]:
    """``support_*`` columns of one cell from its supporting units' ``(n, d)``."""
    ns, ds = [n for n, _ in units], [d for _, d in units]
    return {
        "support_m": len(units),
        "support_q": sum(1 for d in ds if d == 1),
        "support_success": sum(1 for n, d in units if d == 1 and n == 1),
        "support_failure": sum(1 for n, d in units if d == 1 and n == 0),
        "support_n_min": min(ns, default=0.0),
        "support_n_max": max(ns, default=0.0),
        "support_d_min": min(ds, default=0.0),
        "support_d_max": max(ds, default=0.0),
        "support_n": exact_sum(ns),
        "support_d": exact_sum(ds),
        "support_nn": exact_sum(n * n for n in ns),
        "support_nd": exact_sum(n * d for n, d in units),
        "support_abs_nd": exact_sum(abs(n * d) for n, d in units),
        "support_dd": exact_sum(d * d for d in ds),
    }


def support_failure(formula: Formula, cell: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return (hard failure, absent tail); only the latter can use boundary fallback.

    ``cell`` holds the ``support_*`` columns of one frozen stratum, or the pooled
    iid sample. A proportionality fact may waive a residual check, not design or
    component checks. Structural rate 0/1 identities have no unknown conditional
    tail. They still need two complete units and the existing numerical/boundary
    policy.
    """
    if cell["support_m"] < 2:
        return True, _missing_tail(formula, cell)
    if formula.rate_eligible:
        waived = formula.proportionality in (0, 1)
        return (
            not waived and cell["support_q"] < 2,
            _missing_tail(formula, cell),
        )
    ratio = formula.kind in {"mean", "ratio"}
    if (
        formula.numerator_constant is None
        and cell["support_n_min"] == cell["support_n_max"]
    ):
        return True, False
    if not ratio:
        return False, False
    if (
        formula.denominator_constant is None
        and cell["support_d_min"] == cell["support_d_max"]
    ):
        return True, False
    if formula.proportionality is not None:
        return False, False
    # Expanded moments can cancel or overflow: that is an abstention, not
    # evidence for proportionality.
    if cell["support_d"] == 0:
        return True, False
    r = cell["support_n"] / cell["support_d"]
    nn, nd, dd = cell["support_nn"], cell["support_nd"], cell["support_dd"]
    residual = nn - 2 * r * nd + r * r * dd
    scale = nn + 2 * abs(r) * cell["support_abs_nd"] + r * r * dd
    finite = all(math.isfinite(value) for value in (r, residual, scale))
    return not finite or residual <= 1e-12 * scale, False


def _missing_tail(formula: Formula, cell: Mapping[str, Any]) -> bool:
    """Whether a proven rate has seen only one of its two outcomes."""
    return (
        formula.rate_eligible
        and formula.proportionality not in (0, 1)
        and (cell["support_success"] == 0 or cell["support_failure"] == 0)
    )
