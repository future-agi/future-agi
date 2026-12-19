"""The small statistics Topics tests every change with (CONTRACT §2.2.3).

- ``fisher_p``: two-sided Fisher exact test of two rates.
- ``bh``: Benjamini–Hochberg q-values, in the order the p-values came in.
- ``wilson``: the Wilson score interval of a rate.
- ``significant_rate_change``: whether a rate moved by enough, on enough
  units, with a small enough p (or q) to show it as a change.
"""

from __future__ import annotations

import functools
import math

# A change is shown only when its p (or BH q) is under this.
SIGNIFICANCE = 0.1
# How many Fisher tests are kept (``_fisher``).
FISHER_MEMO = 16384


def fisher_p(k1: int, n1: int, k2: int, n2: int) -> float:
    """The two-sided Fisher exact p of k1 in n1 against k2 in n2; 1.0 when
    either side has no units."""
    n1, n2 = int(n1 or 0), int(n2 or 0)
    if n1 <= 0 or n2 <= 0:
        return 1.0
    k1 = min(max(int(k1 or 0), 0), n1)
    k2 = min(max(int(k2 or 0), 0), n2)
    return _fisher(k1, n1, k2, n2)


@functools.lru_cache(maxsize=FISHER_MEMO)
def _fisher(k1: int, n1: int, k2: int, n2: int) -> float:
    """``fisher_p`` of clamped counts, kept: a page's cards and a re-ranking
    test the same tables again, and each test costs milliseconds."""
    # Imported here: the Topics views import this module, and scipy must stay
    # off the Django startup path (tfc/tests/test_startup_import_graph.py).
    from scipy.stats import fisher_exact

    _, p = fisher_exact([[k1, n1 - k1], [k2, n2 - k2]], alternative="two-sided")
    p = float(p)
    if math.isnan(p):
        return 1.0
    return min(1.0, max(0.0, p))


def bh(pvalues: list[float]) -> list[float]:
    """Benjamini–Hochberg q-values in the input order: monotone in p and
    capped at 1."""
    values = [1.0 if p is None or math.isnan(float(p)) else float(p) for p in pvalues]
    m = len(values)
    if not m:
        return []
    order = sorted(range(m), key=lambda i: values[i])
    q = [1.0] * m
    running = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        running = min(running, values[i] * m / rank)
        q[i] = min(1.0, running)
    return q


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """The Wilson score interval of k in n; (0.0, 1.0) with no units."""
    n = int(n or 0)
    if n <= 0:
        return (0.0, 1.0)
    k = min(max(int(k or 0), 0), n)
    p = k / n
    z2 = z * z
    denominator = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denominator
    return (max(0.0, centre - half), min(1.0, centre + half))


def significant_rate_change(
    k1, n1, k0, n0, *, min_points=0.05, min_n=30, q=None
) -> bool:
    """True when both sides hold at least ``min_n`` units, the rate moved by
    at least ``min_points`` (a fraction: 0.05 is 5 points), and the change's
    q (when given, else its Fisher p) is under 0.1."""
    n1, n0 = int(n1 or 0), int(n0 or 0)
    if n1 < min_n or n0 < min_n:
        return False
    if abs(k1 / n1 - k0 / n0) < min_points - 1e-12:
        return False
    test = q if q is not None else fisher_p(k1, n1, k0, n0)
    return test < SIGNIFICANCE
