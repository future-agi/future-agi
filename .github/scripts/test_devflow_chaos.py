"""Smoke tests for the batch train chaos simulator (devflow_chaos.py).

Fast and deterministic: short synthetic worlds. Each planted mutant of the
train must trip its invariant, so a green run here means the checker can
see the class of bug it claims to see.

    python3 .github/scripts/test_devflow_chaos.py
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PYTHONHASHSEED", "0")

import devflow_chaos as C  # noqa: E402

T = C.T


def world(scale=0.0, faults=None, days=0.2, quiet=0.15, **over):
    p = C.Params(scale, days_active=days, days_quiet=quiet, inflow_per_day=155, initial_ready=24, **over)
    return C.simulate(3, p, faults=faults)


def invs(res) -> set:
    return {v["inv"] for v in res["violations"]}


SAFETY = {"I1", "I2", "I4", "I9", "I7b"}


class FaultFree(unittest.TestCase):
    def test_lands_with_no_safety_violation(self):
        res = world()
        self.assertGreater(res["metrics"]["landed"], 10)
        self.assertFalse(invs(res) & SAFETY, res["violations"][:3])

    def test_a_seed_replays_exactly(self):
        a, b = world(days=0.1, quiet=0.05), world(days=0.1, quiet=0.05)
        self.assertEqual(a["trace"], b["trace"])
        self.assertEqual(a["metrics"]["landed"], b["metrics"]["landed"])


class Mutants(unittest.TestCase):
    """Each mutant breaks one promise; its invariant must see it."""

    def test_held_pull_requests_batched_trip_i4(self):
        real = T.exclusion

        def ignore_holds(m, *a, **k):
            m = {**m, "labels": m["labels"] - set(T.HOLD_LABELS)}
            return real(m, *a, **k)

        # Both lines of defence off: the rule, and open_rollup's fresh read.
        with mock.patch.object(T, "exclusion", ignore_holds), \
                mock.patch.object(T.Live, "fresh_members", lambda self, numbers: None):
            res = world(p_hold_label=0.5)
        self.assertIn("I4", invs(res))

    def test_solo_without_its_full_run_trips_i9(self):
        with mock.patch.object(T.Live, "full_run_gap", lambda self, head: (None, None)):
            res = world(p_high=0.5, p_metrics_scoped=1.0)
        self.assertIn("I9", invs(res))

    def test_rollup_built_while_base_red_trips_i7b(self):
        faults = [{"t": 1200, "kind": "base_false", "k": 0, "x": 0.0, "y": 0.0}]
        with mock.patch.object(T.GitHub, "base_red", lambda self: []):
            res = world(faults=faults, f_base_false_min=(240, 240))
        self.assertIn("I7b", invs(res))

    def test_eviction_on_the_first_flake_trips_i2(self):
        def evict_at_once(manifest, failure, signal="checks"):
            if len(manifest["members"]) == 1:
                m = manifest["members"][0]
                return {"action": "evict", "pr": m["pr"], "sha": m["head_sha"]}
            mid = (len(manifest["members"]) + 1) // 2
            return {"action": "split", "halves": [[m["pr"] for m in manifest["members"][:mid]],
                                                   [m["pr"] for m in manifest["members"][mid:]]]}

        with mock.patch.object(T, "on_red", evict_at_once):
            res = world(scale=1.0, faults=[], p_infra=0.4, p_red=0.0, days=0.3)
        self.assertIn("I2", invs(res))


class LiveFinding(unittest.TestCase):
    """8 Dec 2026, run 48072608338: three ticks in a row each hit one API
    timeout (13:50, 13:59, 14:03Z), and the loop ended. A burst of timeouts
    must never end it (GitHub.request retries reads; run_cmd never stops on
    a transient error)."""

    def test_a_timeout_burst_never_ends_the_loop(self):
        faults = [{"t": 1800, "kind": "timeout_burst", "k": 0, "x": 0.0, "y": 0.0, "dur": 900}]
        res = world(faults=faults, days=0.15, quiet=0.05)
        self.assertNotIn("I12", invs(res))
        self.assertEqual(res["metrics"]["loop_deaths"], 0)

    def test_5xx_and_timeout_windows_never_end_the_loop(self):
        faults = [{"t": 1200 + 600 * i, "kind": kind, "k": i, "x": 0.5, "y": 0.9, "dur": 600}
                  for i, kind in enumerate(("api5xx", "timeout", "api403", "timeout"))]
        res = world(scale=1.0, faults=faults, days=0.15, quiet=0.05, api_p=0.3)
        self.assertNotIn("I12", invs(res))


if __name__ == "__main__":
    unittest.main()
