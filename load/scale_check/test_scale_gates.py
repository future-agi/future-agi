"""Each gate is shown to pass at its limit and fail just over it, so no gate is decoration.

Readings the plan leaves open are pinned here and listed in CONTRACT.md under "Readings".
"""

import copy
import unittest

import scale_budgets
import scale_fixtures as fx
import scale_gates as gates
import scale_inputs as inputs
import scale_metrics as metrics_module

B = scale_budgets.load()


def run(bundle, baseline=None, attempt=1):
    return gates.evaluate(bundle, B, baseline=baseline, attempt=attempt)


def status(report, gate_id):
    found = [g for g in report["gates"] if g["id"] == gate_id]
    assert found, f"no gate {gate_id}; have {[g['id'] for g in report['gates']]}"
    return found[0]["status"]


def detail(report, gate_id):
    return [g for g in report["gates"] if g["id"] == gate_id][0]["detail"]


def failing(report):
    return sorted(g["id"] for g in report["gates"] if g["status"] == "fail")


class CleanRuns(unittest.TestCase):
    def test_a_clean_run_passes_for_every_journey(self):
        for journey in fx.JOURNEYS:
            with self.subTest(journey=journey):
                report = run(fx.bundle(journey))
                self.assertEqual(report["verdict"], "PASS", failing(report))
                self.assertEqual(failing(report), [])

    def test_the_report_names_the_journey_and_attempt(self):
        report = run(fx.bundle("j3"), attempt=2)
        self.assertEqual((report["journey"], report["attempt"]), ("j3", 2))


class Latency(unittest.TestCase):
    def set_hold(self, journey, p95, phase="hold", row=0):
        return fx.mutate(
            fx.bundle(journey), f"load.phases.{phase}.requests.{row}.p95_ms", p95
        )

    def test_write_hold_ceiling(self):
        self.assertEqual(
            status(run(self.set_hold("j1", 1500.0)), "latency.hold.write"), "pass"
        )
        self.assertEqual(
            status(run(self.set_hold("j1", 1500.1)), "latency.hold.write"), "fail"
        )

    def test_write_burst_ceiling(self):
        self.assertEqual(
            status(run(self.set_hold("j1", 3000.0, "burst")), "latency.burst.write"),
            "pass",
        )
        self.assertEqual(
            status(run(self.set_hold("j1", 3000.1, "burst")), "latency.burst.write"),
            "fail",
        )

    def test_read_ceilings(self):
        self.assertEqual(
            status(run(self.set_hold("j5", 500.0)), "latency.hold.read"), "pass"
        )
        self.assertEqual(
            status(run(self.set_hold("j5", 500.1)), "latency.hold.read"), "fail"
        )
        self.assertEqual(
            status(run(self.set_hold("j5", 1000.0, "burst")), "latency.burst.read"),
            "pass",
        )
        self.assertEqual(
            status(run(self.set_hold("j5", 1000.1, "burst")), "latency.burst.read"),
            "fail",
        )

    def test_span_ingest_ceiling(self):
        self.assertEqual(
            status(run(self.set_hold("j6", 500.0)), "latency.hold.span_ingest"), "pass"
        )
        self.assertEqual(
            status(run(self.set_hold("j6", 500.1)), "latency.hold.span_ingest"), "fail"
        )

    def test_the_slowest_row_decides_not_the_average(self):
        report = run(self.set_hold("j1", 1600.0, row=1))
        self.assertEqual(status(report, "latency.hold.write"), "fail")

    def test_gateway_overhead_series_ceiling(self):
        ok = fx.mutate(
            fx.bundle("j6"), "load.series.gateway_overhead_ms.hold.p95_ms", 250.0
        )
        bad = fx.mutate(
            fx.bundle("j6"), "load.series.gateway_overhead_ms.hold.p95_ms", 250.1
        )
        self.assertEqual(status(run(ok), "latency.hold.gateway_overhead"), "pass")
        self.assertEqual(status(run(bad), "latency.hold.gateway_overhead"), "fail")

    def test_relay_overhead_series_ceiling(self):
        ok = fx.mutate(
            fx.bundle("j7"), "load.series.relay_overhead_ms.burst.p95_ms", 300.0
        )
        bad = fx.mutate(
            fx.bundle("j7"), "load.series.relay_overhead_ms.burst.p95_ms", 300.1
        )
        self.assertEqual(status(run(ok), "latency.burst.relay_overhead"), "pass")
        self.assertEqual(status(run(bad), "latency.burst.relay_overhead"), "fail")

    def test_a_class_with_no_ceiling_is_recorded_not_gated(self):
        b = fx.mutate(fx.bundle("j6"), "load.phases.hold.requests.2.p95_ms", 99999.0)
        report = run(b)
        self.assertEqual(report["verdict"], "PASS")

    def test_a_row_under_the_sample_floor_does_not_gate_but_is_listed(self):
        b = fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.1.count", 19)
        b = fx.mutate(b, "load.phases.hold.requests.1.p95_ms", 9000.0)
        report = run(b)
        self.assertEqual(status(report, "latency.hold.write"), "pass")
        self.assertIn("j1 aux", report["under_sampled"]["hold"])

    def test_the_sample_floor_row_counts_at_twenty(self):
        b = fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.1.count", 20)
        b = fx.mutate(b, "load.phases.hold.requests.1.p95_ms", 9000.0)
        self.assertEqual(status(run(b), "latency.hold.write"), "fail")

    def test_a_hold_with_nothing_measured_fails_instead_of_passing_empty(self):
        b = fx.bundle("j1")
        for i in (0, 1):
            b = fx.mutate(b, f"load.phases.hold.requests.{i}.count", 5)
        report = run(b)
        self.assertEqual(status(report, "coverage.hold_measured"), "fail")
        self.assertEqual(report["verdict"], "FAIL")


class Coverage(unittest.TestCase):
    def test_journey_four_without_a_fairness_reading_fails(self):
        b = fx.bundle("j4")
        del b["load"]["fairness"]
        self.assertEqual(status(run(b), "coverage.journey_required"), "fail")

    def test_journey_six_without_the_gateway_series_fails(self):
        b = fx.bundle("j6")
        b["load"]["series"] = {}
        self.assertEqual(status(run(b), "coverage.journey_required"), "fail")

    def test_journey_seven_without_the_relay_series_fails(self):
        b = fx.bundle("j7")
        del b["load"]["series"]
        self.assertEqual(status(run(b), "coverage.journey_required"), "fail")

    def test_a_series_with_too_few_samples_does_not_count_as_measured(self):
        b = fx.mutate(fx.bundle("j6"), "load.series.gateway_overhead_ms.hold.count", 19)
        self.assertEqual(status(run(b), "coverage.journey_required"), "fail")


class Fairness(unittest.TestCase):
    def test_normal_orgs_may_be_at_most_twice_the_quiet_reading(self):
        ok = fx.mutate(fx.bundle("j4"), "load.fairness.normal_p95_ms", 400.0)
        bad = fx.mutate(fx.bundle("j4"), "load.fairness.normal_p95_ms", 400.1)
        self.assertEqual(status(run(ok), "fairness.normal_vs_quiet"), "pass")
        self.assertEqual(status(run(bad), "fairness.normal_vs_quiet"), "fail")


class Errors(unittest.TestCase):
    def failures(self, kind, n, phase="hold"):
        b = fx.bundle("j1")
        return fx.mutate(b, f"load.phases.{phase}.requests.0.failures.{kind}", n)

    # fixtures have 800 requests per phase (two rows of 400)
    def test_unexpected_5xx_budget_is_half_a_percent(self):
        self.assertEqual(
            status(
                run(self.failures("unexpected_5xx", 4)), "errors.hold.unexpected_5xx"
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(self.failures("unexpected_5xx", 5)), "errors.hold.unexpected_5xx"
            ),
            "fail",
        )

    def test_unexpected_429_budget_is_one_percent(self):
        self.assertEqual(
            status(
                run(self.failures("unexpected_429", 8)), "errors.hold.unexpected_429"
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(self.failures("unexpected_429", 9)), "errors.hold.unexpected_429"
            ),
            "fail",
        )

    def test_burst_is_gated_on_its_own(self):
        self.assertEqual(
            status(
                run(self.failures("unexpected_5xx", 5, "burst")),
                "errors.burst.unexpected_5xx",
            ),
            "fail",
        )

    def test_injected_faults_and_intentional_backpressure_do_not_count(self):
        b = self.failures("injected", 200)
        b = fx.mutate(
            b, "load.phases.hold.requests.0.failures.intentional_backpressure", 200
        )
        report = run(b)
        self.assertEqual(status(report, "errors.hold.unexpected_5xx"), "pass")
        self.assertEqual(status(report, "errors.hold.unexpected_429"), "pass")

    def test_other_failures_are_gated_with_the_5xx_budget(self):
        self.assertEqual(
            status(run(self.failures("other", 4)), "errors.hold.other"), "pass"
        )
        self.assertEqual(
            status(run(self.failures("other", 5)), "errors.hold.other"), "fail"
        )


class Drain(unittest.TestCase):
    def test_anything_still_in_flight_fails(self):
        self.assertEqual(
            status(
                run(fx.mutate(fx.bundle("j1"), "drain.in_flight", 1)), "drain.in_flight"
            ),
            "fail",
        )

    def test_a_violation_in_any_check_fails_and_names_the_check(self):
        b = fx.mutate(fx.bundle("j1"), "drain.details.checks.0.violations", 1)
        report = run(b)
        self.assertEqual(status(report, "drain.checks"), "fail")
        self.assertIn(
            b["drain"]["details"]["checks"][0]["name"], detail(report, "drain.checks")
        )

    def test_a_missing_required_check_fails_instead_of_passing_as_zero(self):
        b = fx.bundle("j1")
        del b["drain"]["details"]["checks"][0]
        self.assertEqual(status(run(b), "drain.required_checks"), "fail")

    def test_a_missing_required_infra_reading_fails(self):
        b = fx.bundle("j2")
        del b["drain"]["details"]["infra"][0]
        self.assertEqual(status(run(b), "drain.required_checks"), "fail")

    def test_a_nonzero_infra_reading_fails(self):
        b = fx.mutate(fx.bundle("j4"), "drain.details.infra.0.value", 3)
        self.assertEqual(status(run(b), "drain.infra"), "fail")

    def test_a_timed_out_drain_fails(self):
        b = fx.mutate(fx.bundle("j1"), "drain.details.timed_out", True)
        self.assertEqual(status(run(b), "drain.timed_out"), "fail")

    def test_the_drain_has_five_minutes(self):
        self.assertEqual(
            status(
                run(fx.mutate(fx.bundle("j1"), "drain.drain_seconds", 300.0)),
                "drain.seconds",
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(fx.mutate(fx.bundle("j1"), "drain.drain_seconds", 300.1)),
                "drain.seconds",
            ),
            "fail",
        )

    def test_an_extra_check_the_journey_does_not_require_still_counts(self):
        b = fx.bundle("j5")
        b["drain"]["details"]["checks"].append({"name": "Extra.state", "violations": 2})
        self.assertEqual(status(run(b), "drain.checks"), "fail")

    def test_unexpected_failed_rate_is_one_percent_of_submitted_work(self):
        # submitted = in_flight + total_terminal = 1000
        ok = fx.mutate(fx.bundle("j1"), "drain.failed_count", 10)
        bad = fx.mutate(fx.bundle("j1"), "drain.failed_count", 11)
        self.assertEqual(status(run(ok), "work.failed_pct"), "pass")
        self.assertEqual(status(run(bad), "work.failed_pct"), "fail")

    def test_reaped_rate_is_half_a_percent_of_submitted_work(self):
        ok = fx.mutate(fx.bundle("j1"), "drain.reaped_count", 5)
        bad = fx.mutate(fx.bundle("j1"), "drain.reaped_count", 6)
        self.assertEqual(status(run(ok), "work.reaped_pct"), "pass")
        self.assertEqual(status(run(bad), "work.reaped_pct"), "fail")

    def test_a_run_that_submitted_nothing_fails(self):
        b = fx.mutate(fx.bundle("j1"), "drain.total_terminal", 0)
        self.assertEqual(status(run(b), "work.submitted"), "fail")

    def test_journeys_with_no_work_table_do_not_need_submitted_work(self):
        self.assertEqual(run(fx.bundle("j5"))["verdict"], "PASS")
        b = fx.mutate(fx.bundle("j5"), "drain.total_terminal", 0)
        self.assertEqual(run(b)["verdict"], "PASS")


class Resources(unittest.TestCase):
    def test_postgres_total_connections(self):
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"),
                        "resources.postgres.total_connections_peak",
                        240,
                    )
                ),
                "resources.postgres_total",
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"),
                        "resources.postgres.total_connections_peak",
                        241,
                    )
                ),
                "resources.postgres_total",
            ),
            "fail",
        )

    def test_postgres_active_plus_idle_in_transaction(self):
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"),
                        "resources.postgres.active_plus_idle_in_tx_peak",
                        180,
                    )
                ),
                "resources.postgres_active",
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"),
                        "resources.postgres.active_plus_idle_in_tx_peak",
                        181,
                    )
                ),
                "resources.postgres_active",
            ),
            "fail",
        )

    def test_clickhouse_memory_is_eighty_five_percent_of_its_limit(self):
        limit = 3 * 1024**3
        at = int(limit * 0.85)
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"), "resources.clickhouse.memory_peak_bytes", at
                    )
                ),
                "resources.clickhouse_memory",
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"),
                        "resources.clickhouse.memory_peak_bytes",
                        at + 1,
                    )
                ),
                "resources.clickhouse_memory",
            ),
            "fail",
        )

    def test_clickhouse_pool_wait_timeouts(self):
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"), "resources.clickhouse.pool_wait_timeouts", 1
                    )
                ),
                "resources.clickhouse_pool_wait",
            ),
            "fail",
        )

    def test_host_ram_is_eighty_five_percent_of_total(self):
        total = 32 * 1024**3
        at = int(total * 0.85)
        self.assertEqual(
            status(
                run(fx.mutate(fx.bundle("j1"), "resources.host.ram_peak_bytes", at)),
                "resources.host_ram",
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(
                    fx.mutate(fx.bundle("j1"), "resources.host.ram_peak_bytes", at + 1)
                ),
                "resources.host_ram",
            ),
            "fail",
        )

    def test_stack_cores_may_not_stay_pinned_for_over_a_minute(self):
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"),
                        "resources.stack_cores.max_seconds_at_or_above_95_pct_during_hold",
                        60,
                    )
                ),
                "resources.stack_cores",
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(
                    fx.mutate(
                        fx.bundle("j1"),
                        "resources.stack_cores.max_seconds_at_or_above_95_pct_during_hold",
                        61,
                    )
                ),
                "resources.stack_cores",
            ),
            "fail",
        )

    def test_any_oom_kill_or_restart_fails(self):
        cases = [
            ("resources.containers.0.oom_killed", True, "resources.oom"),
            ("resources.containers.0.cgroup_oom_kill", 1, "resources.oom"),
            ("resources.host.oom_kill_delta", 1, "resources.oom"),
            ("resources.containers.1.restart_count", 1, "resources.restarts"),
        ]
        for path, value, gate in cases:
            with self.subTest(path=path):
                self.assertEqual(
                    status(run(fx.mutate(fx.bundle("j1"), path, value)), gate), "fail"
                )

    def test_the_failing_container_is_named(self):
        report = run(
            fx.mutate(fx.bundle("j1"), "resources.containers.1.restart_count", 2)
        )
        self.assertIn("clickhouse", detail(report, "resources.restarts"))


class Probes(unittest.TestCase):
    def test_probes_never_change_the_verdict(self):
        b = fx.mutate(fx.bundle("j1"), "probes.page_errors", 50)
        b = fx.mutate(b, "probes.main_content_p95_ms", 999999.0)
        b = fx.mutate(b, "probes.probe_count", 2)
        report = run(b)
        self.assertEqual(report["verdict"], "PASS")
        self.assertTrue(
            all(
                g["status"] != "fail"
                for g in report["gates"]
                if g["id"].startswith("probes.")
            )
        )

    def test_too_few_iterations_on_a_full_run_is_flagged(self):
        report = run(fx.mutate(fx.bundle("j1"), "probes.probe_count", 19))
        self.assertTrue(report["probes"]["probe_under_sampled"])
        self.assertFalse(
            run(fx.mutate(fx.bundle("j1"), "probes.probe_count", 20))["probes"][
                "probe_under_sampled"
            ]
        )

    def test_a_smoke_run_is_not_flagged_for_few_iterations(self):
        report = run(fx.mutate(fx.bundle("smoke"), "probes.probe_count", 3))
        self.assertFalse(report["probes"]["probe_under_sampled"])

    def test_a_run_with_no_probe_file_still_passes(self):
        b = fx.bundle("j1")
        del b["probes"]
        report = run(b)
        self.assertEqual(report["verdict"], "PASS")
        self.assertIsNone(report["probes"])

    def test_probe_numbers_are_compared_with_the_baseline_but_only_recorded(self):
        base = {
            "journey": "j1",
            "implementation": "python-django",
            "version": "x",
            "metrics": {"drain.seconds": 60.0},
            "probes": {"main_content_p95_ms": 1000.0, "first_click_p95_ms": 100.0},
        }
        report = run(fx.bundle("j1"), baseline=base)
        self.assertAlmostEqual(report["probes"]["main_content_delta_pct"], 20.0)


class Interrupted(unittest.TestCase):
    def interrupted(self, journey="j1"):
        b = fx.bundle(journey)
        b["run"]["outcome"] = "interrupted"
        b["run"]["exit_code"] = 75
        return b

    def test_an_interrupted_run_is_neither_pass_nor_fail(self):
        report = run(self.interrupted())
        self.assertEqual(report["verdict"], "INTERRUPTED")
        self.assertEqual(report["gates"], [])
        self.assertFalse(report["storable"])

    def test_an_interrupted_run_is_not_judged_even_with_terrible_numbers(self):
        b = fx.mutate(self.interrupted(), "drain.in_flight", 40)
        self.assertEqual(run(b)["verdict"], "INTERRUPTED")

    def test_an_interrupted_run_needs_only_the_run_file(self):
        report = gates.evaluate({"run": self.interrupted()["run"]}, B)
        self.assertEqual(report["verdict"], "INTERRUPTED")


class FailedRun(unittest.TestCase):
    def failed(self, journey="j1", *, exit_code=3, reason="locust exited 2"):
        b = fx.bundle(journey)
        b["run"]["outcome"] = "failed"
        b["run"]["exit_code"] = exit_code
        b["run"]["reason"] = reason
        return b

    def test_a_failed_run_verdict_is_fail_not_storable_even_with_only_run_json(self):
        b = self.failed(reason="docker compose up failed (rc=1)")
        report = gates.evaluate({"run": b["run"]}, B)
        self.assertEqual(report["verdict"], "FAIL")
        self.assertFalse(report["storable"])
        self.assertEqual(status(report, "run.outcome"), "fail")
        outcome_gate = next(g for g in report["gates"] if g["id"] == "run.outcome")
        self.assertIn("docker compose up failed", outcome_gate["detail"])

    def test_a_failed_run_also_judges_partial_load_drain_resources_and_probes(self):
        b = self.failed(
            journey="smoke",
            reason="line one\nline two | with pipe",
        )
        b["load"]["phases"]["hold"]["requests"].append(
            {
                "name": "smoke_completed_job_required",
                "class": "write",
                "count": 1,
                "p50_ms": 0.0,
                "p95_ms": 0.0,
                "p99_ms": 0.0,
                "failures": {
                    "unexpected_5xx": 0,
                    "unexpected_429": 0,
                    "injected": 0,
                    "intentional_backpressure": 0,
                    "other": 1,
                },
            }
        )
        report = gates.evaluate(b, B)
        self.assertEqual(report["verdict"], "FAIL")
        self.assertFalse(report["storable"])
        self.assertEqual(status(report, "run.outcome"), "fail")
        gate_ids = {g["id"] for g in report["gates"]}
        self.assertIn("errors.hold.other", gate_ids)
        self.assertIn("drain.in_flight", gate_ids)
        self.assertIn("resources.restarts", gate_ids)
        self.assertTrue(report["probes"])
        md = gates.render_markdown(report)
        outcome_rows = [
            line for line in md.splitlines() if line.startswith("| run.outcome |")
        ]
        self.assertEqual(len(outcome_rows), 1)
        self.assertIn("line one line two \\| with pipe", outcome_rows[0])

    def test_a_failed_run_without_reason_uses_fallback_detail(self):
        b = self.failed(reason=None)
        b["run"].pop("reason", None)
        report = gates.evaluate({"run": b["run"]}, B)
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(
            detail(report, "run.outcome"), "the scale runner did not complete"
        )


def baseline_for(journey="j1", hold=1000.0, burst=1000.0, **metrics):
    return {
        "journey": journey,
        "implementation": "python-django",
        "version": "dev-tip",
        "metrics": {
            "latency.hold.write.p95_ms": hold,
            "latency.burst.write.p95_ms": burst,
            "postgres.total_connections_peak": 150.0,
            "drain.seconds": 60.0,
            "work.reaped_pct": 0.1,
            **metrics,
        },
    }


def with_p95(hold, burst=None):
    b = fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.0.p95_ms", hold)
    if burst is not None:
        b = fx.mutate(b, "load.phases.burst.requests.0.p95_ms", burst)
    return b


HOLD = "regression.latency.hold.write.p95_ms"


class Regression(unittest.TestCase):
    def test_up_to_twenty_percent_worse_passes(self):
        self.assertEqual(status(run(with_p95(1200.0), baseline_for()), HOLD), "pass")

    def test_just_over_twenty_percent_asks_for_one_rerun(self):
        report = run(with_p95(1201.0), baseline_for())
        self.assertEqual(status(report, HOLD), "retry")
        self.assertEqual(report["verdict"], "RETRY")

    def test_thirty_five_percent_is_still_borderline(self):
        self.assertEqual(run(with_p95(1350.0), baseline_for())["verdict"], "RETRY")

    def test_over_thirty_five_percent_fails_at_once(self):
        report = run(with_p95(1351.0), baseline_for())
        self.assertEqual(status(report, HOLD), "fail")
        self.assertEqual(report["verdict"], "FAIL")

    def test_a_borderline_result_that_repeats_on_the_rerun_fails(self):
        report = run(with_p95(1250.0), baseline_for(), attempt=2)
        self.assertEqual(status(report, HOLD), "fail")
        self.assertEqual(report["verdict"], "FAIL")

    def test_a_rerun_that_comes_back_inside_the_band_passes(self):
        self.assertEqual(
            run(with_p95(1100.0), baseline_for(), attempt=2)["verdict"], "PASS"
        )

    def test_a_rise_under_thirty_milliseconds_is_not_a_regression(self):
        # +40% but only +20 ms
        self.assertEqual(
            status(run(with_p95(70.0), baseline_for(hold=50.0)), HOLD), "pass"
        )
        # +25% and +25 ms: the floor is not met
        self.assertEqual(
            status(run(with_p95(125.0), baseline_for(hold=100.0)), HOLD), "pass"
        )

    def test_exactly_thirty_milliseconds_and_over_twenty_percent_counts(self):
        self.assertEqual(
            status(run(with_p95(130.0), baseline_for(hold=100.0)), HOLD), "retry"
        )

    def test_the_floor_does_not_shield_a_large_jump(self):
        self.assertEqual(
            status(run(with_p95(140.0), baseline_for(hold=100.0)), HOLD), "fail"
        )

    def test_a_better_run_is_never_a_regression(self):
        self.assertEqual(status(run(with_p95(10.0), baseline_for()), HOLD), "pass")

    def test_burst_latency_is_compared_too(self):
        report = run(with_p95(1000.0, burst=1400.0), baseline_for())
        self.assertEqual(
            status(report, "regression.latency.burst.write.p95_ms"), "fail"
        )

    def test_peak_connections_may_be_twenty_five_percent_worse(self):
        ok = fx.mutate(
            fx.bundle("j1"), "resources.postgres.total_connections_peak", 187
        )
        bad = fx.mutate(
            fx.bundle("j1"), "resources.postgres.total_connections_peak", 188
        )
        self.assertEqual(
            status(
                run(ok, baseline_for()), "regression.postgres.total_connections_peak"
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(bad, baseline_for()), "regression.postgres.total_connections_peak"
            ),
            "fail",
        )

    def test_drain_time_may_be_thirty_percent_worse(self):
        ok = fx.mutate(fx.bundle("j1"), "drain.drain_seconds", 78.0)
        bad = fx.mutate(fx.bundle("j1"), "drain.drain_seconds", 78.5)
        self.assertEqual(
            status(run(ok, baseline_for()), "regression.drain.seconds"), "pass"
        )
        self.assertEqual(
            status(run(bad, baseline_for()), "regression.drain.seconds"), "fail"
        )

    def test_the_reaped_rate_may_rise_half_a_point_over_the_baseline(self):
        # With the absolute cap lifted, the "+0.5 pp over baseline" rule is the one that decides.
        loose = copy.deepcopy(B)
        loose["work"]["reaped_max_pct"] = 5.0
        base = baseline_for(**{"work.reaped_pct": 0.0})
        ok = fx.mutate(fx.bundle("j1"), "drain.reaped_count", 5)  # 0.5%
        bad = fx.mutate(fx.bundle("j1"), "drain.reaped_count", 6)  # 0.6%
        self.assertEqual(
            status(
                gates.evaluate(ok, loose, baseline=base), "regression.work.reaped_pct"
            ),
            "pass",
        )
        self.assertEqual(
            status(
                gates.evaluate(bad, loose, baseline=base), "regression.work.reaped_pct"
            ),
            "fail",
        )

    def test_a_hard_failure_beats_a_borderline_retry(self):
        b = fx.mutate(with_p95(1250.0), "drain.in_flight", 1)
        self.assertEqual(run(b, baseline_for())["verdict"], "FAIL")

    def test_a_baseline_for_another_implementation_is_refused(self):
        base = baseline_for()
        base["implementation"] = "rust"
        with self.assertRaises(inputs.InputError) as caught:
            run(fx.bundle("j1"), base)
        self.assertEqual(caught.exception.code, "baseline_mismatch")

    def test_a_baseline_for_another_journey_is_refused(self):
        with self.assertRaises(inputs.InputError) as caught:
            run(fx.bundle("j1"), baseline_for("j2"))
        self.assertEqual(caught.exception.code, "baseline_mismatch")

    def test_with_no_baseline_only_the_absolute_gates_run(self):
        report = run(fx.bundle("j1"))
        self.assertFalse(
            [g for g in report["gates"] if g["id"].startswith("regression.")]
        )
        self.assertFalse(report["compared_with_baseline"])

    def test_a_metric_the_baseline_lacks_is_listed_not_ignored(self):
        base = baseline_for()
        del base["metrics"]["drain.seconds"]
        report = run(fx.bundle("j1"), base)
        self.assertIn("drain.seconds", report["baseline_missing"])


class Report(unittest.TestCase):
    def test_the_markdown_snippet_leads_with_the_verdict_and_names_each_failure(self):
        b = fx.mutate(fx.bundle("j1"), "drain.in_flight", 3)
        report = run(b)
        text = gates.render_markdown(report)
        self.assertTrue(text.startswith("### Scale: j1 — FAIL"))
        self.assertIn("drain.in_flight", text)

    def test_the_markdown_marks_probes_as_record_only(self):
        text = gates.render_markdown(run(fx.bundle("j1")))
        self.assertIn("record only", text.lower())

    def test_interrupted_runs_say_they_were_not_judged(self):
        b = fx.bundle("j1")
        b["run"]["outcome"] = "interrupted"
        b["run"]["exit_code"] = 75
        text = gates.render_markdown(run(b))
        self.assertIn("INTERRUPTED", text)
        self.assertIn("not judged", text)

    def test_evaluate_does_not_change_its_input(self):
        b = fx.bundle("j4")
        before = copy.deepcopy(b)
        run(b)
        self.assertEqual(b, before)


class Edges(unittest.TestCase):
    def test_a_row_at_the_sample_floor_is_gated_and_not_listed_as_under_sampled(self):
        report = run(
            fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.1.count", 20)
        )
        self.assertEqual(report["under_sampled"]["hold"], [])
        self.assertEqual(
            run(fx.bundle("j1"))["under_sampled"], {"hold": [], "burst": []}
        )

    def test_a_series_at_the_sample_floor_counts_as_measured(self):
        b = fx.mutate(fx.bundle("j6"), "load.series.gateway_overhead_ms.hold.count", 20)
        self.assertEqual(status(run(b), "coverage.journey_required"), "pass")

    def test_a_quiet_reading_of_zero_cannot_pass_fairness(self):
        b = fx.mutate(fx.bundle("j4"), "load.fairness.quiet_p95_ms", 0.0)
        b = fx.mutate(b, "load.fairness.normal_p95_ms", 0.0)
        self.assertEqual(status(run(b), "fairness.normal_vs_quiet"), "fail")

    def test_relay_overhead_hold_ceiling(self):
        ok = fx.mutate(
            fx.bundle("j7"), "load.series.relay_overhead_ms.hold.p95_ms", 300.0
        )
        bad = fx.mutate(
            fx.bundle("j7"), "load.series.relay_overhead_ms.hold.p95_ms", 300.1
        )
        self.assertEqual(status(run(ok), "latency.hold.relay_overhead"), "pass")
        self.assertEqual(status(run(bad), "latency.hold.relay_overhead"), "fail")

    def test_span_ingest_and_gateway_overhead_burst_ceilings(self):
        ok = fx.mutate(fx.bundle("j6"), "load.phases.burst.requests.0.p95_ms", 500.0)
        bad = fx.mutate(fx.bundle("j6"), "load.phases.burst.requests.0.p95_ms", 500.1)
        self.assertEqual(status(run(ok), "latency.burst.span_ingest"), "pass")
        self.assertEqual(status(run(bad), "latency.burst.span_ingest"), "fail")
        ok = fx.mutate(
            fx.bundle("j6"), "load.series.gateway_overhead_ms.burst.p95_ms", 250.0
        )
        bad = fx.mutate(
            fx.bundle("j6"), "load.series.gateway_overhead_ms.burst.p95_ms", 250.1
        )
        self.assertEqual(status(run(ok), "latency.burst.gateway_overhead"), "pass")
        self.assertEqual(status(run(bad), "latency.burst.gateway_overhead"), "fail")

    def thousand(self, kind, n):
        b = fx.bundle("j1")
        for i in (0, 1):
            b = fx.mutate(b, f"load.phases.hold.requests.{i}.count", 500)
        return fx.mutate(b, f"load.phases.hold.requests.0.failures.{kind}", n)

    def test_the_5xx_budget_is_half_a_percent_not_more(self):
        self.assertEqual(
            status(
                run(self.thousand("unexpected_5xx", 5)), "errors.hold.unexpected_5xx"
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(self.thousand("unexpected_5xx", 6)), "errors.hold.unexpected_5xx"
            ),
            "fail",
        )

    def test_the_clickhouse_and_host_limits_hold_at_exact_round_numbers(self):
        b = fx.mutate(fx.bundle("j1"), "resources.clickhouse.memory_limit_bytes", 2000)
        self.assertEqual(
            status(
                run(fx.mutate(b, "resources.clickhouse.memory_peak_bytes", 1700)),
                "resources.clickhouse_memory",
            ),
            "pass",
        )
        self.assertEqual(
            status(
                run(fx.mutate(b, "resources.clickhouse.memory_peak_bytes", 1701)),
                "resources.clickhouse_memory",
            ),
            "fail",
        )
        b = fx.mutate(fx.bundle("j1"), "resources.host.ram_total_bytes", 2000)
        b = fx.mutate(b, "resources.host.ram_peak_bytes", 1700)
        self.assertEqual(status(run(b), "resources.host_ram"), "pass")
        self.assertEqual(
            status(
                run(fx.mutate(b, "resources.host.ram_peak_bytes", 1701)),
                "resources.host_ram",
            ),
            "fail",
        )

    def test_a_zero_baseline_does_not_divide_by_zero(self):
        base = baseline_for(
            hold=0.0, **{"postgres.total_connections_peak": 0.0, "drain.seconds": 0.0}
        )
        report = run(with_p95(500.0), base)
        self.assertEqual(status(report, "regression.latency.hold.write.p95_ms"), "fail")
        self.assertEqual(
            status(report, "regression.postgres.total_connections_peak"), "fail"
        )
        self.assertEqual(status(report, "regression.drain.seconds"), "fail")
        small = fx.mutate(with_p95(20.0), "load.phases.hold.requests.1.p95_ms", 10.0)
        self.assertEqual(
            status(
                run(small, baseline_for(hold=0.0)),
                "regression.latency.hold.write.p95_ms",
            ),
            "pass",
        )

    def test_an_unchanged_zero_is_not_a_regression_and_exactly_the_limit_passes(self):
        zero = baseline_for(
            **{"postgres.total_connections_peak": 0.0, "drain.seconds": 0.0}
        )
        b = fx.mutate(fx.bundle("j1"), "resources.postgres.total_connections_peak", 0)
        b = fx.mutate(b, "drain.drain_seconds", 0.0)
        report = run(b, zero)
        self.assertEqual(
            status(report, "regression.postgres.total_connections_peak"), "pass"
        )
        self.assertEqual(status(report, "regression.drain.seconds"), "pass")
        exact = baseline_for(**{"postgres.total_connections_peak": 100.0})
        at = fx.mutate(
            fx.bundle("j1"), "resources.postgres.total_connections_peak", 125
        )
        self.assertEqual(
            status(run(at, exact), "regression.postgres.total_connections_peak"), "pass"
        )

    def test_a_zero_probe_baseline_gives_no_delta_and_no_crash(self):
        base = baseline_for()
        base["probes"] = {"main_content_p95_ms": 0, "first_click_p95_ms": 0}
        report = run(fx.bundle("j1"), base)
        self.assertNotIn("main_content_delta_pct", report["probes"])

    def test_the_baseline_gaps_are_listed_exactly(self):
        base = baseline_for()
        del base["metrics"]["drain.seconds"]
        self.assertEqual(
            run(fx.bundle("j1"), base)["baseline_missing"], ["drain.seconds"]
        )

    def test_a_judged_report_can_be_stored_and_says_whether_it_met_a_baseline(self):
        for verdict_bundle in (
            fx.bundle("j1"),
            fx.mutate(fx.bundle("j1"), "drain.in_flight", 2),
        ):
            self.assertTrue(run(verdict_bundle)["storable"])
        self.assertTrue(
            run(fx.bundle("j1"), baseline_for(hold=1000.0))["compared_with_baseline"]
        )

    def test_the_first_borderline_band_edge_is_a_retry_not_a_pass(self):
        # the retry status keeps the gate from counting as passed
        report = run(with_p95(1250.0), baseline_for())
        self.assertEqual(status(report, HOLD), "retry")
        self.assertNotEqual(report["verdict"], "PASS")


class IntentionalFailures(unittest.TestCase):
    """Work a run fails on purpose is named in run.json and is not a failure."""

    def bundle(self, failed, intentional, terminal=1000):
        b = fx.mutate(fx.bundle("j1"), "drain.failed_count", failed)
        b = fx.mutate(b, "drain.total_terminal", terminal)
        return fx.mutate(b, "run.intentional_failures", intentional)

    def test_failures_that_were_intended_do_not_count(self):
        report = run(self.bundle(failed=50, intentional=50))
        self.assertEqual(status(report, "work.failed_pct"), "pass")
        self.assertEqual(report["verdict"], "PASS")

    def test_only_the_failures_over_the_intended_number_count(self):
        # 60 failed, 50 intended: 10 of 1000 submitted is the 1.0% limit.
        self.assertEqual(status(run(self.bundle(60, 50)), "work.failed_pct"), "pass")
        self.assertEqual(status(run(self.bundle(61, 50)), "work.failed_pct"), "fail")

    def test_more_intended_than_failed_counts_as_none(self):
        report = run(self.bundle(failed=3, intentional=50))
        self.assertEqual(status(report, "work.failed_pct"), "pass")
        self.assertEqual(
            metrics_module.extract(self.bundle(3, 50))["work.failed_pct"], 0.0
        )

    def test_a_run_file_that_names_no_intended_number_means_none(self):
        b = self.bundle(failed=50, intentional=0)
        del b["run"]["intentional_failures"]
        self.assertEqual(status(run(b), "work.failed_pct"), "fail")
        self.assertEqual(metrics_module.failed_unexpected(b), 50)

    def test_without_an_intended_number_every_failure_counts(self):
        self.assertEqual(status(run(self.bundle(50, 0)), "work.failed_pct"), "fail")

    def test_the_baseline_stores_the_rate_after_the_intended_failures(self):
        metrics = metrics_module.extract(self.bundle(failed=50, intentional=40))
        self.assertAlmostEqual(metrics["work.failed_pct"], 1.0)


if __name__ == "__main__":
    unittest.main()
