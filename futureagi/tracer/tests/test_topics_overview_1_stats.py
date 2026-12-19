"""Topics' small statistics (tracer/services/topics/stats.py): Fisher's
exact p, Benjamini–Hochberg q-values, the Wilson interval and the rule that
decides whether a rate moved enough to show as a change; and how many of a
request's reads run at once (analytics.prefetch)."""

from __future__ import annotations

import math

import pytest
from scipy.stats import fisher_exact

from tracer.services.topics import stats


# ── fisher_p ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "k1,n1,k2,n2",
    [(61, 100, 92, 100), (3, 40, 9, 41), (0, 30, 0, 30), (30, 30, 1, 30)],
)
def test_fisher_p_matches_scipy(k1, n1, k2, n2):
    _, expected = fisher_exact([[k1, n1 - k1], [k2, n2 - k2]], alternative="two-sided")
    assert stats.fisher_p(k1, n1, k2, n2) == pytest.approx(expected)


def test_fisher_p_is_one_without_units():
    assert stats.fisher_p(0, 0, 4, 10) == 1.0
    assert stats.fisher_p(4, 10, 0, 0) == 1.0


def test_fisher_p_keeps_counts_inside_their_totals():
    # A count above its total is read as the total, never a negative cell.
    assert stats.fisher_p(12, 10, 5, 10) == pytest.approx(stats.fisher_p(10, 10, 5, 10))


# ── bh ───────────────────────────────────────────────────────────────────────
def test_bh_keeps_the_input_order_and_is_monotone():
    pvalues = [0.04, 0.001, 0.03, 0.5, 0.02]
    q = stats.bh(pvalues)
    assert len(q) == len(pvalues)
    # By hand: sorted p 0.001, 0.02, 0.03, 0.04, 0.5 → 0.005, 0.05, 0.05, 0.05, 0.5.
    assert q == pytest.approx([0.05, 0.005, 0.05, 0.5, 0.05])
    order = sorted(range(len(pvalues)), key=lambda i: pvalues[i])
    ranked = [q[i] for i in order]
    assert ranked == sorted(ranked)


def test_bh_caps_at_one_and_handles_empty_and_missing():
    assert stats.bh([]) == []
    assert stats.bh([0.9, 0.95]) == pytest.approx([0.95, 0.95])
    assert max(stats.bh([0.8, float("nan"), 0.99])) <= 1.0


# ── wilson ───────────────────────────────────────────────────────────────────
def test_wilson_bounds_hold_the_rate():
    lo, hi = stats.wilson(61, 100)
    assert 0.0 <= lo < 0.61 < hi <= 1.0
    assert lo == pytest.approx(0.5122, abs=1e-3)
    assert hi == pytest.approx(0.6998, abs=1e-3)


def test_wilson_edges():
    assert stats.wilson(0, 0) == (0.0, 1.0)
    lo, hi = stats.wilson(0, 20)
    assert lo == 0.0 and 0.0 < hi < 0.2
    lo, hi = stats.wilson(20, 20)
    assert hi == 1.0 and 0.8 < lo < 1.0
    narrow = stats.wilson(50, 100, z=1.0)
    wide = stats.wilson(50, 100, z=2.58)
    assert (narrow[1] - narrow[0]) < (wide[1] - wide[0])


# ── significant_rate_change ─────────────────────────────────────────────────
def test_a_big_change_on_enough_units_is_significant():
    assert stats.significant_rate_change(61, 100, 92, 100) is True


def test_too_few_units_on_either_side_is_not():
    assert stats.significant_rate_change(10, 29, 28, 29) is False
    assert stats.significant_rate_change(18, 30, 29, 30, min_n=30) is True
    assert stats.significant_rate_change(10, 30, 28, 29) is False


def test_a_change_under_min_points_is_not():
    # 4 points on a huge sample: tiny p, but under 5 points.
    assert stats.significant_rate_change(5600, 10000, 6000, 10000) is False
    assert stats.significant_rate_change(5500, 10000, 6000, 10000) is True
    assert (
        stats.significant_rate_change(5700, 10000, 6000, 10000, min_points=0.03) is True
    )


def test_a_given_q_replaces_the_p():
    assert stats.significant_rate_change(61, 100, 92, 100, q=0.2) is False
    assert stats.significant_rate_change(40, 100, 48, 100, q=0.05) is True
    assert not math.isnan(stats.fisher_p(40, 100, 48, 100))


def test_a_table_tested_again_is_the_same_p():
    first = stats.fisher_p(17, 120, 40, 130)
    assert stats.fisher_p(17, 120, 40, 130) == first
    _, expected = fisher_exact([[17, 103], [40, 90]], alternative="two-sided")
    assert first == pytest.approx(expected)


# ── Reads at once ────────────────────────────────────────────────────────────
def test_nested_reads_at_once_share_one_budget(monkeypatch):
    """However deep reads at once nest, one request's threads stay within
    the budget: a nested read that finds too few left reads its parts one
    after another, and every part still runs."""
    import threading
    import time

    from tracer.services.topics import analytics

    monkeypatch.setattr(analytics, "PREFETCH_BUDGET", 3)
    lock = threading.Lock()
    seen = {"running": 0, "most": 0, "done": 0, "threads": set()}

    def part():
        with lock:
            seen["running"] += 1
            seen["most"] = max(seen["most"], seen["running"])
            seen["threads"].add(threading.get_ident())
        time.sleep(0.05)
        with lock:
            seen["running"] -= 1
            seen["done"] += 1

    def parent():
        analytics.prefetch([part, part, part])

    analytics.prefetch([parent, parent, parent])

    assert seen["done"] == 9
    assert seen["most"] <= 3
    assert len(seen["threads"]) <= 3
    # The budget is the request's: none of it is left held.
    assert analytics._prefetch_slots.get() is None
