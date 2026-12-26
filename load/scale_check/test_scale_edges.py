"""Edges a reviewer found: a bad file or a dead command must stop the run with the right exit code,
a number that is missing must not read as a pass, and a stored baseline is checked like any input."""

import contextlib
import copy
import http.client
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

import scale_baseline as baseline
import scale_budgets
import scale_check as cli
import scale_drain as drain
import scale_fixtures as fx
import scale_gates as gates
import scale_inputs as inputs

B = scale_budgets.load()
ORG = "11111111-1111-4111-8111-111111111111"
SECRET = "SECRETPW"


def call(argv, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv, **kw)
    return code, out.getvalue(), err.getvalue()


def code_of(bundle, raw=None):
    with tempfile.TemporaryDirectory() as tmp:
        fx.write_bundle(tmp, bundle)
        for name, text in (raw or {}).items():
            (pathlib.Path(tmp) / name).write_text(text)
        with unittest.TestCase().assertRaises(inputs.InputError) as caught:
            inputs.load_bundle(tmp)
    return caught.exception.code


def runs(journey="j1", mode=None):
    out = []
    for i in range(5):
        b = fx.bundle(journey, mode=mode)
        b["run"]["run_id"] = f"{journey}-{i}"
        out.append(b)
    return out


def lock(bundles, budgets=B):
    return baseline.lock(bundles, budgets, locked_at="2026-12-20T00:00:00Z")


class Clock:
    now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class CommandsThatFail(unittest.TestCase):
    def test_a_command_that_runs_too_long_is_a_drain_error_that_hides_its_arguments(
        self,
    ):
        argv = [
            sys.executable,
            "-c",
            "import time; time.sleep(5)",
            f"--secret={SECRET}",
        ]
        with self.assertRaises(drain.DrainError) as caught:
            drain.run_command(argv, timeout=0.5)
        self.assertNotIn(SECRET, str(caught.exception))

    def test_a_command_that_cannot_start_is_a_drain_error_that_hides_its_arguments(
        self,
    ):
        with self.assertRaises(drain.DrainError) as caught:
            drain.run_command(["/no/such/program-xyz", SECRET])
        self.assertNotIn(SECRET, str(caught.exception))

    def answer(self, body):
        found = mock.MagicMock()
        found.__enter__.return_value.read.return_value = body
        return found

    def test_a_web_read_that_breaks_is_a_drain_error(self):
        for failure in (
            http.client.RemoteDisconnected("gone"),
            http.client.BadStatusLine("x"),
            http.client.IncompleteRead(b"", 5),
            urllib.error.URLError("refused"),
            TimeoutError("slow"),
        ):
            with (
                self.subTest(failure=type(failure).__name__),
                mock.patch("urllib.request.urlopen", side_effect=failure),
                self.assertRaises(drain.DrainError),
            ):
                drain.fetch_url("http://mock-daytona:8080/x")

    def test_an_answer_that_is_not_text_is_a_drain_error(self):
        with (
            mock.patch("urllib.request.urlopen", return_value=self.answer(b"\xff\xfe")),
            self.assertRaises(drain.DrainError),
        ):
            drain.fetch_url("http://mock-daytona:8080/x")

    def test_only_a_web_address_is_fetched(self):
        for url in ("file:///etc/passwd", "ftp://host/x", "gopher://h/", "x"):
            with (
                self.subTest(url=url),
                mock.patch("urllib.request.urlopen") as opened,
                self.assertRaises(drain.DrainError),
            ):
                drain.fetch_url(url)
            opened.assert_not_called()

    def test_an_answer_over_the_size_cap_is_refused(self):
        big = b"1" * (drain.MAX_ANSWER_BYTES + 1)
        with (
            mock.patch("urllib.request.urlopen", return_value=self.answer(big)),
            self.assertRaises(drain.DrainError),
        ):
            drain.fetch_url("http://mock-daytona:8080/x")

    def test_an_answer_at_the_size_cap_is_read(self):
        body = b"1" * drain.MAX_ANSWER_BYTES
        with mock.patch("urllib.request.urlopen", return_value=self.answer(body)):
            self.assertEqual(
                len(drain.fetch_url("http://mock-daytona:8080/x")),
                drain.MAX_ANSWER_BYTES,
            )

    def test_psql_is_told_to_skip_its_start_up_file_and_stop_on_error(self):
        seen = []
        fetch = drain.PsqlFetcher(["psql"], lambda argv: seen.append(argv) or "1\n", {})
        fetch.count("SELECT 1")
        self.assertEqual(
            seen[0], ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-At", "-c", "SELECT 1"]
        )


class ANumberFromACommand(unittest.TestCase):
    def read(self, text):
        fetch = drain.PsqlFetcher(
            ["psql"], lambda argv: text, {"kafka_lag_fi_collector": ["lag"]}
        )
        return fetch.infra("kafka_lag_fi_collector")

    def test_one_whole_number_is_read_wherever_it_sits(self):
        self.assertEqual(self.read("12"), 12)
        self.assertEqual(self.read("0\n"), 0)
        self.assertEqual(self.read("Total: 12 workflows\n"), 12)

    def test_noise_that_holds_another_number_is_refused_not_read_as_zero(self):
        for text in (
            "WARN[0000] slow daemon\n5 open\n",
            "GROUP TOPIC PARTITION CURRENT LAG\ng t 0 12000 17000 5000\n",
            "1 2",
        ):
            with self.subTest(text=text), self.assertRaises(drain.DrainError):
                self.read(text)

    def test_no_number_or_a_negative_one_is_refused(self):
        for text in ("", "none", "-1", "lag -3"):
            with self.subTest(text=text), self.assertRaises(drain.DrainError):
                self.read(text)

    def test_a_negative_sandbox_count_is_refused(self):
        for body in (json.dumps({"count": -1}),):
            reader = drain.mock_daytona_reader("http://x", lambda url, b=body: b)
            with self.subTest(body=body), self.assertRaises(drain.DrainError):
                reader()


class TheSetsFileIsChecked(unittest.TestCase):
    def sets(self):
        return json.loads(json.dumps(drain.load_sets()))

    def refused(self, bad):
        with self.assertRaises(drain.DrainError):
            drain.validate_sets(bad)

    def test_a_state_check_needs_a_finished_set_and_a_column(self):
        bad = self.sets()
        bad["checks"]["SandboxSlot.state"]["finished"] = []
        self.refused(bad)
        bad = self.sets()
        del bad["checks"]["SandboxSlot.state"]["column"]
        self.refused(bad)
        bad = self.sets()
        del bad["checks"]["SandboxSlot.state"]["finished"]
        self.refused(bad)

    def test_a_work_value_must_be_a_keyword_or_a_list_of_plain_words(self):
        for value in (
            ["failed'; SELECT 1; --"],
            [],
            "failed",
            "bogus",
            ["nonsuch"],
            [5],
            None,
        ):
            bad = self.sets()
            bad["work"]["j1"]["failed"][0]["values"] = value
            with self.subTest(value=value):
                self.refused(bad)

    def test_the_keywords_and_known_values_are_accepted(self):
        for value in ("finished", "any", ["failed"], ["failed", "canceled"]):
            ok = self.sets()
            ok["work"]["j1"]["failed"][0]["values"] = value
            with self.subTest(value=value):
                drain.validate_sets(ok)

    def test_a_trailing_newline_is_not_a_plain_word(self):
        bad = self.sets()
        bad["checks"]["SandboxSlot.state"]["finished"] = ["released\n"]
        self.refused(bad)
        bad = self.sets()
        bad["checks"]["SandboxSlot.state\n"] = bad["checks"].pop("SandboxSlot.state")
        self.refused(bad)
        bad = self.sets()
        bad["infra"]["kafka_lag_fi_collector\n"] = bad["infra"].pop(
            "kafka_lag_fi_collector"
        )
        self.refused(bad)

    def test_an_organization_id_with_a_trailing_newline_is_refused(self):
        with self.assertRaises(ValueError):
            drain.query(
                "x", drain.load_sets()["checks"]["SandboxSlot.state"], [ORG + "\n"]
            )


class ADrainThatCannotRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def config(self, **extra):
        cfg = {
            "psql": ["psql", "-U", "u"],
            "orgs": [ORG],
            "infra_commands": {n: ["read-" + n] for n in fx.SETS["infra"]},
            **extra,
        }
        path = self.root / "drain-config.json"
        path.write_text(json.dumps(cfg))
        return path

    def drain(self, config, out=None, journey="j4", **kw):
        clock = Clock()
        kw.setdefault("runner", lambda argv: "0\n")
        kw.setdefault("opener", lambda url: "[]")
        return call(
            [
                "drain",
                "--journey",
                journey,
                "--config",
                str(config),
                "--out",
                str(out or self.root / "drain.json"),
            ],
            clock=clock.time,
            sleep=clock.sleep,
            **kw,
        )

    def test_a_command_that_times_out_exits_five_without_its_arguments(self):
        def runner(argv):
            raise subprocess.TimeoutExpired(
                cmd=["psql", f"--secret={SECRET}"], timeout=1
            )

        code, out, err = self.drain(self.config(), runner=runner)
        self.assertEqual(code, 5)
        self.assertNotIn(SECRET, out + err)

    def test_a_web_read_that_breaks_exits_five(self):
        def opener(url):
            raise http.client.RemoteDisconnected("gone")

        code, _, _ = self.drain(
            self.config(daytona_url="http://mock-daytona:8080"),
            journey="j1",
            opener=opener,
        )
        self.assertEqual(code, 5)

    def test_a_config_of_the_wrong_shape_exits_five(self):
        for extra in (
            {"orgs": None},
            {"orgs": "x"},
            {"orgs": [5]},
            {"infra_commands": []},
            {"infra_commands": {"a": "b"}},
            {"psql": None},
            {"psql": "psql"},
            {"timeout_seconds": "bad"},
            {"timeout_seconds": -5},
            {"timeout_seconds": 0},
            {
                "infra_commands": {
                    **{n: ["read-" + n] for n in fx.SETS["infra"]},
                    "kafka_lag_error_feed_trace_available": "read",
                }
            },
            {"timeout_seconds": True},
            {"daytona_url": 5},
        ):
            with self.subTest(extra=extra):
                code, _, _ = self.drain(self.config(**extra))
                self.assertEqual(code, 5)

    def test_a_config_that_is_not_an_object_exits_five(self):
        path = self.root / "list.json"
        path.write_text("[]")
        self.assertEqual(self.drain(path)[0], 5)

    def test_a_config_that_is_not_json_exits_five(self):
        path = self.root / "bad.json"
        path.write_text("{")
        self.assertEqual(self.drain(path)[0], 5)

    def test_an_output_folder_that_does_not_exist_is_made(self):
        out = self.root / "a" / "b" / "drain.json"
        code, _, _ = self.drain(self.config(), out=out)
        self.assertEqual(code, 0)
        self.assertTrue(out.is_file())

    def test_an_output_that_cannot_be_written_exits_five(self):
        blocker = self.root / "blocker"
        blocker.write_text("x")
        code, _, _ = self.drain(self.config(), out=blocker / "drain.json")
        self.assertEqual(code, 5)


class BadBudgetsAndOutputs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = fx.write_bundle(self.root / "run", fx.bundle("j1"))

    def test_a_budgets_file_that_is_missing_or_not_an_object_exits_three(self):
        listed = self.root / "list.json"
        listed.write_text("[]")
        for budgets in (self.root / "none.json", listed):
            with self.subTest(budgets=budgets.name):
                code, _, _ = call(
                    ["check", str(self.run_dir), "--budgets", str(budgets)]
                )
                self.assertEqual(code, 3)
                code, _, _ = call(
                    ["lock", *[str(self.run_dir)] * 5, "--budgets", str(budgets)]
                )
                self.assertEqual(code, 3)

    def test_a_report_folder_that_cannot_be_made_exits_three(self):
        blocker = self.root / "blocker"
        blocker.write_text("x")
        code, _, _ = call(
            [
                "check",
                str(self.run_dir),
                "--out",
                str(blocker / "sub"),
                "--baseline-dir",
                str(self.root / "none"),
            ]
        )
        self.assertEqual(code, 3)

    def test_a_baseline_folder_that_cannot_be_written_exits_three(self):
        dirs = []
        for i, b in enumerate(runs("j1")):
            dirs.append(str(fx.write_bundle(self.root / f"r{i}", b)))
        blocker = self.root / "blocker"
        blocker.write_text("x")
        code, _, _ = call(["lock", *dirs, "--baseline-dir", str(blocker)])
        self.assertEqual(code, 3)

    def test_a_baseline_file_that_cannot_be_read_exits_three(self):
        folder = self.root / "baselines"
        baseline.save(folder, lock(runs("j1")))
        with mock.patch.object(pathlib.Path, "read_text", side_effect=PermissionError):
            with self.assertRaises(baseline.BaselineError):
                baseline.load(folder, "j1")


class FilesThatSayNull(unittest.TestCase):
    def test_a_series_reading_that_is_not_an_object_is_a_bad_value(self):
        for reading in (None, 123, True, [], "count"):
            b = fx.mutate(
                fx.bundle("j6"), "load.series.gateway_overhead_ms.hold", reading
            )
            with self.subTest(reading=reading):
                self.assertEqual(code_of(b), "bad_value")

    def test_a_probes_file_that_holds_null_is_refused_not_skipped(self):
        self.assertEqual(
            code_of(fx.bundle("j1"), raw={"probes.json": "null"}), "bad_value"
        )

    def test_a_required_file_that_holds_null_is_a_bad_value_not_a_missing_file(self):
        for name in ("load", "drain", "resources"):
            with self.subTest(name=name):
                self.assertEqual(
                    code_of(fx.bundle("j1"), raw={f"{name}.json": "null"}), "bad_value"
                )

    def test_a_ram_or_memory_limit_of_zero_is_refused(self):
        for path in (
            "resources.host.ram_total_bytes",
            "resources.clickhouse.memory_limit_bytes",
        ):
            with self.subTest(path=path):
                self.assertEqual(
                    code_of(fx.mutate(fx.bundle("j1"), path, 0)), "bad_value"
                )

    def test_a_ram_or_memory_limit_of_one_byte_is_read(self):
        for path in (
            "resources.host.ram_total_bytes",
            "resources.clickhouse.memory_limit_bytes",
        ):
            b = fx.mutate(fx.bundle("j1"), path, 1)
            with tempfile.TemporaryDirectory() as tmp:
                fx.write_bundle(tmp, b)
                inputs.load_bundle(tmp)


class AStoredBaselineIsChecked(unittest.TestCase):
    def stored(self, **changes):
        found = lock(runs("j1"))
        found.update(changes)
        return found

    def load_from(self, found):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "j1.json").write_text(json.dumps(found))
            return baseline.load(tmp, "j1")

    def test_a_good_baseline_loads(self):
        self.assertEqual(self.load_from(self.stored())["journey"], "j1")

    def test_a_baseline_with_nothing_to_compare_is_refused(self):
        for metrics in ([], {}, None, "x", [1]):
            with (
                self.subTest(metrics=metrics),
                self.assertRaises(baseline.BaselineError),
            ):
                self.load_from(self.stored(metrics=metrics))

    def test_a_metric_that_is_not_a_finite_number_is_refused(self):
        key = "latency.hold.write.p95_ms"
        for value in (None, "180", True, -1.0, float("nan"), float("inf"), [180]):
            found = self.stored()
            found["metrics"][key] = value
            with self.subTest(value=value), self.assertRaises(baseline.BaselineError):
                self.load_from(found)

    def test_a_missing_label_is_refused(self):
        for key, value in (
            ("implementation", ""),
            ("implementation", None),
            ("version", ""),
            ("version", 5),
        ):
            with (
                self.subTest(key=key, value=value),
                self.assertRaises(baseline.BaselineError),
            ):
                self.load_from(self.stored(**{key: value}))

    def test_probes_must_be_finite_numbers_in_an_object(self):
        for probes in (["x"], "x", None, {"main_content_p95_ms": True}):
            with self.subTest(probes=probes), self.assertRaises(baseline.BaselineError):
                self.load_from(self.stored(probes=probes))
        for value in (float("inf"), float("nan"), -5.0, "9"):
            with self.subTest(value=value), self.assertRaises(baseline.BaselineError):
                self.load_from(self.stored(probes={"main_content_p95_ms": value}))

    def test_the_checker_refuses_a_baseline_handed_to_it_in_the_wrong_shape(self):
        for found in (
            self.stored(metrics=[]),
            self.stored(metrics={"latency.hold.write.p95_ms": float("nan")}),
            self.stored(probes=["x"]),
            self.stored(probes={"main_content_p95_ms": True}),
            self.stored(probes={"main_content_p95_ms": float("inf")}),
            self.stored(probes={"main_content_p95_ms": float("nan")}),
        ):
            with self.subTest(found=found), self.assertRaises(inputs.InputError):
                gates.evaluate(fx.bundle("j1"), B, baseline=found)


class AZeroRequestPhase(unittest.TestCase):
    def hold_with_no_requests(self, **failures):
        b = fx.bundle("j1")
        for row in (0, 1):
            b = fx.mutate(b, f"load.phases.hold.requests.{row}.count", 0)
        for kind, count in failures.items():
            b = fx.mutate(b, f"load.phases.hold.requests.0.failures.{kind}", count)
        return b

    def test_failures_with_no_requests_fail_the_error_gates(self):
        for kind in ("unexpected_5xx", "unexpected_429", "other"):
            report = gates.evaluate(self.hold_with_no_requests(**{kind: 50}), B)
            with self.subTest(kind=kind):
                self.assertEqual(
                    [g for g in report["gates"] if g["id"] == f"errors.hold.{kind}"][0][
                        "status"
                    ],
                    "fail",
                )
                self.assertEqual(report["verdict"], "FAIL")

    def test_no_requests_and_no_failures_is_not_an_error(self):
        report = gates.evaluate(self.hold_with_no_requests(), B)
        statuses = {g["id"]: g["status"] for g in report["gates"]}
        self.assertEqual(statuses["errors.hold.unexpected_5xx"], "pass")


class ABaselineMetricTheRunDidNotMeasure(unittest.TestCase):
    def locked(self):
        return lock(runs("j1"))

    def test_a_full_run_that_leaves_out_a_baselined_phase_fails(self):
        b = fx.bundle("j1")
        del b["load"]["phases"]["burst"]
        report = gates.evaluate(b, B, baseline=self.locked())
        failed = {g["id"] for g in report["gates"] if g["status"] == "fail"}
        self.assertIn("regression.latency.burst.write.p95_ms", failed)
        self.assertEqual(report["verdict"], "FAIL")

    def test_a_full_run_whose_class_fell_under_the_sample_floor_fails(self):
        b = fx.bundle("j1")
        for row in (0, 1):
            b = fx.mutate(b, f"load.phases.hold.requests.{row}.count", 5)
        report = gates.evaluate(b, B, baseline=self.locked())
        failed = {g["id"] for g in report["gates"] if g["status"] == "fail"}
        self.assertIn("regression.latency.hold.write.p95_ms", failed)

    def test_a_smoke_run_is_not_failed_for_what_it_leaves_out(self):
        b = fx.bundle("j1", mode="smoke")
        del b["load"]["phases"]["burst"]
        report = gates.evaluate(b, B, baseline=self.locked())
        ids = {g["id"] for g in report["gates"]}
        self.assertNotIn("regression.latency.burst.write.p95_ms", ids)

    def test_a_run_that_measured_everything_is_not_failed(self):
        report = gates.evaluate(fx.bundle("j1"), B, baseline=self.locked())
        self.assertEqual(report["verdict"], "PASS")


class LockingFiveRuns(unittest.TestCase):
    def refused(self, bundles, code, budgets=B):
        with self.assertRaises(baseline.LockRefused) as caught:
            lock(bundles, budgets)
        self.assertEqual(caught.exception.code, code)

    def test_the_same_run_five_times_is_refused(self):
        same = runs("j1")
        for b in same:
            b["run"]["run_id"] = "j1-0"
        self.refused(same, "duplicate_run")

    def test_runs_of_different_modes_are_refused(self):
        mixed = runs("j1")
        mixed[4] = fx.bundle("j1", mode="smoke")
        mixed[4]["run"]["run_id"] = "j1-4"
        self.refused(mixed, "mixed_mode")

    def test_runs_that_measured_different_classes_are_refused(self):
        mixed = runs("j6")
        mixed[2] = fx.mutate(mixed[2], "load.series.gateway_overhead_ms.burst.count", 5)
        self.refused(mixed, "bad_metrics")

    def test_runs_with_no_labels_are_refused(self):
        for key in ("implementation", "version"):
            unlabelled = [fx.mutate(b, f"run.{key}", "") for b in runs("j1")]
            with self.subTest(key=key):
                self.refused(unlabelled, "unlabelled")

    def test_a_probe_median_is_kept_only_when_every_run_has_probes(self):
        everyone = lock(runs("j1"))
        self.assertIn("main_content_p95_ms", everyone["probes"])
        some = runs("j1")
        del some[3]["probes"]
        self.assertEqual(lock(some)["probes"], {})

    def test_a_median_exactly_at_the_ratchet_line_is_not_refused_by_rounding(self):
        budgets = copy.deepcopy(B)
        budgets["baseline"]["ratchet_factor"] = 1.15
        edge = 1500 / 1.15
        self.assertGreater(1.15 * edge, 1500)
        bundles = runs("j1")
        bundles = [
            fx.mutate(b, "load.phases.hold.requests.0.p95_ms", edge) for b in bundles
        ]
        self.assertIn("latency.hold.write.p95_ms", lock(bundles, budgets)["metrics"])


class TheStoreIsCareful(unittest.TestCase):
    def test_only_a_known_journey_has_a_file(self):
        for journey in ("../x", "j9", "", "J1", "j1/../j2", "j1.json"):
            with (
                self.subTest(journey=journey),
                self.assertRaises(baseline.BaselineError),
            ):
                baseline.path_for("/tmp", journey)
        for journey in inputs.JOURNEYS:
            self.assertEqual(baseline.path_for("/tmp", journey).name, f"{journey}.json")

    def test_a_failed_write_leaves_the_old_file_and_no_scraps(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = lock(runs("j1"))
            baseline.save(tmp, first)
            second = dict(first, version="c" * 40)
            with (
                mock.patch("os.replace", side_effect=OSError("disk")),
                self.assertRaises(OSError),
            ):
                baseline.save(tmp, second)
            self.assertEqual(baseline.load(tmp, "j1")["version"], first["version"])
            self.assertEqual(os.listdir(tmp), ["j1.json"])

    def test_a_save_replaces_the_file_whole(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = lock(runs("j1"))
            baseline.save(tmp, first)
            baseline.save(tmp, dict(first, version="c" * 40))
            self.assertEqual(baseline.load(tmp, "j1")["version"], "c" * 40)
            self.assertEqual(os.listdir(tmp), ["j1.json"])


class TheReportReadsWell(unittest.TestCase):
    def test_a_host_kill_with_no_container_killed_has_no_leading_separator(self):
        b = fx.mutate(fx.bundle("j1"), "resources.host.oom_kill_delta", 3)
        report = gates.evaluate(b, B)
        detail = [g for g in report["gates"] if g["id"] == "resources.oom"][0]["detail"]
        self.assertEqual(detail, "host oom_kill +3")

    def test_a_series_under_the_sample_floor_is_listed_as_under_sampled(self):
        b = fx.mutate(fx.bundle("j6"), "load.series.gateway_overhead_ms.hold.count", 5)
        report = gates.evaluate(b, B)
        self.assertIn("gateway_overhead_ms", report["under_sampled"]["hold"])

    def test_a_series_at_the_floor_is_not_listed(self):
        b = fx.mutate(fx.bundle("j6"), "load.series.gateway_overhead_ms.hold.count", 20)
        report = gates.evaluate(b, B)
        self.assertNotIn("gateway_overhead_ms", report["under_sampled"].get("hold", []))

    def test_an_attempt_below_one_is_not_judged(self):
        for attempt in (0, -1):
            with self.subTest(attempt=attempt), self.assertRaises(inputs.InputError):
                gates.evaluate(fx.bundle("j1"), B, attempt=attempt)

    def test_a_required_check_must_sit_in_its_own_list(self):
        b = fx.bundle("j1")
        details = b["drain"]["details"]
        details["infra"].append({"name": "HostedHarnessJob.state", "value": 0})
        details["checks"] = [
            c for c in details["checks"] if c["name"] != "HostedHarnessJob.state"
        ]
        report = gates.evaluate(b, B)
        gate = [g for g in report["gates"] if g["id"] == "drain.required_checks"][0]
        self.assertEqual(gate["status"], "fail")
        self.assertIn("HostedHarnessJob.state", gate["detail"])

    def test_an_infra_reading_must_not_hide_in_the_checks_list(self):
        b = fx.bundle("j1")
        details = b["drain"]["details"]
        details["checks"].append(
            {"name": "temporal_open_hosted_harness_workflows", "violations": 0}
        )
        details["infra"] = [
            i
            for i in details["infra"]
            if i["name"] != "temporal_open_hosted_harness_workflows"
        ]
        report = gates.evaluate(b, B)
        gate = [g for g in report["gates"] if g["id"] == "drain.required_checks"][0]
        self.assertEqual(gate["status"], "fail")


if __name__ == "__main__":
    unittest.main()
