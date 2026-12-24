"""The drain adapter: allowlist queries, canonical output, and the poll loop.

All reads are faked here. The queries are proven against the real schema by
futureagi/simulate/tests/test_scale_drain_sets.py; the Temporal, Kafka and mock-daytona readers
are unproven until the scale stack exists (CONTRACT.md, "What is unproven").
"""

import json
import re
import sys
import unittest

import scale_drain as drain
import scale_fixtures as fx

SETS = drain.load_sets()
ORG_A = "11111111-1111-4111-8111-111111111111"
ORG_B = "22222222-2222-4222-8222-222222222222"


class FakeFetch:
    """Answers each query by the check name found in a marker comment the builder adds."""

    def __init__(self, counts=None, infra=None):
        self.counts = counts or {}
        self.infra_values = infra or {}
        self.queries = []

    def count(self, sql):
        self.queries.append(sql)
        match = re.search(r"/\* ([\w.]+) \*/", sql)
        return self.counts.get(match.group(1), 0)

    def infra(self, name):
        if name not in self.infra_values and "default" not in self.infra_values:
            raise drain.DrainError(f"no reader for {name}")
        return self.infra_values.get(name, self.infra_values.get("default", 0))


class SetsFile(unittest.TestCase):
    def test_finished_and_non_terminal_do_not_overlap(self):
        for name, check in SETS["checks"].items():
            if check["kind"] == "state":
                with self.subTest(check=name):
                    self.assertFalse(
                        set(check["finished"]) & set(check["non_terminal"])
                    )
                    self.assertTrue(check["finished"])

    def test_every_journey_named_exists(self):
        for name, check in SETS["checks"].items():
            self.assertTrue(set(check["journeys"]) <= set(fx.JOURNEYS), name)
        for name, journeys in SETS["infra"].items():
            self.assertTrue(set(journeys) <= set(fx.JOURNEYS), name)

    def test_work_specs_point_at_real_checks(self):
        for journey, spec in SETS["work"].items():
            for group in ("terminal", "failed", "reaped"):
                for item in spec[group]:
                    with self.subTest(journey=journey, group=group):
                        self.assertIn(item["check"], SETS["checks"])
                        self.assertEqual(SETS["checks"][item["check"]]["kind"], "state")
                        if isinstance(item["values"], list):
                            self.assertTrue(
                                set(item["values"])
                                <= set(
                                    SETS["checks"][item["check"]]["finished"]
                                    + SETS["checks"][item["check"]]["non_terminal"]
                                )
                            )

    def test_the_plan_s_finished_sets_are_pinned(self):
        pinned = {
            "SandboxSlot.state": {"released"},
            "HostedHarnessJob.state": {"completed", "failed", "canceled"},
            "HostedHarnessAttempt.state": {
                "completed",
                "failed",
                "canceled",
                "superseded",
            },
            "HostedHarnessConversationLease.state": {"expired", "released"},
            "TestExecution.status": {"completed", "failed", "cancelled"},
            "CallExecution.status": {"completed", "failed", "cancelled"},
            "TraceInvestigationJob.state": {"completed", "cancelled"},
            "TraceInvestigationAttempt.status": {"completed", "cancelled", "expired"},
            "TraceInvestigationReport.grouping_status": {
                "completed",
                "failed",
                "not_required",
                "stale",
            },
            "RlSession.state": {"closed", "expired", "failed"},
        }
        for name, finished in pinned.items():
            with self.subTest(check=name):
                self.assertEqual(set(SETS["checks"][name]["finished"]), finished)

    def test_a_stale_report_is_finished_and_only_the_current_report_is_read(self):
        check = SETS["checks"]["TraceInvestigationReport.grouping_status"]
        self.assertIn("stale", check["finished"])
        self.assertNotIn("stale", check["non_terminal"])
        self.assertIn("t.is_current IS TRUE", check["where"])
        sql = drain.query("x", check, [ORG_A])
        self.assertIn("t.is_current IS TRUE", sql)

    def test_the_j4_failed_count_has_one_row_per_job_and_names_every_way_to_fail(self):
        items = SETS["work"]["j4"]["failed"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["check"], "TraceInvestigationJob.state")
        self.assertEqual(items[0]["values"], "finished")
        text = items[0]["and"]
        for part in (
            "t.state = 'cancelled'",
            "r.execution_status = 'failed'",
            "r.grouping_status = 'failed'",
            "r.is_current IS TRUE",
            "r.job_id = t.id",
        ):
            with self.subTest(part=part):
                self.assertIn(part, text)

    def test_the_j3_failed_count_has_one_row_per_scenario_and_reads_its_failed_columns(
        self,
    ):
        items = SETS["work"]["j3"]["failed"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["check"], "Scenarios.status")
        self.assertEqual(items[0]["values"], "finished")
        text = items[0]["and"]
        for part in (
            "t.status IN ('Failed', 'Error')",
            "model_hub_column",
            "c.dataset_id = t.dataset_id",
            "c.status = 'Failed'",
            "c.deleted IS NOT TRUE",
        ):
            with self.subTest(part=part):
                self.assertIn(part, text)

    def test_a_lease_that_ended_is_not_counted_as_reaped(self):
        # Attempt cleanup ends a deleted chat's lease as expired, the same state the sweeper
        # writes, so the state alone cannot say which happened.
        names = [item.get("name") for item in SETS["work"]["j1"]["reaped"]]
        self.assertEqual(
            names, ["HostedHarnessAttempt.superseded", "HostedHarnessJob.requeued"]
        )
        for item in SETS["work"]["j1"]["reaped"]:
            self.assertNotEqual(item["check"], "HostedHarnessConversationLease.state")

    def test_the_conversation_lease_check_covers_control_only_leases(self):
        self.assertIn(
            "control_only",
            SETS["checks"]["HostedHarnessConversationLease.state"]["where"],
        )

    def test_a_value_that_could_break_out_of_a_query_is_refused_on_load(self):
        bad = json.loads(json.dumps(SETS))
        bad["checks"]["SandboxSlot.state"]["finished"] = ["released'; SELECT 1; --"]
        with self.assertRaises(drain.DrainError):
            drain.validate_sets(bad)


class Queries(unittest.TestCase):
    def test_a_state_check_counts_rows_outside_the_finished_set(self):
        sql = drain.query(
            "SandboxSlot.state", SETS["checks"]["SandboxSlot.state"], [ORG_A]
        )
        self.assertIn("NOT IN ('released')", sql)
        self.assertIn(f"'{ORG_A}'", sql)
        self.assertIn("t.organization_id = ANY(ARRAY[", sql)
        self.assertTrue(sql.lstrip().upper().startswith("SELECT COUNT(*)"))

    def test_a_null_state_counts_as_not_finished(self):
        sql = drain.query(
            "SandboxSlot.state", SETS["checks"]["SandboxSlot.state"], [ORG_A]
        )
        self.assertIn("t.state IS NULL", sql)

    def test_the_query_never_lists_in_flight_states(self):
        for name, check in SETS["checks"].items():
            if check["kind"] != "state":
                continue
            sql = drain.query(name, check, [ORG_A])
            for value in check["non_terminal"]:
                with self.subTest(check=name, value=value):
                    self.assertNotIn(f"'{value}'", sql)

    def test_every_org_is_in_the_scope(self):
        sql = drain.query(
            "SandboxSlot.state", SETS["checks"]["SandboxSlot.state"], [ORG_A, ORG_B]
        )
        self.assertIn(ORG_A, sql)
        self.assertIn(ORG_B, sql)

    def test_no_orgs_means_an_empty_array_not_an_unscoped_query(self):
        sql = drain.query("SandboxSlot.state", SETS["checks"]["SandboxSlot.state"], [])
        self.assertIn("ARRAY[]::uuid[]", sql)

    def test_an_org_id_that_is_not_a_uuid_is_refused(self):
        with self.assertRaises(ValueError):
            drain.query(
                "SandboxSlot.state",
                SETS["checks"]["SandboxSlot.state"],
                ["x' OR '1'='1"],
            )

    def test_the_lease_check_keeps_its_extra_filter(self):
        sql = drain.query(
            "HostedHarnessConversationLease.state",
            SETS["checks"]["HostedHarnessConversationLease.state"],
            [ORG_A],
        )
        self.assertIn("control_only IS TRUE", sql)

    def test_a_violation_check_uses_its_own_condition(self):
        sql = drain.query(
            "RlSession.sandbox_deleted",
            SETS["checks"]["RlSession.sandbox_deleted"],
            [ORG_A],
        )
        self.assertIn("t.provider_ref <> '' AND t.sandbox_deleted_at IS NULL", sql)

    def test_the_cleanup_check_needs_a_verified_receipt(self):
        sql = drain.query(
            "HostedHarnessAttempt.cleanup",
            SETS["checks"]["HostedHarnessAttempt.cleanup"],
            [ORG_A],
        )
        self.assertIn("cleanup_verified_at IS NULL", sql)
        self.assertIn("verified_absent IS NOT TRUE", sql)

    def test_the_cleanup_check_skips_an_attempt_that_never_held_a_sandbox(self):
        sql = drain.query(
            "HostedHarnessAttempt.cleanup",
            SETS["checks"]["HostedHarnessAttempt.cleanup"],
            [ORG_A],
        )
        self.assertIn("t.provider_ref IS NOT NULL AND t.provider_ref <> ''", sql)

    def test_the_check_name_is_in_the_query_as_a_comment(self):
        sql = drain.query("RlSession.state", SETS["checks"]["RlSession.state"], [ORG_A])
        self.assertIn("/* RlSession.state */", sql)

    def test_a_work_count_can_filter_by_values_or_take_all_rows(self):
        check = SETS["checks"]["HostedHarnessJob.state"]
        failed = drain.work_query("x", check, [ORG_A], ["failed"], None)
        self.assertIn("t.state IN ('failed')", failed)
        finished = drain.work_query("x", check, [ORG_A], "finished", None)
        self.assertIn("IN ('completed', 'failed', 'canceled')", finished)
        requeued = drain.work_query(
            "x", check, [ORG_A], "any", "t.current_attempt_number > 1"
        )
        self.assertIn("t.current_attempt_number > 1", requeued)
        self.assertNotIn("t.state IN", requeued)


class Collect(unittest.TestCase):
    def test_a_quiet_journey_reads_zero_everywhere(self):
        out = drain.collect("j1", [ORG_A], FakeFetch(infra={"default": 0}))
        self.assertEqual(out["schema"], "scale-drain/1")
        self.assertEqual(out["journey"], "j1")
        self.assertEqual(out["in_flight"], 0)
        self.assertEqual(
            sorted(c["name"] for c in out["details"]["checks"]),
            sorted(fx.required_checks("j1")),
        )
        self.assertEqual(
            sorted(i["name"] for i in out["details"]["infra"]),
            sorted(fx.required_infra("j1")),
        )

    def test_in_flight_is_the_stuck_rows_of_the_state_checks(self):
        fetch = FakeFetch(
            {
                "HostedHarnessJob.state": 3,
                "SandboxSlot.state": 2,
                "HostedHarnessAttempt.cleanup": 4,
            },
            {"default": 0},
        )
        out = drain.collect("j1", [ORG_A], fetch)
        self.assertEqual(out["in_flight"], 5)
        by_name = {c["name"]: c["violations"] for c in out["details"]["checks"]}
        self.assertEqual(by_name["HostedHarnessAttempt.cleanup"], 4)

    def test_the_counts_for_rates_come_from_the_work_spec(self):
        counts = {
            "work.terminal.0": 900,
            "work.failed.0": 7,
            "work.reaped.0": 2,
            "work.reaped.1": 4,
        }
        out = drain.collect("j1", [ORG_A], FakeFetch(counts, {"default": 0}))
        self.assertEqual(out["total_terminal"], 900)
        self.assertEqual(out["failed_count"], 7)
        self.assertEqual(out["reaped_count"], 6)

    def test_the_adapter_reports_the_failed_count_as_it_found_it(self):
        out = drain.collect(
            "j1", [ORG_A], FakeFetch({"work.failed.0": 7}, {"default": 0})
        )
        self.assertEqual(out["failed_count"], 7)
        self.assertNotIn("failed_unexpected", out)
        with self.assertRaises(TypeError):
            drain.collect("j1", [ORG_A], FakeFetch(), intentional_failures=5)

    def test_a_command_that_exits_one_stops_the_adapter(self):
        with self.assertRaises(drain.DrainError):
            drain.run_command([sys.executable, "-c", "import sys; sys.exit(1)"])

    def test_a_journey_with_no_work_spec_reports_zero_work(self):
        out = drain.collect("j5", [ORG_A], FakeFetch(infra={"default": 0}))
        self.assertEqual(
            (out["total_terminal"], out["failed_count"], out["reaped_count"]),
            (0, 0, 0),
        )

    def test_an_infra_reading_that_cannot_be_taken_stops_the_adapter(self):
        with self.assertRaises(drain.DrainError):
            drain.collect("j1", [ORG_A], FakeFetch())

    def test_infra_readings_are_carried_into_the_details(self):
        out = drain.collect(
            "j4",
            [ORG_A],
            FakeFetch(infra={"kafka_lag_error_feed_trace_available": 12, "default": 0}),
        )
        values = {i["name"]: i["value"] for i in out["details"]["infra"]}
        self.assertEqual(values["kafka_lag_error_feed_trace_available"], 12)

    def test_unknown_journey_is_refused(self):
        with self.assertRaises(drain.DrainError):
            drain.collect("j9", [ORG_A], FakeFetch())

    def test_the_output_loads_as_a_drain_file(self):
        import scale_inputs as inputs

        out = drain.collect("j2", [ORG_A], FakeFetch(infra={"default": 0}))
        out["drain_seconds"] = 12.0
        b = fx.bundle("j2")
        b["drain"] = out
        inputs.validate(b)


class Poll(unittest.TestCase):
    class Clock:
        def __init__(self):
            self.now = 1000.0
            self.sleeps = []

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.sleeps.append(seconds)
            self.now += seconds

    def drained(self):
        return {
            "in_flight": 0,
            "details": {
                "checks": [{"name": "a", "violations": 0}],
                "infra": [{"name": "b", "value": 0}],
                "timed_out": False,
            },
        }

    def stuck(self, n=2):
        return {
            "in_flight": n,
            "details": {
                "checks": [{"name": "a", "violations": n}],
                "infra": [],
                "timed_out": False,
            },
        }

    def test_it_stops_at_the_first_clean_reading(self):
        clock = self.Clock()
        readings = [self.stuck(), self.stuck(1), self.drained()]
        out = drain.poll_until_drained(lambda: readings.pop(0), clock.time, clock.sleep)
        self.assertFalse(out["details"]["timed_out"])
        self.assertEqual(out["drain_seconds"], 10.0)
        self.assertEqual(clock.sleeps, [5, 5])

    def test_a_drain_that_is_clean_at_once_takes_no_time(self):
        clock = self.Clock()
        out = drain.poll_until_drained(self.drained, clock.time, clock.sleep)
        self.assertEqual(out["drain_seconds"], 0.0)
        self.assertEqual(clock.sleeps, [])

    def test_a_clean_reading_at_exactly_five_minutes_is_not_a_timeout(self):
        clock = self.Clock()
        calls = []

        def read():
            calls.append(clock.now)
            return self.drained() if clock.now - 1000.0 >= 300 else self.stuck()

        out = drain.poll_until_drained(read, clock.time, clock.sleep)
        self.assertFalse(out["details"]["timed_out"])
        self.assertEqual(out["drain_seconds"], 300.0)

    def test_it_gives_up_after_five_minutes_and_keeps_what_was_still_stuck(self):
        clock = self.Clock()
        out = drain.poll_until_drained(lambda: self.stuck(4), clock.time, clock.sleep)
        self.assertTrue(out["details"]["timed_out"])
        self.assertEqual(out["in_flight"], 4)
        self.assertGreaterEqual(out["drain_seconds"], 300.0)
        self.assertLessEqual(sum(clock.sleeps), 300.0)

    def test_the_timeout_and_interval_can_be_changed(self):
        clock = self.Clock()
        out = drain.poll_until_drained(
            lambda: self.stuck(), clock.time, clock.sleep, timeout=20, interval=10
        )
        self.assertEqual(clock.sleeps, [10, 10])
        self.assertTrue(out["details"]["timed_out"])

    def test_an_infra_reading_above_zero_is_not_drained(self):
        clock = self.Clock()
        readings = [
            {
                "in_flight": 0,
                "details": {
                    "checks": [],
                    "infra": [{"name": "k", "value": 2}],
                    "timed_out": False,
                },
            },
            self.drained(),
        ]
        out = drain.poll_until_drained(lambda: readings.pop(0), clock.time, clock.sleep)
        self.assertEqual(out["drain_seconds"], 5.0)


class Readers(unittest.TestCase):
    def test_psql_runs_one_query_as_a_single_argument(self):
        seen = []

        def runner(argv):
            seen.append(argv)
            return "7\n"

        fetch = drain.PsqlFetcher(
            ["docker", "exec", "pg", "psql", "-U", "u", "-d", "d"], runner, {}
        )
        self.assertEqual(fetch.count("SELECT count(*) FROM t /* x */"), 7)
        self.assertEqual(seen[0][-3:], ["-At", "-c", "SELECT count(*) FROM t /* x */"])

    def test_psql_output_that_is_not_a_number_stops_the_adapter(self):
        fetch = drain.PsqlFetcher(
            ["psql"], lambda argv: "ERROR: relation does not exist\n", {}
        )
        with self.assertRaises(drain.DrainError):
            fetch.count("SELECT 1")

    def test_a_command_reader_takes_the_first_integer(self):
        fetch = drain.PsqlFetcher(
            ["psql"],
            lambda argv: "Total: 12 workflows\n",
            {
                "temporal_open_hosted_harness_workflows": [
                    "temporal",
                    "workflow",
                    "count",
                ]
            },
        )
        self.assertEqual(fetch.infra("temporal_open_hosted_harness_workflows"), 12)

    def test_a_missing_reader_is_an_error_not_a_zero(self):
        fetch = drain.PsqlFetcher(["psql"], lambda argv: "0\n", {})
        with self.assertRaises(drain.DrainError):
            fetch.infra("kafka_lag_fi_collector")

    def test_the_mock_daytona_reader_takes_the_count_from_the_debug_route(self):
        urls = []

        def opener(url):
            urls.append(url)
            return json.dumps({"count": 3, "ids": ["a", "b", "c"]})

        reader = drain.mock_daytona_reader("http://mock-daytona:8080", opener)
        self.assertEqual(reader(), 3)
        self.assertEqual(urls, ["http://mock-daytona:8080/_debug/sandboxes"])

    def test_the_mock_daytona_reader_accepts_a_bare_list(self):
        reader = drain.mock_daytona_reader(
            "http://mock-daytona:8080", lambda url: json.dumps(["a", "b"])
        )
        self.assertEqual(reader(), 2)

    def test_the_mock_daytona_reader_refuses_an_answer_it_cannot_read(self):
        reader = drain.mock_daytona_reader(
            "http://mock-daytona:8080", lambda url: "<html>"
        )
        with self.assertRaises(drain.DrainError):
            reader()


class Edges(unittest.TestCase):
    def test_a_fresh_snapshot_is_not_marked_timed_out(self):
        out = drain.collect("j5", [ORG_A], FakeFetch(infra={"default": 0}))
        self.assertIs(out["details"]["timed_out"], False)

    def test_the_command_runner_returns_text_and_stops_on_a_failing_command(self):
        self.assertEqual(drain.run_command([sys.executable, "-c", "print(5)"]), "5\n")
        with self.assertRaises(drain.DrainError):
            drain.run_command([sys.executable, "-c", "import sys; sys.exit(3)"])

    def test_a_mock_daytona_answer_without_a_whole_number_count_is_refused(self):
        for body in ({"ids": []}, {"count": "3"}, {"count": True}, "3"):
            reader = drain.mock_daytona_reader(
                "http://x", lambda url, body=body: json.dumps(body)
            )
            with self.subTest(body=body), self.assertRaises(drain.DrainError):
                reader()

    def test_the_sets_file_must_use_the_known_check_kinds(self):
        bad = json.loads(json.dumps(SETS))
        bad["checks"]["SandboxSlot.state"]["kind"] = "guess"
        with self.assertRaises(drain.DrainError):
            drain.validate_sets(bad)

    def test_a_value_that_is_not_a_plain_word_is_refused_in_non_terminal_too(self):
        bad = json.loads(json.dumps(SETS))
        bad["checks"]["SandboxSlot.state"]["non_terminal"] = ["wait ing"]
        with self.assertRaises(drain.DrainError):
            drain.validate_sets(bad)

    def test_a_query_that_could_end_early_is_refused_in_a_sql_field_and_a_work_filter(
        self,
    ):
        bad = json.loads(json.dumps(SETS))
        bad["checks"]["SandboxSlot.state"]["where"] = "1=1; SELECT 1"
        with self.assertRaises(drain.DrainError):
            drain.validate_sets(bad)
        bad = json.loads(json.dumps(SETS))
        bad["work"]["j1"]["reaped"][1]["and"] = "1=1 -- x"
        with self.assertRaises(drain.DrainError):
            drain.validate_sets(bad)


class EveryFinishedSetIsPinned(unittest.TestCase):
    PINNED = {
        "SandboxSlot.state": {"released"},
        "HostedHarnessJob.state": {"completed", "failed", "canceled"},
        "HostedHarnessAttempt.state": {"completed", "failed", "canceled", "superseded"},
        "HostedHarnessConversationLease.state": {"expired", "released"},
        "TestExecution.status": {"completed", "failed", "cancelled"},
        "TestExecution.eval_explanation_summary_status": {
            "pending",
            "completed",
            "failed",
        },
        "CallExecution.status": {"completed", "failed", "cancelled"},
        "Scenarios.status": {"Completed", "Failed", "Error", "Cancelled"},
        "Column.status": {
            "Completed",
            "Failed",
            "Error",
            "Cancelled",
            "PartialCompleted",
        },
        "Cell.status": {"pass", "error"},
        "TraceInvestigationJob.state": {"completed", "cancelled"},
        "TraceInvestigationAttempt.status": {"completed", "cancelled", "expired"},
        "TraceInvestigationReport.grouping_status": {
            "completed",
            "failed",
            "not_required",
            "stale",
        },
        "RlSession.state": {"closed", "expired", "failed"},
    }

    def test_each_state_check_has_exactly_the_finished_values_written_here(self):
        state = {n for n, c in SETS["checks"].items() if c["kind"] == "state"}
        self.assertEqual(state, set(self.PINNED))
        for name, finished in self.PINNED.items():
            with self.subTest(check=name):
                self.assertEqual(set(SETS["checks"][name]["finished"]), finished)


if __name__ == "__main__":
    unittest.main()
