"""The command line: exit codes the tester's runner acts on, and the files it leaves behind."""

import contextlib
import io
import json
import pathlib
import tempfile
import unittest

import scale_baseline as baseline
import scale_budgets
import scale_check as cli
import scale_fixtures as fx

B = scale_budgets.load()
ORG = "11111111-1111-4111-8111-111111111111"


def call(argv, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv, **kw)
    return code, out.getvalue(), err.getvalue()


class Check(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def bundle_dir(self, b, name="run"):
        return fx.write_bundle(self.root / name, b)

    def test_a_clean_run_exits_zero_and_leaves_a_report(self):
        run = self.bundle_dir(fx.bundle("j1"))
        code, out, _ = call(
            ["check", str(run), "--baseline-dir", str(self.root / "none")]
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("### Scale: j1 — PASS"))
        report = json.loads((run / "report.json").read_text())
        self.assertEqual(report["verdict"], "PASS")
        self.assertTrue(
            (run / "report.md").read_text().startswith("### Scale: j1 — PASS")
        )

    def test_the_report_can_go_to_another_folder(self):
        run = self.bundle_dir(fx.bundle("j1"))
        out_dir = self.root / "elsewhere"
        code, _, _ = call(
            [
                "check",
                str(run),
                "--out",
                str(out_dir),
                "--baseline-dir",
                str(self.root / "none"),
            ]
        )
        self.assertEqual(code, 0)
        self.assertTrue((out_dir / "report.json").exists())
        self.assertFalse((run / "report.json").exists())

    def test_a_failing_run_exits_one(self):
        run = self.bundle_dir(fx.mutate(fx.bundle("j1"), "drain.in_flight", 2))
        code, out, _ = call(
            ["check", str(run), "--baseline-dir", str(self.root / "none")]
        )
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)

    def test_an_interrupted_run_exits_75_and_is_not_judged(self):
        b = fx.bundle("j1")
        b["run"]["outcome"] = "interrupted"
        b["run"]["exit_code"] = 75
        run = self.bundle_dir({"run": b["run"]})
        code, out, _ = call(["check", str(run)])
        self.assertEqual(code, 75)
        self.assertIn("INTERRUPTED", out)
        self.assertFalse(json.loads((run / "report.json").read_text())["storable"])

    def test_a_borderline_regression_exits_two_then_one_on_the_rerun(self):
        base_dir = self.root / "baselines"
        b = fx.mutate(fx.bundle("j1"), "load.phases.hold.requests.0.p95_ms", 1250.0)
        locked = {
            "schema": "scale-baseline/1",
            "journey": "j1",
            "implementation": "python-django",
            "version": "dev-tip",
            "locked_at": "2026-12-20T00:00:00Z",
            "runs": ["a", "b", "c", "d", "e"],
            "metrics": {
                "latency.hold.write.p95_ms": 1000.0,
                "postgres.total_connections_peak": 150.0,
                "drain.seconds": 60.0,
                "work.reaped_pct": 0.1,
            },
            "probes": {},
        }
        baseline.save(base_dir, locked)
        run = self.bundle_dir(b)
        code, out, _ = call(["check", str(run), "--baseline-dir", str(base_dir)])
        self.assertEqual(code, 2)
        self.assertIn("--attempt 2", out)
        code, _, _ = call(
            ["check", str(run), "--baseline-dir", str(base_dir), "--attempt", "2"]
        )
        self.assertEqual(code, 1)

    def test_a_missing_baseline_is_said_not_hidden(self):
        run = self.bundle_dir(fx.bundle("j1"))
        _, out, _ = call(["check", str(run), "--baseline-dir", str(self.root / "none")])
        self.assertIn("no baseline", out.lower())

    def test_input_errors_exit_three_with_the_code(self):
        b = fx.bundle("j1")
        del b["load"]
        run = self.bundle_dir(b)
        code, _, err = call(["check", str(run)])
        self.assertEqual(code, 3)
        self.assertIn("missing_file", err)

    def test_a_bad_attempt_number_is_refused(self):
        run = self.bundle_dir(fx.bundle("j1"))
        code, _, _ = call(["check", str(run), "--attempt", "0"])
        self.assertEqual(code, 3)

    def test_a_failed_run_exits_one_writes_report_and_skips_baseline_dir(self):
        b = fx.bundle("smoke")
        b["run"]["outcome"] = "failed"
        b["run"]["exit_code"] = 3
        b["run"]["reason"] = (
            "locust exited 2 (failed stop checks: smoke_completed_job_required)"
        )
        run = self.bundle_dir({"run": b["run"], "load": b["load"]})
        bad_baselines = self.root / "corrupt-baselines"
        bad_baselines.mkdir()
        (bad_baselines / "smoke.json").write_text("{corrupt", encoding="utf-8")
        code, out, err = call(["check", str(run), "--baseline-dir", str(bad_baselines)])
        self.assertEqual(code, 1, err)
        self.assertIn("FAIL", out)
        self.assertIn("run.outcome", out)
        self.assertIn("smoke_completed_job_required", out)
        self.assertTrue((run / "report.json").is_file())
        self.assertTrue((run / "report.md").is_file())

    def test_lock_refuses_a_failed_run(self):
        dirs = []
        for i in range(5):
            b = fx.bundle("j1")
            b["run"]["run_id"] = f"j1-fail-{i}"
            if i == 2:
                b["run"]["outcome"] = "failed"
                b["run"]["exit_code"] = 3
                b["run"]["reason"] = "locust exited 2"
                dirs.append(
                    str(fx.write_bundle(self.root / f"rf{i}", {"run": b["run"]}))
                )
            else:
                dirs.append(str(fx.write_bundle(self.root / f"rf{i}", b)))
        target = self.root / "baselines-fail"
        code, _, err = call(
            ["lock", *dirs, "--baseline-dir", str(target), "--now", "x"]
        )
        self.assertEqual(code, 4)
        self.assertIn("failing_run", err)


class Lock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def five(self, **kw):
        dirs = []
        for i in range(5):
            b = fx.bundle("j1")
            b["run"]["run_id"] = f"j1-{i}"
            dirs.append(str(fx.write_bundle(self.root / f"r{i}", b)))
        return dirs

    def test_five_clean_runs_write_the_baseline(self):
        target = self.root / "baselines"
        code, out, _ = call(
            [
                "lock",
                *self.five(),
                "--baseline-dir",
                str(target),
                "--now",
                "2026-12-20T00:00:00Z",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            baseline.load(target, "j1")["locked_at"], "2026-12-20T00:00:00Z"
        )
        self.assertIn("j1.json", out)

    def test_a_refused_lock_exits_four_and_writes_nothing(self):
        target = self.root / "baselines"
        code, _, err = call(
            ["lock", *self.five()[:4], "--baseline-dir", str(target), "--now", "x"]
        )
        self.assertEqual(code, 4)
        self.assertIn("wrong_count", err)
        self.assertFalse(target.exists() and list(target.glob("*.json")))

    def test_an_existing_baseline_is_not_replaced_without_asking(self):
        target = self.root / "baselines"
        dirs = self.five()
        self.assertEqual(
            call(["lock", *dirs, "--baseline-dir", str(target), "--now", "t1"])[0], 0
        )
        code, _, err = call(
            ["lock", *dirs, "--baseline-dir", str(target), "--now", "t2"]
        )
        self.assertEqual(code, 4)
        self.assertIn("--replace", err)
        self.assertEqual(baseline.load(target, "j1")["locked_at"], "t1")
        self.assertEqual(
            call(
                [
                    "lock",
                    *dirs,
                    "--baseline-dir",
                    str(target),
                    "--now",
                    "t2",
                    "--replace",
                ]
            )[0],
            0,
        )
        self.assertEqual(baseline.load(target, "j1")["locked_at"], "t2")


class Drain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def config(self, **extra):
        cfg = {
            "psql": ["docker", "exec", "pg", "psql", "-U", "u", "-d", "d"],
            "orgs": [ORG],
            "daytona_url": "http://mock-daytona:8080",
            "infra_commands": {
                n: ["count-" + n]
                for n in fx.SETS["infra"]
                if n != "mock_daytona_active_sandboxes"
            },
            **extra,
        }
        path = self.root / "drain-config.json"
        path.write_text(json.dumps(cfg))
        return path

    class Clock:
        now = 0.0

        def time(self):
            return self.now

        def sleep(self, s):
            self.now += s

    def test_it_writes_a_drain_file_the_checker_can_read(self):
        clock = self.Clock()
        out_file = self.root / "drain.json"
        code, _, _ = call(
            [
                "drain",
                "--journey",
                "j1",
                "--config",
                str(self.config()),
                "--out",
                str(out_file),
            ],
            runner=lambda argv: "0\n",
            opener=lambda url: json.dumps({"count": 0, "ids": []}),
            clock=clock.time,
            sleep=clock.sleep,
        )
        self.assertEqual(code, 0)
        written = json.loads(out_file.read_text())
        self.assertEqual(written["journey"], "j1")
        self.assertEqual(written["in_flight"], 0)
        self.assertEqual(written["drain_seconds"], 0.0)

    def test_stuck_work_is_polled_and_reported_after_the_timeout(self):
        clock = self.Clock()
        out_file = self.root / "drain.json"
        code, _, _ = call(
            [
                "drain",
                "--journey",
                "j1",
                "--config",
                str(self.config()),
                "--out",
                str(out_file),
            ],
            runner=lambda argv: "3\n",
            opener=lambda url: json.dumps({"count": 0}),
            clock=clock.time,
            sleep=clock.sleep,
        )
        self.assertEqual(code, 0)
        written = json.loads(out_file.read_text())
        self.assertTrue(written["details"]["timed_out"])
        self.assertGreater(written["in_flight"], 0)

    def test_a_reader_that_cannot_answer_exits_five_and_writes_no_file(self):
        out_file = self.root / "drain.json"
        code, _, err = call(
            [
                "drain",
                "--journey",
                "j1",
                "--config",
                str(self.config()),
                "--out",
                str(out_file),
            ],
            runner=lambda argv: "ERROR: nope\n",
            opener=lambda url: "{}",
            clock=self.Clock().time,
            sleep=lambda s: None,
        )
        self.assertEqual(code, 5)
        self.assertFalse(out_file.exists())
        self.assertIn("drain", err.lower())


class Edges(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_a_missing_command_or_argument_is_an_input_error(self):
        self.assertEqual(call([])[0], 3)
        self.assertEqual(call(["drain"])[0], 3)
        self.assertEqual(call(["drain", "--journey", "j1", "--config", "c"])[0], 3)

    def test_the_report_goes_to_nested_folders_and_is_stable_text(self):
        run = fx.write_bundle(self.root / "run", fx.bundle("j1"))
        target = self.root / "a" / "b"
        code, _, _ = call(
            [
                "check",
                str(run),
                "--out",
                str(target),
                "--baseline-dir",
                str(self.root / "none"),
            ]
        )
        self.assertEqual(code, 0)
        text = (target / "report.json").read_text()
        self.assertEqual(
            text, json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"
        )

    def test_the_drain_file_is_stable_text(self):
        cfg = self.root / "cfg.json"
        cfg.write_text(
            json.dumps(
                {
                    "psql": ["psql"],
                    "orgs": [ORG],
                    "daytona_url": "http://d",
                    "infra_commands": {
                        n: ["c"]
                        for n in fx.SETS["infra"]
                        if n != "mock_daytona_active_sandboxes"
                    },
                }
            )
        )
        out_file = self.root / "d.json"
        code, _, _ = call(
            ["drain", "--journey", "j5", "--config", str(cfg), "--out", str(out_file)],
            runner=lambda argv: "0\n",
            opener=lambda url: "[]",
            clock=lambda: 0.0,
            sleep=lambda s: None,
        )
        self.assertEqual(code, 0)
        text = out_file.read_text()
        self.assertEqual(
            text, json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"
        )


class ProcessExitCodes(unittest.TestCase):
    """The exit code of the real script, as the runner sees it."""

    def run_script(self, bundle):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            folder = fx.write_bundle(pathlib.Path(tmp) / "run", bundle)
            return subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(pathlib.Path(__file__).with_name("scale_check.py")),
                    "check",
                    str(folder),
                    "--baseline-dir",
                    str(pathlib.Path(tmp) / "none"),
                ],
                capture_output=True,
                text=True,
                check=False,
            ).returncode

    def test_a_passing_run_exits_zero(self):
        self.assertEqual(self.run_script(fx.bundle("j1")), 0)

    def test_a_failing_run_exits_one(self):
        self.assertEqual(
            self.run_script(fx.mutate(fx.bundle("j1"), "drain.in_flight", 1)), 1
        )

    def test_a_run_whose_failures_were_all_intended_exits_zero(self):
        b = fx.mutate(fx.bundle("j1"), "drain.failed_count", 50)
        b = fx.mutate(b, "run.intentional_failures", 50)
        self.assertEqual(self.run_script(b), 0)

    def test_the_old_intentional_option_of_the_drain_command_is_gone(self):
        code, _, _ = call(
            [
                "drain",
                "--journey",
                "j1",
                "--config",
                "c",
                "--out",
                "o",
                "--intentional",
                "5",
            ]
        )
        self.assertEqual(code, 3)


if __name__ == "__main__":
    unittest.main()
