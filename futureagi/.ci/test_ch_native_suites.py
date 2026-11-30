"""Native measurement contracts; required Backend CI discovery runs before installs."""

import json
import re
import runpy
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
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
        self.assertIn('export COMPOSE_PROJECT_NAME="ch-native-', HARNESS)
        self.assertIn('docker compose -p "$COMPOSE_PROJECT_NAME"', HARNESS)

    def test_runner_selects_the_live_rule_and_surviving_measured_native_files_once(self):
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
            [sys.executable, "-I", RUNNER, "list"], text=True
        )
        self.assertEqual(listed.splitlines(), sorted(expected))

    def test_missing_retired_files_are_optional_but_live_files_are_required(self):
        select = runpy.run_path(str(RUNNER))["selected_files"]
        with tempfile.TemporaryDirectory() as tmp:
            ci = Path(tmp) / ".ci"
            (ci / "fixtures").mkdir(parents=True)
            path = "tests/test_new_native.py"
            (ci.parent / "tests").mkdir()
            (ci.parent / path).touch()
            retired = ci / "fixtures/runtime-skips-retired.json"
            retired.write_text(json.dumps({"files": ["tests/test_removed.py"]}))
            rule = {
                "reason": "Skipped: live ClickHouse tests are opt-in: set FI_LIVE_CH_TESTS=1",
                "files": {path: 1},
            }
            (ci / "runtime-skips.json").write_text(json.dumps([rule]))
            self.assertEqual(select(ci), [path])
            # A retired copy never makes a path optional while a live rule names it.
            retired.write_text(json.dumps({"files": [path]}))
            (ci.parent / path).unlink()
            with self.assertRaisesRegex(ValueError, "Missing live native test file"):
                select(ci)
            (ci / "runtime-skips.json").write_text("[]")
            self.assertEqual(select(ci), [])

    def test_timeout_is_reported_as_a_failure_and_the_next_file_runs(self):
        runner = runpy.run_path(str(RUNNER))
        files = ["tests/test_slow.py", "tests/test_next.py"]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            report = (out / "junit" / files[1]).with_suffix(".xml")
            report.parent.mkdir(parents=True)
            report.write_text(
                '<testsuites><testsuite failures="0" errors="0" skipped="0">'
                "<testcase/></testsuite></testsuites>"
            )
            outcomes = [
                subprocess.TimeoutExpired("pytest", runner["FILE_TIMEOUT_SECONDS"]),
                subprocess.CompletedProcess([], 0),
            ]
            with patch.object(subprocess, "run", side_effect=outcomes) as run:
                self.assertFalse(runner["measure"](files, out))
            self.assertEqual([call.args[0][-1] for call in run.call_args_list], files)
            for call in run.call_args_list:
                self.assertEqual(call.kwargs["timeout"], runner["FILE_TIMEOUT_SECONDS"])
            self.assertFalse(runner["summarize"](files, out))
            timeout, completed = json.loads((out / "summary.json").read_text())
            self.assertEqual(timeout["status"], "timeout")
            self.assertIsNone(timeout["exit_code"])
            self.assertIsNotNone(timeout["seconds"])
            self.assertEqual((completed["status"], completed["passed"]), ("measured", 1))


if __name__ == "__main__":
    unittest.main()
