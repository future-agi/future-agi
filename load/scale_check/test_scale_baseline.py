"""The stored baseline: five clean runs, median, a 15% variance gate, no silent upward ratchet,
and never a run that was interrupted."""

import copy
import json
import pathlib
import tempfile
import unittest

import scale_baseline as baseline
import scale_budgets
import scale_fixtures as fx
import scale_metrics as metrics

HERE = pathlib.Path(__file__).resolve().parent

B = scale_budgets.load()


def runs(journey="j1", hold=None, **extra):
    """Five clean bundles; `hold` is a list of five write-hold p95 values."""
    out = []
    for i in range(5):
        b = fx.bundle(journey)
        b["run"]["run_id"] = f"{journey}-{i}"
        if hold is not None:
            b = fx.mutate(b, "load.phases.hold.requests.0.p95_ms", hold[i])
        for path, values in extra.items():
            b = fx.mutate(b, path.replace("__", "."), values[i])
        out.append(b)
    return out


def lock(bundles, **kw):
    return baseline.lock(bundles, B, locked_at="2026-12-20T00:00:00Z", **kw)


class Metrics(unittest.TestCase):
    def test_latency_is_the_slowest_gated_row_per_phase_and_class(self):
        m = metrics.extract(fx.bundle("j1"))
        self.assertEqual(m["latency.hold.write.p95_ms"], 180.0)
        self.assertEqual(m["latency.burst.write.p95_ms"], 260.0)

    def test_series_are_named_by_their_class(self):
        m = metrics.extract(fx.bundle("j6"))
        self.assertEqual(m["latency.hold.gateway_overhead.p95_ms"], 90.0)
        self.assertEqual(m["latency.hold.span_ingest.p95_ms"], 180.0)

    def test_a_series_at_the_sample_floor_is_measured(self):
        b = fx.mutate(fx.bundle("j6"), "load.series.gateway_overhead_ms.hold.count", 20)
        self.assertIn("latency.hold.gateway_overhead.p95_ms", metrics.extract(b))
        b = fx.mutate(fx.bundle("j6"), "load.series.gateway_overhead_ms.hold.count", 19)
        self.assertNotIn("latency.hold.gateway_overhead.p95_ms", metrics.extract(b))

    def test_connections_drain_and_rates(self):
        m = metrics.extract(fx.bundle("j1"))
        self.assertEqual(m["postgres.total_connections_peak"], 150.0)
        self.assertEqual(m["drain.seconds"], 60.0)
        self.assertAlmostEqual(m["work.reaped_pct"], 0.1)
        self.assertAlmostEqual(m["work.failed_pct"], 0.2)

    def test_under_sampled_rows_are_left_out(self):
        b = fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.0.count", 5)
        self.assertEqual(metrics.extract(b)["latency.hold.write.p95_ms"], 45.0)


class Lock(unittest.TestCase):
    def test_five_clean_runs_lock_at_the_median(self):
        locked = lock(runs(hold=[170.0, 190.0, 180.0, 175.0, 185.0]))
        self.assertEqual(locked["metrics"]["latency.hold.write.p95_ms"], 180.0)
        self.assertEqual(locked["journey"], "j1")
        self.assertEqual(locked["schema"], "scale-baseline/1")
        self.assertEqual(locked["locked_at"], "2026-12-20T00:00:00Z")
        self.assertEqual(locked["runs"], ["j1-0", "j1-1", "j1-2", "j1-3", "j1-4"])

    def test_the_baseline_carries_the_implementation_and_version_labels(self):
        locked = lock(runs())
        self.assertEqual(locked["implementation"], "python-django")
        self.assertEqual(locked["version"], "b" * 40)

    def test_probe_numbers_are_stored_for_reference(self):
        locked = lock(runs())
        self.assertEqual(locked["probes"]["main_content_p95_ms"], 1200.0)

    def refused(self, bundles):
        with self.assertRaises(baseline.LockRefused) as caught:
            lock(bundles)
        return caught.exception.code

    def test_it_takes_exactly_five_runs(self):
        self.assertEqual(self.refused(runs()[:4]), "wrong_count")
        self.assertEqual(self.refused(runs() + runs()[:1]), "wrong_count")

    def test_it_refuses_runs_of_different_journeys(self):
        mixed = runs()
        mixed[4] = fx.bundle("j2")
        self.assertEqual(self.refused(mixed), "mixed_labels")

    def test_it_refuses_runs_of_different_implementations_or_versions(self):
        a = runs()
        a[2]["run"]["implementation"] = "rust"
        self.assertEqual(self.refused(a), "mixed_labels")
        b = runs()
        b[2]["run"]["version"] = "c" * 40
        self.assertEqual(self.refused(b), "mixed_labels")

    def test_it_refuses_a_run_without_an_implementation_label(self):
        a = runs()
        for x in a:
            x["run"]["implementation"] = ""
        self.assertEqual(self.refused(a), "unlabelled")

    def test_an_interrupted_run_is_never_part_of_a_baseline(self):
        a = runs()
        a[1]["run"]["outcome"] = "interrupted"
        a[1]["run"]["exit_code"] = 75
        self.assertEqual(self.refused(a), "interrupted_run")

    def test_a_run_that_fails_a_gate_is_never_part_of_a_baseline(self):
        a = runs(drain__in_flight=[0, 0, 1, 0, 0])
        self.assertEqual(self.refused(a), "failing_run")

    def test_the_refusal_names_the_failing_gate(self):
        a = runs(drain__in_flight=[0, 0, 1, 0, 0])
        with self.assertRaises(baseline.LockRefused) as caught:
            lock(a)
        self.assertIn("drain.in_flight", str(caught.exception))

    def test_a_spread_of_fifteen_percent_of_the_median_is_allowed(self):
        self.assertEqual(
            lock(runs(hold=[90.0, 100.0, 100.0, 100.0, 105.0]))["metrics"][
                "latency.hold.write.p95_ms"
            ],
            100.0,
        )

    def test_a_wider_spread_is_refused_and_names_the_metric(self):
        a = runs(hold=[90.0, 100.0, 100.0, 100.0, 106.0])
        self.assertEqual(self.refused(a), "variance")
        with self.assertRaises(baseline.LockRefused) as caught:
            lock(a)
        self.assertIn("latency.hold.write.p95_ms", str(caught.exception))

    def test_a_baseline_may_sit_at_eighty_percent_of_its_ceiling(self):
        # ceiling 1500; 1.25 x 1200 = 1500
        locked = lock(runs(hold=[1200.0] * 5))
        self.assertEqual(locked["metrics"]["latency.hold.write.p95_ms"], 1200.0)

    def test_a_baseline_that_would_need_a_higher_ceiling_is_refused(self):
        a = runs(hold=[1201.0] * 5)
        self.assertEqual(self.refused(a), "ratchet")
        with self.assertRaises(baseline.LockRefused) as caught:
            lock(a)
        self.assertIn("performance", str(caught.exception).lower())

    def test_lock_does_not_change_its_input(self):
        a = runs()
        before = copy.deepcopy(a)
        lock(a)
        self.assertEqual(a, before)


class Store(unittest.TestCase):
    def test_save_then_load_round_trips(self):
        locked = lock(runs())
        with tempfile.TemporaryDirectory() as tmp:
            path = baseline.save(tmp, locked)
            self.assertEqual(path.name, "j1.json")
            self.assertEqual(baseline.load(tmp, "j1"), locked)

    def test_the_file_is_stable_text(self):
        locked = lock(runs())
        with tempfile.TemporaryDirectory() as tmp:
            baseline.save(tmp, locked)
            text = (pathlib.Path(tmp) / "j1.json").read_text()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text, json.dumps(locked, indent=2, sort_keys=True) + "\n")

    def test_a_missing_baseline_loads_as_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(baseline.load(tmp, "j3"))

    def test_a_baseline_with_the_wrong_schema_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "j1.json").write_text(
                json.dumps({"schema": "scale-baseline/9", "journey": "j1"})
            )
            with self.assertRaises(baseline.BaselineError):
                baseline.load(tmp, "j1")

    def test_a_baseline_filed_under_another_journey_is_refused(self):
        locked = lock(runs("j2"))
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "j1.json").write_text(json.dumps(locked))
            with self.assertRaises(baseline.BaselineError):
                baseline.load(tmp, "j1")

    def test_the_checked_in_baselines_folder_holds_only_valid_baselines(self):
        folder = HERE / "baselines"
        for path in sorted(folder.glob("*.json")):
            with self.subTest(path=path.name):
                self.assertIsNotNone(baseline.load(folder, path.stem))


class StoreEdges(unittest.TestCase):
    def test_save_makes_missing_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = baseline.save(pathlib.Path(tmp) / "a" / "b", lock(runs()))
            self.assertTrue(path.is_file())

    def test_a_baseline_file_that_is_not_an_object_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "j1.json").write_text("[]")
            with self.assertRaises(baseline.BaselineError):
                baseline.load(tmp, "j1")

    def test_the_lock_refusal_lists_only_the_gates_that_did_not_pass(self):
        with self.assertRaises(baseline.LockRefused) as caught:
            lock(runs(drain__in_flight=[0, 0, 1, 0, 0]))
        self.assertIn("drain.in_flight", str(caught.exception))
        self.assertNotIn("probes.recorded", str(caught.exception))
        self.assertNotIn("latency.hold.write", str(caught.exception))

    def zero(self, values):
        out = runs()
        for i, v in enumerate(values):
            out[i] = fx.mutate(out[i], "load.phases.hold.requests.0.p95_ms", v)
            out[i] = fx.mutate(out[i], "load.phases.hold.requests.1.p95_ms", v)
        return out

    def test_a_p95_that_is_zero_every_time_locks_without_dividing_by_zero(self):
        self.assertEqual(
            lock(self.zero([0.0] * 5))["metrics"]["latency.hold.write.p95_ms"], 0.0
        )

    def test_a_p95_that_moves_off_a_zero_median_is_refused(self):
        with self.assertRaises(baseline.LockRefused) as caught:
            lock(self.zero([0.0, 0.0, 0.0, 0.0, 10.0]))
        self.assertEqual(caught.exception.code, "variance")

    def test_only_p95_metrics_are_held_to_the_spread(self):
        a = runs(drain__drain_seconds=[10.0, 60.0, 60.0, 60.0, 120.0])
        self.assertEqual(lock(a)["metrics"]["drain.seconds"], 60.0)


if __name__ == "__main__":
    unittest.main()
