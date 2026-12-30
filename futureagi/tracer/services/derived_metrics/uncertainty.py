"""Design-based uncertainty for persisted derived-metric rollups.

Every rollup row carries a standard error and a two-sided 95% interval when the
frozen snapshot holds enough design information, and an explicit
``not_estimable`` status with a reason when it does not. Nothing is guessed: a
missing population size, a stratum with a single sampled unit, a snapshot that
predates design capture or a mix of designs all produce no interval.

Estimators (PSU = the metric's selection unit, so spans inside a session are
clustered correctly). For a ratio or mean ``R = sum(w*y) / sum(w*x)`` with
``w = 1/p``, the linearized variable is ``u = y - R*x``; for a total (``sum``,
``count_if``) ``u = y`` and the divisor ``X`` is 1.

``stratified_wor_fpc`` (closed cohorts). A closed sampling window draws a fixed
``n_h = p_h * N_h`` units without replacement inside each stratum, and both
``p_h`` and the stratum ``population_size`` ``N_h`` are persisted with every
sampled result::

    V = 1/X^2 * sum_h (1 - p_h) * n_h/(n_h - 1)
            * [ sum_i (w_i u_i)^2 - (sum_i w_i u_i)^2 / n_h ]

The sum runs over the units of the group; sampled units outside the group (a
narrower window, a filter, a rollup group or a unit whose inputs are missing)
contribute ``u = 0``, which is the standard domain estimator. A stratum with
``p_h = 1`` is a census and contributes no variance.

``poisson`` (live policies). A live policy keeps each unit independently by a
hash threshold with probability ``p_i``, so the design is Poisson sampling::

    V = 1/X^2 * sum_i (1 - p_i) * (w_i u_i)^2

``iid_units`` (unweighted ratios and means). There is no sampling design, so this
is a model-based interval that treats the window's units as independent draws
from the underlying process (the delta method on unit-level sums)::

    V = 1/X^2 * m/(m - 1) * sum_i (u_i - mean(u))^2

An unweighted total of every unit in the window is an exact count, so it has no
sampling interval (``unweighted_total``).

Intervals use ``t(0.975, df)``. For closed designs, ``df`` is the minimum
``m_h - 1`` across non-certainty strata, where ``m_h`` is the number of valid
observed units in this group. This conservative lower bound on the
Welch-Satterthwaite effective df does not pool an unrelated stratum's degrees
of freedom. Domain padding and certainty strata add none. Live designs use
``sampled_units - 1`` (only p < 1); iid designs use ``valid_units - 1``.
An all-census group needs no estimated variance or t multiplier. Its internal df
is 0; the persisted/API df is null (not applicable), preserving the public
contract of null or a positive number of degrees.
These remain approximate intervals, not universal coverage guarantees.

* ``wilson`` for rates proven by the saved formula (an indicator numerator
  inside an indicator denominator, e.g. ``mean(y > 0)`` or
  ``ratio((y > 0) and (x > 0), x > 0)``). Arbitrary numeric inputs have no
  population bound even when their observed sample is all zero/one. The
  compiler re-derives this proof from immutable definition text, and the
  observed-range check is only a defensive guard, never proof. The Wilson
  score interval uses the design-effective sample size ``n* = p(1-p)/V``.
  At zero or numerically negligible variance, a boundary interval is supported
  only at value 0 or 1 under the iid model, or for one valid weighted stratum
  with a single inclusion probability. The zero-variance fallback uses the Kish
  size of that stratum's denominator units, not a mixture of strata. Multiple
  valid strata (even at equal sampling fractions) or heterogeneous probabilities
  withhold degenerate inference as ``unstable_variance``. Observed unanimity
  does not establish a common population rate across strata, and census units
  cannot supply evidence about another stratum's unobserved outcomes. A
  design-aware mixed-stratum boundary interval is not implemented. Wilson stays
  inside [0, 1], but neither it nor the fallback guarantees universal coverage.
* ``wald_t`` otherwise: ``value +/- t * SE``. Without census proof, zero or
  numerically negligible variance withholds this interval (``unstable_variance``).
  This includes an all-zero sample: no observed events do not establish that the
  population total is zero. The point estimate remains valid; no boundary-aware
  total interval is implemented.

The separate pre-pooling support gate (``support.py``) requires actual conditional
outcomes or numeric component/residual variation in EACH sampled stratum. Positive
pooled variance, a large Kish size or a census event cannot replace that evidence.
Only the narrowly retained homogeneous boundary and formula-proven identities
waive absent rate tails. Support failures use ``unstable_variance``; they preserve
points, diagnostic effective sizes and default point alerts. Positive support is
necessary, not sufficient for calibrated coverage under arbitrary distributions.

A weighted window whose raw frozen rows were all kept with certainty (p = 1) is a
census: its standard error is 0 and its interval is the value itself. Incomplete
sampled rows must never disappear to create apparent certainty.

The interval covers sampling error only: evaluator (judge) error is not modelled.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

CONFIDENCE_LEVEL = 0.95
Z_975 = 1.959963984540054

# Exact two-sided 95% Student t quantiles for df 1..60 (scipy.stats.t.ppf(0.975)).
# Include df=49 so small rare-event total intervals match the centered numeric
# oracle even at their lower endpoint. Above 60 use the Cornish-Fisher expansion.
T_975 = (
    12.7062047362,
    4.30265272975,
    3.18244630528,
    2.7764451052,
    2.57058183564,
    2.44691185114,
    2.36462425159,
    2.3060041352,
    2.2621571628,
    2.22813885199,
    2.20098516009,
    2.17881282967,
    2.16036865646,
    2.14478668792,
    2.13144954556,
    2.11990529922,
    2.10981557783,
    2.10092204024,
    2.09302405441,
    2.08596344727,
    2.07961384473,
    2.0738730679,
    2.06865761042,
    2.06389856163,
    2.05953855275,
    2.05552943864,
    2.05183051648,
    2.0484071418,
    2.04522964213,
    2.0422724563,
    2.0395134464,
    2.03693334346,
    2.03451529745,
    2.03224450932,
    2.03010792825,
    2.02809400098,
    2.02619246303,
    2.02439416391,
    2.02269092004,
    2.02107539031,
    2.01954097044,
    2.01808170282,
    2.01669219923,
    2.01536757444,
    2.01410338888,
    2.01289559892,
    2.01174051373,
    2.01063475762,
    2.00957523713,
    2.0085591121,
    2.00758377032,
    2.00664680506,
    2.00574599532,
    2.00487928819,
    2.00404478329,
    2.00324071885,
    2.00246545929,
    2.00171748415,
    2.00099537809,
    2.00029782201,
)

_Z = Z_975
_G = (
    (_Z**3 + _Z) / 4,
    (5 * _Z**5 + 16 * _Z**3 + 3 * _Z) / 96,
    (3 * _Z**7 + 19 * _Z**5 + 17 * _Z**3 - 15 * _Z) / 384,
    (79 * _Z**9 + 776 * _Z**7 + 1482 * _Z**5 - 1920 * _Z**3 - 945 * _Z) / 92160,
)

CI_METHODS = ("stratified_wor_fpc", "poisson", "iid_units")
_METHODS = {
    "closed": "stratified_wor_fpc",
    "live": "poisson",
    "unweighted": "iid_units",
}
CI_INTERVALS = ("wilson", "wald_t")
CI_STATUSES = ("ok", "not_estimable")
# Why an interval is absent, in the order they are checked.
CI_REASONS = (
    "no_value",
    "design_not_captured",
    "mixed_design",
    "unweighted_total",
    "fewer_than_two_units",
    "population_size_missing",
    "inconsistent_stratum_design",
    "single_unit_stratum",
    "no_degrees_of_freedom",
    "non_finite",
    "unstable_variance",
)
# A rollup row persisted before intervals existed (API only; the SQL view shows
# its empty ci_status as stored).
NOT_COMPUTED = "not_computed"


def t_quantile_975(df: int) -> float:
    """Two-sided 95% Student t multiplier for ``df`` degrees of freedom."""
    if df < 1:
        raise ValueError("Degrees of freedom must be at least 1.")
    if df <= len(T_975):
        return T_975[df - 1]
    # int ** int is typed Any (a negative power is a float); this is a float.
    value: float = _Z + sum(term / df ** (power + 1) for power, term in enumerate(_G))
    return value


def _divide(numerator: float, denominator: float) -> float:
    """IEEE division: a zero denominator gives NaN or an infinity."""
    if denominator:
        return numerator / denominator
    if numerator == 0 or math.isnan(numerator):
        return math.nan
    return math.copysign(math.inf, numerator)


def _root(value: float) -> float:
    return math.sqrt(value) if value > 0 or math.isnan(value) else 0.0


def _variance(group: Mapping[str, Any], design: str, r: float) -> tuple[float, float]:
    """``(variance, scale)`` of the linearized total, before the 1/X^2 divisor.

    ``scale`` is the sum of the absolute terms: a variance far below it is
    rounding noise, not evidence.
    """

    def form(prefix: str) -> tuple[float, float]:
        yy, xy, xx = (group[f"{prefix}_{name}"] for name in ("yy", "xy", "xx"))
        return (
            yy - 2 * r * xy + r * r * xx,
            abs(yy) + abs(2 * r * xy) + abs(r * r * xx),
        )

    if design == "unweighted":
        m = group["valid_count"]
        squares, scale = form("b")
        total = group["weighted_n"] - r * group["weighted_d"]
        return _divide(m, m - 1) * (squares - _divide(total * total, m)), scale
    if design == "closed":
        within, scale = form("d")
        between, more = form("e")
        return within - between, scale + more
    return form("c")


def uncertainty(
    group: Mapping[str, Any], *, ratio_kind: bool, rate_eligible: bool = False
) -> dict[str, Any]:
    """The nine persisted columns of one group.

    ``group`` is ``parts.combine_parts``'s per-group total with its point
    ``value`` and ``status``. The reasons are checked in ``CI_REASONS`` order.
    """
    low, high = group["design_low"], group["design_high"]
    design = low if low == high else "mixed"
    valid = group["valid_count"]
    kish = _divide(group["sum_w"] * group["sum_w"], group["sum_w2"])
    result: dict[str, Any] = {
        "std_error": None,
        "ci_low": None,
        "ci_high": None,
        "effective_n": kish if valid > 0 and math.isfinite(kish) else None,
        "ci_df": None,
        "ci_method": _METHODS.get(design, ""),
        "ci_status": "not_estimable",
        "ci_reason": "",
        "ci_interval": "",
    }
    census = design in {"closed", "live"} and group["census_disqualifiers"] == 0
    df = {
        "closed": group["sampled_stratum_df"],
        "live": max(group["sampled"] - 1, 0),
    }.get(design, valid - 1)

    def before_estimate() -> str:
        if group["status"] != "ok":
            return "no_value"
        if not design:
            return "design_not_captured"
        if design not in _METHODS:
            return "mixed_design"
        if design == "unweighted" and not ratio_kind:
            return "unweighted_total"
        if not census and valid < 2:
            return "fewer_than_two_units"
        if design == "closed":
            if group["population_missing"] > 0:
                return "population_size_missing"
            if group["inconsistent_strata"] > 0:
                return "inconsistent_stratum_design"
            if group["singleton_strata"] > 0:
                return "single_unit_stratum"
        if not census and df < 1:
            return "no_degrees_of_freedom"
        return ""

    if reason := before_estimate():
        return {**result, "ci_reason": reason}
    v = group["value"]
    r = _divide(group["weighted_n"], group["weighted_d"]) if ratio_kind else 0.0
    x = group["weighted_d"] if ratio_kind else 1.0
    rate = ratio_kind and rate_eligible and group["non_binary"] == 0
    # A pooled Kish size is not evidence about unobserved outcomes in another
    # stratum. Even equal fractions do not prove a common rate.
    homogeneous = v in (0, 1) and (
        design == "unweighted"
        or (
            group["strata"] == 1
            and group["probability_low"] == group["probability_high"]
        )
    )
    variance, scale = _variance(group, design, r)
    se = _divide(_root(variance), abs(x))
    t = t_quantile_975(max(df, 1))
    wilson = rate and not census
    if wilson:
        wn = (
            _divide(v * (1 - v), se * se)
            if se > 0
            else _divide(group["weighted_d"] * group["weighted_d"], group["b_xx"])
        )
        k = _divide(t * t, wn)
        center = (v + k / 2) / (1 + k)
        half = t / (1 + k) * _root(_divide(v * (1 - v), wn) + _divide(k, 4 * wn))
        lo, hi = center - half, center + half
    else:
        lo, hi = v - t * se, v + t * se
    if not all(math.isfinite(value) for value in (se, lo, hi)):
        return {**result, "ci_reason": "non_finite"}
    if not census:
        unsupported = group["support_bad"] or (
            group["support_missing_tail"] and not homogeneous
        )
        degenerate = variance <= 1e-12 * scale and not (rate and homogeneous)
        if unsupported or degenerate:
            return {**result, "ci_reason": "unstable_variance"}
    return {
        **result,
        "std_error": se,
        "ci_low": lo,
        "ci_high": hi,
        "ci_df": None if census else df,
        "ci_status": "ok",
        "ci_interval": "wilson" if wilson else "wald_t",
    }
