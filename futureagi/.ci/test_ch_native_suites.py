"""Native measurement contracts; required Backend CI discovery runs before installs."""

import io
import json
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

CI = Path(__file__).resolve().parent
BACKEND = CI.parent
GITHUB = BACKEND.parent / ".github"
WORKFLOW = (GITHUB / "workflows/ch-native-suites.yml").read_text()
HARNESS = (CI / "measure-ch-native.sh").read_text()
RUNNER = CI / "ch_native_suites.py"


def block(text, key):
    """Get an indented mapping body from the workflow or Compose text."""
    header = rf"(?P<quote>['\"]?){re.escape(key)}(?P=quote)"
    match = re.search(rf"^{header}:\n(?P<body>(?:[ \t].*\n|\n)*)", text, re.MULTILINE)
    if not match:
        raise AssertionError(f"Missing {key!r} block")
    return textwrap.dedent(match["body"])


class NativeMeasurementTest(unittest.TestCase):
    def test_not_a_pr_queue_or_required_job(self):
        triggers = re.findall(r"^(\S+?):", block(WORKFLOW, "on"), re.MULTILINE)
        self.assertCountEqual(triggers, ["schedule", "workflow_dispatch"])
        self.assertEqual(block(WORKFLOW, "permissions").strip(), "contents: read")
        self.assertRegex(block(WORKFLOW, "concurrency"), r"(?m)^group: .*github\.ref")
        job = block(block(WORKFLOW, "jobs"), "measure")
        (name,) = re.findall(r"^name: (.+)$", job, re.MULTILINE)
        verifier = GITHUB / "merge-queue/verify-queue.py"
        contexts = runpy.run_path(str(verifier))["CONTEXTS"]
        self.assertNotIn(name.strip("'\""), contexts)
        self.assertNotRegex(job, r"(?m)^\s*(?:- )?continue-on-error:")

    def test_uv_installs_the_group_that_pins_chdb(self):
        project = tomllib.loads((BACKEND / "pyproject.toml").read_text())
        lock = tomllib.loads((BACKEND / "uv.lock").read_text())
        (chdb,) = (p for p in lock["package"] if p["name"] == "chdb")
        pins = [dep.split(";")[0] for dep in project["dependency-groups"]["dev"]]
        self.assertIn(f"chdb=={chdb['version']}", pins)
        steps = block(block(block(WORKFLOW, "jobs"), "measure"), "steps")
        (sync,) = re.findall(r"^\s*(uv sync .+)$", steps, re.MULTILINE)
        for flag in (
            "--frozen",
            "--all-extras",
            "--group dev",
            "--no-install-package en-core-web-sm",
        ):
            self.assertIn(flag, sync)
        self.assertLess(steps.index("lock_wheels.py fetch"), steps.index(sync))
        self.assertLess(
            steps.index(sync), steps.index("--offline --no-deps --require-hashes")
        )
        self.assertIn("lock_wheels.py check uv.lock .venv/bin/python", steps)

    def test_clickhouse_is_the_backend_compose_service_with_a_loopback_alias(self):
        base = "docker-compose.test.yml"
        backend_ci = (GITHUB / "workflows/backend-ci.yml").read_text()
        self.assertIn(f"docker compose -f {base}", backend_ci)
        self.assertIn(f"-f {base} -f .ci/compose.ch-native.yml", HARNESS)
        self.assertIn("run: bash .ci/measure-ch-native.sh", WORKFLOW)
        services = block((BACKEND / base).read_text(), "services")
        override = (CI / "compose.ch-native.yml").read_text()
        overlay = block(block(override, "services"), "test-clickhouse")
        self.assertRegex(block(services, "test-clickhouse"), r"(?m)^image: \S+")
        self.assertNotRegex(overlay, r"(?m)^image:")  # inherit the base image
        self.assertEqual(block(overlay, "ports").strip(), '- "127.0.0.1:29073:9000"')
        self.assertRegex(overlay, r"(?m)^hostname: catalog-session-test$")
        network = block(block(override, "networks"), "default")
        self.assertIn("name: ${COMPOSE_PROJECT_NAME}_default", network)
        self.assertIn('docker compose -p "$COMPOSE_PROJECT_NAME"', HARNESS)
        self.assertLess(
            HARNESS.index("Compose project is already in use"), HARNESS.index("trap ")
        )

    def test_prepare_the_shared_database_once_before_measurement(self):
        backend_ci = (GITHUB / "workflows/backend-ci.yml").read_text()
        fetch = ".ci/fetch_migrated_db.py"
        self.assertIn(fetch, backend_ci)
        self.assertLess(
            WORKFLOW.index(fetch), WORKFLOW.index("bash .ci/measure-ch-native.sh")
        )
        # Both helpers address the fixed Backend CI project, not just its DB name.
        helpers = "../.github/actions/backend-test-packages/database"
        for helper in (BACKEND / helpers / "key.sh", CI / "migrated_db.py"):
            self.assertIn("-p futureagi-test", helper.read_text())
        self.assertIn("export COMPOSE_PROJECT_NAME=futureagi-test", HARNESS)
        before, after = HARNESS.split(".ci/ch_native_suites.py run")
        migrate = "uv run pytest .ci/migrated_db.py --create-db -q"
        restore = "python3 -I .ci/db_dump.py restore"
        shared_commands = (
            f"{helpers}/key.sh",
            f"{helpers}/verify-record.sh",
            restore,
            migrate,
        )
        for command in shared_commands:
            self.assertIn(command, backend_ci)
        commands = [
            f"key=$(bash {helpers}/key.sh)",
            f'bash {helpers}/verify-record.sh "$record" "$key"',
            '"${db[@]}" createdb -U test_user "$PG_TEST_DB"',
            f'{restore} "$record/dump.sql.gz" test_user "$PG_TEST_DB"',
            'CI_PRESEED_DIGEST="$out/replayed" uv run pytest .ci/migrated_db.py -q',
            'cmp "$out/replayed" "$record/preseed"; then',
            migrate,
            "[[ $status == ready ]] || exit 1",
            'export PG_DB="$PG_TEST_DB"',
        ]
        for command in commands:
            self.assertEqual(before.count(command), 1, command)
        offsets = [before.index(command) for command in commands]
        self.assertEqual(offsets, sorted(offsets))
        self.assertNotIn("--create-db", after)
        self.assertRegex((BACKEND / "pytest.ini").read_text(), r"(?m)^\s+--reuse-db$")
        self.assertEqual(HARNESS.count('"${compose[@]}" down'), 1)
        self.assertIn("trap '\"${compose[@]}\" down -v' EXIT", before)

    def test_runner_selects_the_live_rule_and_surviving_measured_native_files_once(
        self,
    ):
        self.assertIn(".ci/ch_native_suites.py run", HARNESS)
        rules = json.loads((CI / "runtime-skips.json").read_text())
        (live,) = (r for r in rules if "FI_LIVE_CH_TESTS" in r["reason"])
        snapshot = CI / "fixtures/runtime-skips-measured-oss.json"
        expected = set(live["files"]) | {
            pair["file"]
            for pair in json.loads(snapshot.read_text())["pairs"]
            if (BACKEND / pair["file"]).is_file()
            and (
                "chdb" in pair["reason"].lower()
                or re.fullmatch(live["reason"], pair["reason"])
            )
        }
        listed = subprocess.check_output(
            [sys.executable, "-IS", RUNNER, "list"], text=True
        )
        self.assertEqual(listed.splitlines(), sorted(expected))

    def test_cli_missing_live_files_block_run_but_report_the_whole_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp)
            ci = backend / ".ci"
            (ci / "fixtures").mkdir(parents=True)
            runner = shutil.copyfile(RUNNER, ci / RUNNER.name)

            def cli(*args):
                return subprocess.run(
                    [sys.executable, "-IS", runner, *args],
                    capture_output=True,
                    text=True,
                )

            live = "tests/test_a_live.py"
            missing = ["tests/test_b_missing.py", "tests/test_d_missing.py"]
            survivor = "tests/test_c_retired.py"
            removed = "tests/test_removed.py"
            (backend / "tests").mkdir()
            for path in [live, survivor, *missing]:
                (backend / path).touch()
            (ci / "fixtures/runtime-skips-retired.json").write_text(
                json.dumps({"files": [survivor, removed, missing[0]]})
            )
            rule = {
                "reason": "Skipped: live ClickHouse tests are opt-in: set FI_LIVE_CH_TESTS=1",
                "files": dict.fromkeys([live, *missing], 1),
            }
            (ci / "runtime-skips.json").write_text(json.dumps([rule]))
            expected = sorted([live, *missing, survivor])
            listed = cli("list")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual(listed.stdout.splitlines(), expected)

            # One missing path is also retired, but its live rule still requires it.
            for path in missing:
                (backend / path).unlink()
            errors = [f"Missing live native test file: {path!r}" for path in missing]
            out = backend / "out"
            stale = (out / "results" / live).with_suffix(".json")
            stale.parent.mkdir(parents=True)
            stale.write_text(json.dumps({"status": "measured", "passed": 1}))
            prep = {"path": "restored dump", "status": "ready", "seconds": 9}
            (out / "db-preparation.json").write_text(json.dumps(prep))
            (backend / "pytest.py").write_text(
                "from pathlib import Path\nPath('pytest-started').touch()\n"
            )
            for result in (cli("list"), cli("run", out)):
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                for error in errors:
                    self.assertIn(error, result.stderr)
            self.assertFalse((backend / "pytest-started").exists())
            self.assertFalse((out / "junit").exists())

            # Restoring the inventory cannot turn the blocked run into a pass.
            for path in missing:
                (backend / path).touch()
            result = cli("summary", out)
            self.assertEqual(result.returncode, 1, result.stderr)
            summary = json.loads((out / "summary.json").read_text())
            self.assertEqual(summary["selection_errors"], errors)
            for error in errors:
                self.assertIn(error, result.stdout)
            self.assertEqual([row["file"] for row in summary["files"]], expected)
            for row in summary["files"]:
                self.assertIn(f"| `{row['file']}` | not run |", result.stdout)
                self.assertEqual(row["status"], "not run")
                self.assertIsNone(row["passed"])
                self.assertIsNone(row["seconds"])

    def test_invalid_paths_are_diagnostics_not_result_lookup_paths(self):
        inventory = runpy.run_path(str(RUNNER))["selection_inventory"]
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp) / "backend"
            ci = backend / ".ci"
            (ci / "fixtures").mkdir(parents=True)
            (backend / "tests").mkdir()
            outside = Path(tmp) / "test_outside.py"
            outside.touch()
            escape = "../test_outside.py"
            link = "tests/test_link.py"
            valid = "tests/test_valid.py"
            loop = "tests/test_loop.py"
            (backend / loop).symlink_to("test_loop.py")
            (backend / link).symlink_to(outside)
            (backend / valid).touch()
            (ci / "runtime-skips.json").write_text("[]")
            (ci / "fixtures/runtime-skips-retired.json").write_text(
                json.dumps({"files": [escape, link, loop, valid]})
            )
            files, errors = inventory(ci)
            self.assertEqual(files, [valid])
            self.assertEqual(
                errors,
                [f"Not a backend test file: {p!r}" for p in (escape, link, loop)],
            )

    def test_passing_junit_without_setup_durations_is_not_measured(self):
        runner = runpy.run_path(str(RUNNER))
        path = "tests/test_plain.py"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            report = (out / "junit" / path).with_suffix(".xml")
            report.parent.mkdir(parents=True)
            report.write_text(
                '<testsuites><testsuite failures="0" errors="0" skipped="0">'
                '<testcase time="99"/></testsuite></testsuites>'
            )
            plain = subprocess.CompletedProcess([], 0, stdout=b"1 passed in 99.00s\n")
            with patch.object(subprocess, "run", return_value=plain):
                with redirect_stdout(io.StringIO()):
                    self.assertFalse(runner["measure"]([path], out))
            row = json.loads((out / "results" / path).with_suffix(".json").read_text())
            self.assertEqual(row["status"], "no setup timing")
            self.assertEqual(row["passed"], 1)
            self.assertIsNone(row["setup_seconds"])

    def test_timeout_and_next_completed_file_exclude_slow_log_from_wall_time(self):
        runner = runpy.run_path(str(RUNNER))
        files = ["tests/test_slow.py", "tests/test_next.py"]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            report = (out / "junit" / files[1]).with_suffix(".xml")
            report.parent.mkdir(parents=True)
            report.write_text(
                '<testsuites><testsuite failures="0" errors="0" skipped="0">'
                '<testcase time="20.0"/><testcase time="5.0"/>'
                "</testsuite></testsuites>"
            )
            prep = {"status": "ready", "path": "restored dump", "seconds": 9}
            (out / "db-preparation.json").write_text(json.dumps(prep))
            durations = textwrap.dedent("""\
                ============ slowest durations ============
                18.67s call     tests/test_next.py::test_a
                1.33s setup    tests/test_next.py::test_a
                0.00s setup    tests/test_next.py::test_b
                0.01s teardown tests/test_next.py::test_b
                2 passed in 25.10s
                """)

            class SlowLog(io.StringIO):
                elapsed = 0

                def write(self, text):
                    self.elapsed += 7
                    return super().write(text)

                def flush(self):
                    self.elapsed += 5
                    super().flush()

            log = SlowLog()

            def fake_child(argv, **kwargs):
                if argv[-1] == files[0]:
                    log.elapsed += kwargs["timeout"] + 1  # includes child cleanup
                    raise subprocess.TimeoutExpired(
                        argv, kwargs["timeout"], output=b"partial\xff"
                    )
                log.elapsed += 25
                output = durations.replace("\n", "\r").encode()
                return subprocess.CompletedProcess(argv, 0, stdout=output)

            with (
                patch.object(runner["time"], "monotonic", lambda: log.elapsed),
                patch.object(subprocess, "run", side_effect=fake_child) as run,
                redirect_stdout(log),
            ):
                self.assertFalse(runner["measure"](files, out))
            self.assertIn("partial�", log.getvalue())
            self.assertIn(durations, log.getvalue())
            self.assertEqual([call.args[0][-1] for call in run.call_args_list], files)
            for call in run.call_args_list:
                argv = call.args[0]
                self.assertNotIn("-p", argv)  # stock pytest-django DB setup
                self.assertIn("--durations=0", argv)
                self.assertIn("--durations-min=0", argv)
                self.assertEqual(call.kwargs["stdout"], subprocess.PIPE)
                self.assertFalse(call.kwargs.get("text"))
                self.assertNotIn("--create-db", argv)
                self.assertNotIn("env", call.kwargs)  # inherit the one prepared DB
                self.assertEqual(call.kwargs["timeout"], runner["FILE_TIMEOUT_SECONDS"])
            with redirect_stdout(io.StringIO()) as markdown:
                self.assertFalse(runner["summarize"](files, out, []))
            self.assertIn("| Setup s |", markdown.getvalue())
            self.assertIn("restored dump (ready), 9 s", markdown.getvalue())
            summary = json.loads((out / "summary.json").read_text())
            self.assertEqual(summary["db_preparation"], prep)
            timeout, completed = summary["files"]
            self.assertEqual(timeout["status"], "timeout")
            self.assertIsNone(timeout["exit_code"])
            self.assertEqual(timeout["seconds"], runner["FILE_TIMEOUT_SECONDS"] + 1)
            self.assertIsNone(timeout["setup_seconds"])
            self.assertEqual(completed["seconds"], 25)
            self.assertEqual(completed["setup_seconds"], 1.33)
            self.assertEqual(completed["status"], "measured")
            self.assertEqual(completed["passed"], 2)


if __name__ == "__main__":
    unittest.main()
