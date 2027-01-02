"""The small statistics Topics tests every change with (CONTRACT §2.2.3).

- ``fisher_p``: two-sided Fisher exact test of two rates.
- ``bh``: Benjamini–Hochberg q-values, in the order the p-values came in.
- ``apart``: which groups of a whole have another rate than its rest.
- ``wilson``: the Wilson score interval of a rate.
- ``significant_rate_change``: whether a rate moved by enough, on enough
  units, with a small enough p (or q) to show it as a change.
"""

from __future__ import annotations

import functools
import math
import threading

import structlog

logger = structlog.get_logger(__name__)

# A change is shown only when its p (or BH q) is under this.
SIGNIFICANCE = 0.1
# How many Fisher tests are kept (``_fisher``).
FISHER_MEMO = 16384
# scipy is imported once per process, by one thread at a time (``warm``).
_SCIPY_LOCK = threading.Lock()
_WARM_LOCK = threading.Lock()
_WARM = {"started": False}
_SCIPY: dict = {}


def warm() -> None:
    """Imports scipy's Fisher test once per process, in a thread of its own,
    so the first read that tests a table (who is hit hardest, the cards'
    changes) does not wait seconds for the import. A Topics read calls it:
    scipy stays off the Django startup path
    (tfc/tests/test_startup_import_graph.py), and a process that never
    reads Topics never pays for it."""
    with _WARM_LOCK:
        if _WARM["started"]:
            return
        _WARM["started"] = True
    thread = threading.Thread(target=_import_scipy, name="topics-scipy", daemon=True)
    try:
        thread.start()
    except RuntimeError:  # no thread to be had: the first test imports it
        logger.warning("topics_scipy_warm_unstarted", exc_info=True)


def _import_scipy() -> None:
    try:
        _fisher_exact()
    except Exception:  # noqa: BLE001 - the first test imports it again
        logger.warning("topics_scipy_warm_failed", exc_info=True)


def _fisher_exact():
    """scipy's ``fisher_exact``, imported under a lock: one thread imports
    it (the warm one, or the first test), any other waits for it."""
    found = _SCIPY.get("fisher_exact")
    if found is None:
        with _SCIPY_LOCK:
            from scipy.stats import fisher_exact

            found = _SCIPY.setdefault("fisher_exact", fisher_exact)
    return found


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
    fisher_exact = _fisher_exact()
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


def apart(tables: list[tuple[int, int, int, int]], among: int = 1) -> list[bool]:
    """Whether each ``(k, n, k of the rest, n of the rest)``, the rate of one
    group of a whole against that of all the others, is apart by more than
    chance gives among all of the groups looked at (its BH q under
    SIGNIFICANCE). ``among``: of how many ways to group the whole this one was
    picked for its gaps, each of which had as much chance to show one."""
    found = bh([fisher_p(*table) for table in tables])
    return [q * max(1, among) < SIGNIFICANCE for q in found]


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
